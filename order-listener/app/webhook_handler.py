"""
Webhook reception, authentication, validation, logging, and routing.
Now supports strategy-specific endpoints: /webhook/{strategy_id}
"""

import hmac
import json
import logging
import time
import uuid
import asyncio
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Header
from fastapi.responses import JSONResponse

from app.config import DEGENERATE_SL_DIST, fallback_mmr
from app.database import get_pool
from app.executor_client import get_mark_price, get_maintenance_margin
from app.models import WebhookPayload, OrderResponse, OrderResult
from app.redis_client import publish, cache_get, cache_set, cache_delete, emit_notification
from app.symbol_validator import resolve_symbol, SymbolMismatchError

logger = logging.getLogger(__name__)
router = APIRouter()


def _client_ip(request: Request) -> Optional[str]:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    xri = request.headers.get("x-real-ip")
    if xri:
        return xri.strip()
    return request.client.host if request.client else None


def _infer_price_decimals(price: float) -> int:
    """Infer sensible decimal precision from price magnitude."""
    if price >= 10_000:
        return 1
    elif price >= 1_000:
        return 2
    elif price >= 100:
        return 3
    elif price >= 10:
        return 4
    elif price >= 1:
        return 5
    return 6


# Reward/risk floor for an entry that carries both a target and a stop. 1.0 means
# the target must be at least as far from the entry as the stop is: below that the
# trade needs a win rate above 50% just to break even, and a bracket that lands
# there is usually a symptom (a bracket priced against the wrong market), not a plan.
_MIN_RISK_REWARD = 1.0


def compute_guaranteed_sl(
    entry_ref: float,
    effective_leverage: int,
    side: str,
    strategy_sl: Optional[float],
    mmr: float,
) -> tuple[float, str]:
    """
    Compute the tighter of (strategy SL, liquidation-safe SL).
    Returns (sl_final, sl_source) where sl_source is 'strategy' or 'liquidation_safe'.
    side must be 'long' or 'short'. mmr is the maintenance-margin rate to use for the
    liquidation-safe distance — the call site sources this live from order-executor,
    falling back to app.config.fallback_mmr() on failure.

    sl_distance is the natural (1/L - mmr) headroom, used as-is whenever positive: any
    flat "floor" that widens a small natural distance can push the SL past the real
    liquidation price at high leverage (see docs/process/reports/
    safety-sl-vs-liq-investigation.md, Hypothesis 1) — a floor can only ever be safe if
    it never exceeds natural, which makes it a no-op for positive natural. Only the
    degenerate natural<=0 case (mmr consumed the whole 1/L headroom — shouldn't happen
    given exchange max-leverage bounds) falls back to a tiny fixed distance.
    """
    natural = (1.0 / effective_leverage) - mmr
    if natural <= 0:
        logger.error(
            f"compute_guaranteed_sl: non-positive natural distance "
            f"(1/{effective_leverage} - mmr {mmr:.4%} = {natural:.4%}); "
            f"using degenerate fallback distance {DEGENERATE_SL_DIST:.4%}"
        )
        sl_distance = DEGENERATE_SL_DIST
    else:
        sl_distance = natural
    sl_liq = (
        entry_ref * (1 - sl_distance) if side == "long"
        else entry_ref * (1 + sl_distance)
    )

    strategy_sl_valid = (
        strategy_sl is not None
        and ((side == "long"  and strategy_sl < entry_ref)
             or  (side == "short" and strategy_sl > entry_ref))
    )

    if strategy_sl_valid:
        if side == "long":
            sl_final  = max(strategy_sl, sl_liq)   # higher price = closer to entry
            sl_source = "strategy" if strategy_sl >= sl_liq else "liquidation_safe"
        else:
            sl_final  = min(strategy_sl, sl_liq)   # lower price = closer to entry
            sl_source = "strategy" if strategy_sl <= sl_liq else "liquidation_safe"
    else:
        sl_final  = sl_liq
        sl_source = "liquidation_safe"

    return round(sl_final, _infer_price_decimals(entry_ref)), sl_source


async def _verify_token(token: str, secret: str) -> bool:
    """Constant-time token comparison to prevent timing attacks."""
    return hmac.compare_digest(token.encode(), secret.encode())


def _is_drawdown_breached(cap_alloc: float, peak: float, max_dd_pct: float) -> bool:
    """True if the live allocation has fallen max_dd_pct below its high-water peak."""
    if peak <= 0:
        return False
    floor = peak * (1.0 - max_dd_pct / 100.0)
    return cap_alloc <= floor


async def _disable_if_drawdown_breached(pool, strategy_id: str) -> None:
    """After a close updates the allocation, flatten all open legs then auto-disable
    the strategy if it has breached its high-water drawdown floor."""
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, enabled, capital_allocation, allocation_peak, max_drawdown_pct, "
                "account_id FROM strategies WHERE id = $1",
                strategy_id,
            )
        if not row or not row["enabled"]:
            return
        strategy = dict(row)
        _cap  = float(strategy["capital_allocation"] or 0)
        _peak = float(strategy["allocation_peak"] or _cap)
        _dd   = float(strategy["max_drawdown_pct"] or 50)
        if _is_drawdown_breached(_cap, _peak, _dd):
            _floor = _peak * (1.0 - _dd / 100.0)
            await _flatten_strategy_positions(pool, strategy)
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE strategies SET enabled = false, stop_reason = 'drawdown', updated_at = NOW() WHERE id = $1",
                    strategy_id,
                )
            logger.warning(
                f"DRAWDOWN STOP (on close) strategy={strategy_id}: "
                f"alloc={_cap:.2f} peak={_peak:.2f} floor={_floor:.2f} — auto-disabled + flattened"
            )
    except Exception as _e:
        logger.error(f"drawdown-on-close check failed for {strategy_id}: {_e}")


async def _book_realized_pnl(pool, strategy_id: str, pnl) -> None:
    """Book one realized-PnL event into the strategy's compounding allocation, move the
    high-water peak, and evaluate the drawdown stop. Call EXACTLY ONCE per position close,
    gated by the caller on the pnl_realized NULL->value transition."""
    if pnl is None:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE strategies
                SET pnl_today          = pnl_today + $1,
                    pnl_total          = pnl_total + $1,
                    capital_allocation = capital_allocation + $1,
                    allocation_peak    = GREATEST(COALESCE(allocation_peak, capital_allocation),
                                                  capital_allocation + $1),
                    updated_at         = NOW()
                WHERE id = $2
                """,
                float(pnl), strategy_id,
            )
        await _disable_if_drawdown_breached(pool, strategy_id)
    except Exception as e:
        logger.warning(f"_book_realized_pnl failed for {strategy_id}: {e}")


async def _flatten_strategy_positions(pool, strategy: dict) -> list[dict]:
    """Close every open leg for the strategy via close_strategy_position (skip_exchange=False).
    Returns a list of per-leg results."""
    async with pool.acquire() as conn:
        legs = await conn.fetch(
            "SELECT symbol, side FROM strategy_positions WHERE strategy_id=$1 AND status='open'",
            strategy['id'],
        )
    results = []
    for leg in legs:
        r = await close_strategy_position(
            pool, strategy, symbol=leg['symbol'], side=leg['side'],
            reason="flatten_on_disable",
        )
        results.append({"symbol": leg['symbol'], "side": leg['side'], **(r or {})})
    return results


async def _log_webhook_call(pool, strategy_id: str, http_status: int, error_message: str | None = None) -> None:
    """Log webhook call attempt to the database."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO strategy_webhook_calls (strategy_id, http_status, error_message)
            VALUES ($1, $2, $3)
            """,
            strategy_id, http_status, error_message
        )


_STRATEGY_CACHE_TTL = 5   # seconds, per SDD §4.1 / §7.3
_ACCOUNT_LABEL_TTL  = 60  # account labels rarely change

async def _get_account_label(pool, account_id: str) -> str:
    """Return the human-readable label for an account, Redis-cached."""
    if not account_id:
        return ""
    cache_key = f"config:account_label:{account_id}"
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached.get("label", "")
    async with pool.acquire() as conn:
        label = await conn.fetchval(
            "SELECT label FROM exchange_accounts WHERE id = $1", account_id
        )
    label = label or ""
    await cache_set(cache_key, {"label": label}, ttl=_ACCOUNT_LABEL_TTL)
    return label


async def _account_position_mode(pool, account_id: str) -> str:
    """Return the account's position mode: "hedge" or "net" (the safe default).

    "hedge" means the exchange holds a long leg and a short leg per symbol side by
    side, so an opposite-side entry neither collides with an existing position nor
    nets it away. Two decisions downstream turn on it — the same-symbol guard and
    the flip-close bookkeeping — and both must fail closed: an unreadable or absent
    mode reads as "net", which only ever rejects a trade or skips an inference,
    never opens exposure the account cannot hold.
    """
    if not account_id:
        return "net"
    cache_key = f"config:account_position_mode:{account_id}"
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached.get("position_mode", "net")
    try:
        async with pool.acquire() as conn:
            mode = await conn.fetchval(
                "SELECT position_mode FROM exchange_accounts WHERE id = $1", account_id
            )
    except Exception as e:
        logger.warning(f"position mode lookup failed for {account_id} (assuming net): {e}")
        return "net"
    mode = mode if mode in ("net", "hedge") else "net"
    await cache_set(cache_key, {"position_mode": mode}, ttl=_ACCOUNT_LABEL_TTL)
    return mode


async def _get_strategy(pool, strategy_id: str):
    """Retrieve strategy configuration, Redis-cached with 5s TTL."""
    cache_key = f"config:strategy_cache:{strategy_id}"

    cached = await cache_get(cache_key)
    if cached is not None:
        return cached

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM strategies WHERE id = $1 AND COALESCE(is_deleted, false) = false",
            strategy_id,
        )

    if row:
        data = dict(row)
        await cache_set(cache_key, data, ttl=_STRATEGY_CACHE_TTL)
        return data

    return None



async def _insert_signal_log(
    pool, strategy_id: str, source_ip: Optional[str], body_dict: dict
) -> Optional[int]:
    """Insert initial signal_log row. Returns row id, or None on error."""
    try:
        # Extract AI fields from signal_metadata (safe for non-AI signals)
        signal_metadata = body_dict.get('signal_metadata') or {}
        ai_reasoning    = signal_metadata.get('reasoning')    # str | None
        ai_confidence   = signal_metadata.get('confidence')   # float | None

        async with pool.acquire() as conn:
            row_id = await conn.fetchval(
                """
                INSERT INTO signal_log (strategy_id, source_ip, raw_body, ai_reasoning, ai_confidence)
                VALUES ($1, $2::inet, $3::jsonb, $4, $5)
                RETURNING id
                """,
                strategy_id,
                source_ip,
                json.dumps(body_dict),
                ai_reasoning,
                ai_confidence,
            )
        return row_id
    except Exception as e:
        logger.error(f"Failed to insert signal_log: {e}")
        return None


async def _finalize_signal_log(
    pool,
    signal_log_id: Optional[int],
    http_status: int,
    outcome: str,
    error_detail: Optional[str],
    start_ms: float,
) -> None:
    """Update signal_log row with final outcome. Non-fatal — never raises."""
    if signal_log_id is None:
        return
    try:
        duration_ms = int(time.monotonic() * 1000 - start_ms)
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE signal_log
                SET http_status  = $2,
                    outcome      = $3,
                    error_detail = $4,
                    duration_ms  = $5
                WHERE id = $1
                """,
                signal_log_id,
                http_status,
                outcome,
                error_detail,
                duration_ms,
            )
    except Exception as e:
        logger.error(f"Failed to finalize signal_log {signal_log_id}: {e}")


async def _log_order(
    pool, payload: WebhookPayload, order_id: uuid.UUID, strategy_id: str, pair_id: int,
    symbol: str, effective_leverage: int, effective_margin_mode: str = "isolated",
    signal_log_id: Optional[int] = None,
    mark_price_at_decision: Optional[Decimal] = None,
) -> None:
    """Write initial order record to PostgreSQL.

    mark_price_at_decision is telemetry only (migration 070): the exchange mark at
    the instant this order was created, so slippage against actual_fill_price is
    computable later. Nothing reads it to make a decision, and None is a normal
    outcome — a failed mark-price read must never stop an order.
    """
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO orders (
                id, received_at, pair_id, symbol, side, signal, order_type, size, price,
                leverage, margin_mode, tp_price, sl_price, platform, strategy_id,
                status, raw_webhook, signal_source, signal_metadata, indicator_price,
                signal_log_id, mark_price_at_decision
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8,
                $9, $10, $11, $12, $13, $14, $15,
                'received', $16, $17, $18, $19, $20, $21
            )
            """,
            order_id,
            datetime.now(timezone.utc),
            pair_id,
            symbol,
            payload.side,
            payload.signal,
            payload.order_type,
            payload.size,
            payload.price,
            effective_leverage,
            effective_margin_mode,
            payload.tp_price,
            payload.sl_price,
            'auto',
            strategy_id,
            json.dumps(payload.model_dump(mode="json", exclude={"token"})),
            payload.signal_source,
            json.dumps(payload.signal_metadata),
            payload.indicator_price,
            signal_log_id,
            mark_price_at_decision,
        )

        # seq 0 of the price history. Written here rather than after the exchange
        # accepts, so the original intent is on record even for an order the
        # venue rejects. Priced orders only — a market order never rests, so it
        # has no price to step. See migration 065.
        if payload.price is not None:
            await conn.execute(
                """
                INSERT INTO order_price_history
                    (order_id, at, seq, price, sl_price, tp_price, size, source)
                VALUES ($1, $2, 0, $3, $4, $5, $6, 'placement')
                ON CONFLICT (order_id, seq) DO NOTHING
                """,
                order_id,
                datetime.now(timezone.utc),
                payload.price,
                payload.sl_price,
                payload.tp_price,
                payload.size,
            )


async def _update_order_status(
    pool, order_id: uuid.UUID, status: str, payload: WebhookPayload,
    result: OrderResult = None,
    account_id: str = "",
    account_label: str = "",
    strategy_id: str = "",
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE orders SET status = $1,
                exchange_order_id = $2,
                raw_response = $3,
                error_msg = $4,
                actual_fill_price = $6,
                pnl = $7,
                account_id = $8,
                exchange_fee = $9,
                size = COALESCE($10, size)
            WHERE id = $5
            """,
            status,
            result.exchange_order_id if result else None,
            json.dumps(result.raw_response) if result and result.raw_response else None,
            result.error_msg if result else None,
            order_id,
            result.actual_fill_price if result else None,
            result.realized_pnl if result else None,
            account_id or None,
            result.fee if result else None,
            # The row was written with the REQUESTED size; the exchange rounds it to
            # the instrument's lot step. strategy_positions has used the confirmed
            # fill size since the fill-size work (_materialize_fill, "Use
            # exchange-confirmed fill size"), but the order row never caught up — so
            # social-btc-astro's entry read 0.00314564 against a 0.0031 position, and
            # the position's own close legs (0.0023 + 0.0008) summed to less than its
            # entry. Only on a confirmed fill: a rejected or still-pending order has
            # no filled size to adopt, and COALESCE leaves those untouched.
            (result.actual_fill_size
             if (result and status == "filled" and result.actual_fill_size) else None),
        )

    # Publish status update to Redis
    await publish(f"orders:{status}", {
        "event":              f"orders:{status}",
        "order_id":           str(order_id),
        "status":             status,
        "symbol":             f"{payload.base_asset}-{payload.quote_asset}",
        "side":               payload.side,
        "size":               str(payload.size),
        "signal":             payload.signal,
        "signal_source":      payload.signal_source or "",
        "actual_fill_price":  str(result.actual_fill_price) if result and result.actual_fill_price else None,
        "account_id":         account_id,
        "account_label":      account_label,
        "strategy_id":        strategy_id,
        "timestamp":          datetime.now(timezone.utc).isoformat(),
    })


@router.post("/positions/{position_id}/close")
async def close_position_by_id(position_id: str, request: Request):
    """Manual close: look up the position, derive strategy/symbol/side, call canonical routine."""
    pool = get_pool()
    body_dict: dict = {}
    try:
        raw_bytes = await request.body()
        if raw_bytes:
            body_dict = json.loads(raw_bytes)
    except Exception:
        pass

    close_size_raw = body_dict.get("size")
    close_size = Decimal(str(close_size_raw)) if close_size_raw else None

    try:
        pos_uuid = uuid.UUID(position_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid position_id format")

    async with pool.acquire() as conn:
        pos = await conn.fetchrow(
            """
            SELECT id, strategy_id, symbol, side, status
            FROM strategy_positions
            WHERE id = $1
            """,
            pos_uuid,
        )

    if pos is None:
        raise HTTPException(status_code=404, detail="Position not found")
    if pos['status'] != 'open':
        raise HTTPException(status_code=400, detail=f"Position is {pos['status']}, not open")

    strategy = await _get_strategy(pool, pos['strategy_id'])
    if not strategy:
        raise HTTPException(status_code=404, detail="Strategy not found")

    result = await close_strategy_position(
        pool, strategy,
        symbol=pos['symbol'],
        side=pos['side'],
        close_size=close_size,
        reason="manual_close",
    )

    if not result.get('success'):
        return JSONResponse(
            status_code=502,
            content={"success": False, "error": result.get("error_msg", "Close failed")},
        )

    return result


async def persist_effective_stops(pool, strategy_id, opening_order_id, tp_price, sl_price, _preserved):
    """Write the levels that actually landed on the exchange back onto the opening
    order, plus an order_price_history row. Shared by the adjust-stops route and the
    profit lock. Returns (eff_tp, eff_sl). Never raises on a bookkeeping failure."""
    # ── Persist the new levels onto the opening order ────────────────────
    # Until 2026-07-30 this route changed the exchange and wrote NOTHING back, so
    # orders.sl_price kept the value set at entry forever. The dashboard reads
    # exactly that column (dashboard-api/src/routes/strategies.ts, o_open.sl_price),
    # so every later stop move was invisible: sol-ai-6486 position c2a2a927 showed
    # a 74.5011 stop on screen while the live stop was 73.88, and when 73.88 filled
    # the close looked like it had hit neither SL nor TP. Same fix the sibling
    # amend-order route already applies to resting orders.
    #
    # The EFFECTIVE level per leg is what landed on the exchange: the caller's
    # price, or — for a leg the caller left unpriced — the value the executor
    # carried forward, which it reports back in `preserved`. Only reached on the
    # success path, so both legs are confirmed resting (sl_ok/tp_ok not False).
    eff_tp, eff_sl = tp_price, sl_price
    for _p in _preserved:
        try:
            if _p.get("tpsl") == "tp" and eff_tp is None:
                eff_tp = float(_p["triggerPx"])
            elif _p.get("tpsl") == "sl" and eff_sl is None:
                eff_sl = float(_p["triggerPx"])
        except (TypeError, ValueError, KeyError):
            logger.warning(
                f"adjust-stops strategy={strategy_id}: unparseable preserved leg {_p!r}"
                " — not persisting that leg"
            )

    if opening_order_id is not None and (eff_tp is not None or eff_sl is not None):
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    UPDATE orders
                    SET tp_price = COALESCE($1, tp_price),
                        sl_price = COALESCE($2, sl_price)
                    WHERE id = $3
                    RETURNING id, price, sl_price, tp_price, size
                    """,
                    Decimal(str(eff_tp)) if eff_tp is not None else None,
                    Decimal(str(eff_sl)) if eff_sl is not None else None,
                    opening_order_id,
                )
                # Timestamped trail, so the chart draws the stop stepping over time
                # instead of one flat line back to entry. Post-UPDATE values are
                # used, matching the amend-order route's convention.
                if row is not None:
                    await conn.execute(
                        """
                        INSERT INTO order_price_history
                            (order_id, at, seq, price, sl_price, tp_price, size, source)
                        SELECT $1, $2,
                               COALESCE(MAX(seq), -1) + 1,
                               $3, $4, $5, $6, 'adjust_stops'
                          FROM order_price_history WHERE order_id = $1
                        """,
                        row["id"], datetime.now(timezone.utc),
                        row["price"], row["sl_price"], row["tp_price"], row["size"],
                    )
        except Exception as exc:
            # The exchange is already updated and correct — a bookkeeping failure
            # must not turn a successful stop move into a reported failure.
            logger.error(
                f"adjust-stops strategy={strategy_id} opening_order={opening_order_id}: exchange updated "
                f"but persisting tp={eff_tp} sl={eff_sl} failed: {exc}"
            )

    return eff_tp, eff_sl


@router.post("/strategies/{strategy_id}/adjust-stops")
async def adjust_stops_for_strategy(
    strategy_id: str,
    request: Request,
    x_webhook_token: str = Header(None),
):
    """
    Adjust TP/SL stops for an open position of a given strategy.
    Auth: same token as webhook (X-Webhook-Token header or body 'token' field).
    Body: {tp_price?, sl_price?, side?, token?}

    `side` ("long"|"short") picks the leg. Without it this takes the most recently
    opened position, which is the right answer only while a strategy holds one
    position per symbol. On a hedge account holding both sides, an unscoped call
    would move whichever leg happened to be newer — so callers that know the leg
    must say so, and one that does not gets a warning in the log rather than a
    silent coin-flip.
    """
    from app.executor_client import call_executor_modify_stops

    pool = get_pool()
    try:
        raw_bytes = await request.body()
        body_dict = json.loads(raw_bytes) if raw_bytes else {}
    except Exception:
        body_dict = {}

    strategy = await _get_strategy(pool, strategy_id)
    if not strategy:
        raise HTTPException(status_code=404, detail="Strategy not found")

    token_to_verify = x_webhook_token or body_dict.get("token", "")
    if not token_to_verify or not await _verify_token(token_to_verify, strategy["webhook_secret"]):
        raise HTTPException(status_code=403, detail="Invalid token")

    tp_price_raw = body_dict.get("tp_price")
    sl_price_raw = body_dict.get("sl_price")
    if tp_price_raw is None and sl_price_raw is None:
        raise HTTPException(status_code=400, detail="At least one of tp_price or sl_price is required")

    tp_price = float(tp_price_raw) if tp_price_raw is not None else None
    sl_price = float(sl_price_raw) if sl_price_raw is not None else None
    dry_run  = bool(body_dict.get("dry_run", False))
    req_side = (body_dict.get("side") or "").lower() or None
    if req_side is not None and req_side not in ("long", "short"):
        raise HTTPException(status_code=400, detail=f"side must be long or short, got {req_side!r}")

    # Find the open position this call is about
    async with pool.acquire() as conn:
        open_rows = await conn.fetch(
            """
            SELECT id, symbol, side, opening_order_id FROM strategy_positions
            WHERE strategy_id = $1 AND status = 'open'
            ORDER BY opened_at DESC
            """,
            strategy_id,
        )

    if req_side is not None:
        matching = [r for r in open_rows if r["side"] == req_side]
        if not matching:
            raise HTTPException(
                status_code=404,
                detail=f"No open {req_side} position for strategy",
            )
        pos = matching[0]
    else:
        if len(open_rows) > 1:
            logger.warning(
                f"adjust-stops strategy={strategy_id} carries no side but "
                f"{len(open_rows)} positions are open "
                f"({', '.join(f'{r['symbol']} {r['side']}' for r in open_rows)}) — "
                f"acting on the most recent. Pass 'side' to name the leg."
            )
        pos = open_rows[0] if open_rows else None

    if pos is None:
        raise HTTPException(status_code=404, detail="No open position for strategy")

    if dry_run:
        logger.info(
            f"adjust-stops DRY RUN strategy={strategy_id} pos={pos['id']}"
            f" ({pos['symbol']} {pos['side']}) intended tp={tp_price} sl={sl_price} — no exchange call"
        )
        return {
            "success":           True,
            "simulated":         True,
            "position_id":       str(pos["id"]),
            "intended_tp_price": tp_price,
            "intended_sl_price": sl_price,
        }

    account_id = strategy.get("account_id") or ""
    result = await call_executor_modify_stops(
        account_id=account_id,
        symbol=pos["symbol"],
        side=pos["side"],
        tp_price=tp_price,
        sl_price=sl_price,
    )

    if not result.get("success"):
        logger.error(
            f"adjust-stops FAILED strategy={strategy_id} pos={pos['id']} "
            f"({pos['symbol']} {pos['side']}) tp={tp_price} sl={sl_price}: "
            f"{result.get('error_msg')} (sl_ok={result.get('sl_ok')}, tp_ok={result.get('tp_ok')})"
        )
        return JSONResponse(
            status_code=502,
            content={
                "success":   False,
                "error":     result.get("error_msg", "modify-stops failed"),
                "sl_ok":     result.get("sl_ok"),
                "tp_ok":     result.get("tp_ok"),
            },
        )

    _preserved = result.get("preserved") or []
    eff_tp, eff_sl = await persist_effective_stops(
        pool, strategy_id, pos["opening_order_id"], tp_price, sl_price, _preserved,
    )

    logger.info(
        f"adjust-stops strategy={strategy_id} pos={pos['id']} ({pos['symbol']} {pos['side']})"
        f" tp={tp_price} sl={sl_price} persisted_tp={eff_tp} persisted_sl={eff_sl}"
        f" cancelled={len(result.get('cancelled', []))} placed={len(result.get('placed', []))}"
        + (
            " preserved=" + ",".join(f"{p['tpsl']}@{p['triggerPx']}" for p in _preserved)
            if _preserved else ""
        )
    )
    return {"success": True, "position_id": str(pos["id"]), **result}


@router.get("/strategies/{strategy_id}/orders")
async def list_orders_for_strategy(strategy_id: str):
    """
    List resting (non-trigger) limit orders for a strategy's account, scoped to its symbol.
    Read-only — no token required, matching other query endpoints (e.g. dashboard's
    GET /orders, the executor's GET /accounts/{id}/positions).
    """
    from app.executor_client import get_account_open_orders

    pool = get_pool()
    strategy = await _get_strategy(pool, strategy_id)
    if not strategy:
        raise HTTPException(status_code=404, detail="Strategy not found")

    account_id = strategy.get("account_id") or ""
    orders = await get_account_open_orders(account_id, symbol=strategy.get("symbol"))
    if orders is None:
        return JSONResponse(
            status_code=502,
            content={"success": False, "error": "executor/exchange unreachable"},
        )
    return orders


@router.post("/strategies/{strategy_id}/orders/cancel")
async def cancel_order_for_strategy(
    strategy_id: str,
    request: Request,
    x_webhook_token: str = Header(None),
):
    """
    Cancel a resting limit order for a strategy by order_id.
    Auth: same posture as adjust-stops (X-Webhook-Token header or body 'token' field) —
    this is a control/mutating route, not a read-only query.
    Body: {order_id, token?}
    """
    from app.executor_client import call_executor_cancel_order

    pool = get_pool()
    try:
        raw_bytes = await request.body()
        body_dict = json.loads(raw_bytes) if raw_bytes else {}
    except Exception:
        body_dict = {}

    strategy = await _get_strategy(pool, strategy_id)
    if not strategy:
        raise HTTPException(status_code=404, detail="Strategy not found")

    token_to_verify = x_webhook_token or body_dict.get("token", "")
    if not token_to_verify or not await _verify_token(token_to_verify, strategy["webhook_secret"]):
        raise HTTPException(status_code=403, detail="Invalid token")

    order_id = body_dict.get("order_id")
    if not order_id:
        raise HTTPException(status_code=400, detail="order_id is required")

    account_id = strategy.get("account_id") or ""
    symbol     = strategy.get("symbol")

    result = await call_executor_cancel_order(account_id, symbol, str(order_id))

    if result.get("success"):
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE orders SET status = 'cancelled'
                WHERE exchange_order_id = $1 AND strategy_id = $2 AND status = 'pending'
                """,
                str(order_id), strategy_id,
            )

    logger.info(
        f"cancel-order strategy={strategy_id} order_id={order_id} "
        f"success={result.get('success')}"
    )
    return result


@router.post("/strategies/{strategy_id}/orders/amend")
async def amend_order_for_strategy(
    strategy_id: str,
    request: Request,
    x_webhook_token: str = Header(None),
):
    """
    Amend a resting limit order's price and/or size for a strategy.
    Auth: same posture as adjust-stops (X-Webhook-Token header or body 'token' field).
    Body: {order_id, new_price?, new_size?, tp_price?, sl_price?, token?}

    tp_price/sl_price (if given) are persisted onto the order row alongside the new
    price — the order is still resting, so there is nothing to modify on the exchange
    yet; these values are what the post-fill path (reconciler._reconcile_pending_orders)
    applies via modify-stops once the order actually fills. Without this, they'd stay
    frozen at whatever was set at original placement, drifting further from the
    (repeatedly re-amended) entry price with each amend.
    """
    from app.executor_client import call_executor_amend_order

    pool = get_pool()
    try:
        raw_bytes = await request.body()
        body_dict = json.loads(raw_bytes) if raw_bytes else {}
    except Exception:
        body_dict = {}

    strategy = await _get_strategy(pool, strategy_id)
    if not strategy:
        raise HTTPException(status_code=404, detail="Strategy not found")

    token_to_verify = x_webhook_token or body_dict.get("token", "")
    if not token_to_verify or not await _verify_token(token_to_verify, strategy["webhook_secret"]):
        raise HTTPException(status_code=403, detail="Invalid token")

    order_id  = body_dict.get("order_id")
    new_price = body_dict.get("new_price")
    new_size  = body_dict.get("new_size")
    tp_price  = body_dict.get("tp_price")
    sl_price  = body_dict.get("sl_price")
    if not order_id:
        raise HTTPException(status_code=400, detail="order_id is required")
    if new_price is None and new_size is None:
        raise HTTPException(status_code=400, detail="new_price or new_size is required")

    account_id = strategy.get("account_id") or ""
    symbol     = strategy.get("symbol")

    result = await call_executor_amend_order(account_id, symbol, str(order_id), new_price, new_size)

    if result.get("success"):
        # Part 1's Blofin amend is cancel-then-replace: a new order_id is returned and the
        # old one is recorded as cancelled_order_id. Hyperliquid's native modify also hands
        # back a new oid (see Part 2 report). Either way, key off the OLD id to find the row.
        new_order_id       = result.get("order_id") or order_id
        cancelled_order_id = result.get("cancelled_order_id") or order_id
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE orders
                SET exchange_order_id = $1,
                    price = COALESCE($2, price),
                    size  = COALESCE($3, size),
                    tp_price = COALESCE($4, tp_price),
                    sl_price = COALESCE($5, sl_price)
                WHERE exchange_order_id = $6 AND strategy_id = $7 AND status = 'pending'
                RETURNING id, price, sl_price, tp_price, size
                """,
                str(new_order_id),
                Decimal(str(new_price)) if new_price is not None else None,
                Decimal(str(new_size)) if new_size is not None else None,
                Decimal(str(tp_price)) if tp_price is not None else None,
                Decimal(str(sl_price)) if sl_price is not None else None,
                str(cancelled_order_id),
                strategy_id,
            )
            # Append the new resting price. Without this the row keeps its
            # original received_at next to a price set hours later, and the chart
            # draws today's level back to placement time (migration 065). The
            # post-UPDATE values are used, not the request's, so a partial amend
            # (price only, no tp/sl) records what the order actually holds.
            if row is not None:
                await conn.execute(
                    """
                    INSERT INTO order_price_history
                        (order_id, at, seq, price, sl_price, tp_price, size,
                         exchange_order_id, source)
                    SELECT $1, $2,
                           COALESCE(MAX(seq), -1) + 1,
                           $3, $4, $5, $6, $7, 'amend'
                      FROM order_price_history WHERE order_id = $1
                    """,
                    row["id"],
                    datetime.now(timezone.utc),
                    row["price"], row["sl_price"], row["tp_price"], row["size"],
                    str(new_order_id),
                )
    elif result.get("original_cancelled"):
        # Blofin cancel-then-replace: the cancel went through but the replacement was
        # rejected — the order is truly gone, not "unchanged". Reflect that locally so a
        # stale 'pending' row doesn't linger for something that no longer exists.
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE orders SET status = 'cancelled'
                WHERE exchange_order_id = $1 AND strategy_id = $2 AND status = 'pending'
                """,
                str(order_id), strategy_id,
            )

    logger.info(
        f"amend-order strategy={strategy_id} order_id={order_id} "
        f"new_price={new_price} new_size={new_size} tp_price={tp_price} sl_price={sl_price} "
        f"success={result.get('success')}"
    )
    return result


@router.post("/webhook/{strategy_id}", response_model=OrderResponse)
async def receive_webhook(
    strategy_id: str,
    request: Request,
    x_webhook_token: str = Header(None),
):
    start_ms = time.monotonic() * 1000
    pool = get_pool()
    source_ip = _client_ip(request)

    # ── Parse raw body (before any Pydantic validation) ───────────────
    try:
        raw_bytes = await request.body()
        body_dict = json.loads(raw_bytes)
    except Exception:
        body_dict = {}

    # ── Log every attempt immediately ─────────────────────────────────
    signal_log_id = await _insert_signal_log(pool, strategy_id, source_ip, body_dict)

    # ── Validate payload ──────────────────────────────────────────────
    try:
        payload = WebhookPayload(**body_dict)
    except Exception as exc:
        await _finalize_signal_log(pool, signal_log_id, 422, "validation_failed", str(exc), start_ms)
        raise HTTPException(status_code=422, detail=str(exc))

    # ── Load strategy ─────────────────────────────────────────────────
    strategy = await _get_strategy(pool, strategy_id)
    if not strategy:
        logger.warning(f"Rejected webhook: unknown strategy={strategy_id}")
        await _log_webhook_call(pool, strategy_id, 404, "Strategy not found")
        await _finalize_signal_log(pool, signal_log_id, 404, "auth_failed", "Strategy not found", start_ms)
        raise HTTPException(status_code=404, detail="Strategy not found")

    # ── Authenticate ──────────────────────────────────────────────────
    token_to_verify = x_webhook_token or payload.token
    if not token_to_verify or not await _verify_token(token_to_verify, strategy['webhook_secret']):
        logger.warning(f"Rejected webhook: invalid token for strategy={strategy_id}")
        await _log_webhook_call(pool, strategy_id, 403, "Invalid token")
        await _finalize_signal_log(pool, signal_log_id, 403, "auth_failed", "Invalid token", start_ms)
        raise HTTPException(status_code=403, detail="Invalid token")

    # ── Check enabled ─────────────────────────────────────────────────
    if not strategy['enabled']:
        logger.warning(f"Rejected webhook: stopped strategy={strategy_id}")
        await _log_webhook_call(pool, strategy_id, 403, "Strategy stopped")
        await _finalize_signal_log(pool, signal_log_id, 403, "auth_failed", "Strategy stopped", start_ms)
        raise HTTPException(status_code=403, detail="Strategy stopped")

    # ── Symbol resolution ─────────────────────────────────────────────
    try:
        resolved = resolve_symbol(
            base_asset           = payload.base_asset,
            quote_asset          = payload.quote_asset,
            execution_symbol     = strategy["symbol"],
            allow_quote_variants = strategy.get("allow_quote_variants", False),
            allow_cross_charting = strategy.get("allow_cross_charting", False),
        )
    except SymbolMismatchError as e:
        logger.warning(f"Symbol mismatch for strategy {strategy_id}: {e}")
        await _finalize_signal_log(pool, signal_log_id, 422, "symbol_rejected", str(e), start_ms)
        raise HTTPException(status_code=422, detail=str(e))

    # Apply price stripping if loose coupling was used
    price    = None if resolved.price_stripped else payload.price
    tp_price = None if resolved.price_stripped else payload.tp_price
    sl_price = None if resolved.price_stripped else payload.sl_price

    # ── Effective leverage resolution ─────────────────────────────────
    effective_leverage = (
        int(payload.leverage)
        if payload.leverage is not None
        else int(strategy.get("default_leverage") or 1)
    )

    # ── Effective margin mode resolution ──────────────────────────────
    effective_margin_mode = (
        payload.margin_mode
        if payload.margin_mode is not None
        else (strategy.get("margin_mode") or "isolated")
    )

    # ── Risk Management Guards ────────────────────────────────────────

    # Guard: Max leverage
    max_lev = int(strategy.get("max_leverage", 10) or 10)
    if effective_leverage > max_lev:
        detail = (
            f"Leverage {effective_leverage}x exceeds strategy maximum of "
            f"{max_lev}x for strategy {strategy_id}."
        )
        logger.warning(f"Strategy {strategy_id} leverage {effective_leverage}x exceeds max {max_lev}x")
        await _finalize_signal_log(pool, signal_log_id, 422, "guard_rejected", detail, start_ms)
        raise HTTPException(status_code=422, detail=detail)

    # Reference price resolution — shared by clamp and guaranteed-SL below.
    # For opening signals without a webhook price, fetch the exchange mark price.
    # Backstop: reject if still no price — never place an unsized open.
    # Telemetry only (migration 070): the exchange mark at this decision instant.
    # Seeded from the sizing read below when that branch runs — a market open has no
    # webhook price, so the dominant entry path costs zero extra executor calls.
    _decision_mark: Optional[Decimal] = None

    _ref_price = float(payload.indicator_price or payload.price or 0)
    if payload.signal in ("open_long", "open_short") and _ref_price <= 0:
        _acct_for_price = strategy.get("account_id") or ""
        _mp = await get_mark_price(_acct_for_price, resolved.execution_symbol)
        if _mp:
            _decision_mark = Decimal(str(_mp))
        _ref_price = float(_mp) if _mp else 0.0
        if _ref_price > 0:
            logger.info(
                f"strategy={strategy_id}: no webhook price; using exchange mark "
                f"price {_ref_price} for {resolved.execution_symbol}"
            )
        else:
            _detail = (
                f"Cannot size open for strategy {strategy_id}: no webhook price and "
                f"exchange mark price unavailable for {resolved.execution_symbol}. "
                f"Order rejected to prevent an unsized entry."
            )
            logger.error(_detail)
            await _finalize_signal_log(pool, signal_log_id, 422, "no_reference_price", _detail, start_ms)
            raise HTTPException(status_code=422, detail=_detail)

    # Guard: Margin-per-trade clamp (opening signals only)
    # Scale down TV-supplied size so notional never exceeds margin × leverage.
    if payload.signal in ("open_long", "open_short"):
        _margin_per_trade = float(strategy.get("margin_per_trade") or 5.0)
        if _ref_price > 0:
            _margin_qty = round((_margin_per_trade * effective_leverage) / _ref_price, 8)
            if float(payload.size) > _margin_qty:
                _original_size = float(payload.size)
                payload.size   = Decimal(str(_margin_qty))
                _meta = dict(payload.signal_metadata or {})
                _meta["size_scaled_to_margin"] = True
                _meta["original_size"]         = _original_size
                _meta["used_size"]             = _margin_qty
                _meta["ref_price_source"]      = (
                    "webhook" if (payload.indicator_price or payload.price) else "exchange_mark"
                )
                payload.signal_metadata        = _meta
                logger.info(
                    f"Strategy {strategy_id} margin clamp: "
                    f"{_original_size} → {_margin_qty} "
                    f"(margin={_margin_per_trade}, lev={effective_leverage}, price={_ref_price})"
                )

    # ── Distance-form bracket → prices, at the venue's own price ──────────────
    # A caller that sent tp_pct/sl_pct is describing distances, not levels, and
    # deliberately left the pricing to here: `_ref_price` above is the account's own
    # exchange mark, which is the market this order will actually fill in. The AI
    # engine's own candle feed is the venue's PUBLIC market, ~1% away on a demo
    # account, and pricing the bracket there is what turned a requested 1.0% stop /
    # 1.5% target into a live R:R of 0.25 on 2026-08-11.
    _stops_from_pct = False
    if payload.signal in ("open_long", "open_short") and not resolved.price_stripped \
       and (payload.tp_pct is not None or payload.sl_pct is not None):
        if _ref_price <= 0:
            # Unreachable for opens (the block above rejects a priceless open), but
            # a bracket priced off 0 would be catastrophic, so it is refused here too.
            _detail = (
                f"Cannot price a distance-based bracket for strategy {strategy_id}: "
                f"no reference price for {resolved.execution_symbol}."
            )
            logger.error(_detail)
            await _finalize_signal_log(pool, signal_log_id, 422, "no_reference_price", _detail, start_ms)
            raise HTTPException(status_code=422, detail=_detail)

        _dp   = _infer_price_decimals(_ref_price)
        _long = payload.signal == "open_long"
        if payload.sl_pct is not None:
            _d       = abs(float(payload.sl_pct)) / 100.0
            sl_price = Decimal(str(round(_ref_price * (1 - _d if _long else 1 + _d), _dp)))
            payload.sl_price = sl_price
        if payload.tp_pct is not None:
            _d       = abs(float(payload.tp_pct)) / 100.0
            tp_price = Decimal(str(round(_ref_price * (1 + _d if _long else 1 - _d), _dp)))
            payload.tp_price = tp_price
        _stops_from_pct = True
        _meta = dict(payload.signal_metadata or {})
        _meta["stops_from_pct"]  = True
        _meta["sl_pct_asked"]    = float(payload.sl_pct) if payload.sl_pct is not None else None
        _meta["tp_pct_asked"]    = float(payload.tp_pct) if payload.tp_pct is not None else None
        payload.signal_metadata  = _meta
        logger.info(
            f"Bracket priced at the venue: strategy={strategy_id} "
            f"ref={_ref_price} sl_pct={payload.sl_pct} → {sl_price} "
            f"tp_pct={payload.tp_pct} → {tp_price}"
        )

    # ── End Risk Guards ───────────────────────────────────────────────

    # ── Guaranteed SL injection (opening signals, not price-stripped) ─────────
    if payload.signal in ("open_long", "open_short") and not resolved.price_stripped:
        _entry_ref = _ref_price
        if _entry_ref <= 0:
            logger.warning(
                f"strategy={strategy_id}: no reference price for guaranteed SL "
                f"— proceeding with payload sl_price={sl_price}"
            )
        else:
            _open_side    = "long" if payload.signal == "open_long" else "short"
            _strategy_sl  = float(sl_price) if sl_price is not None else None
            _notional     = float(payload.size) * _entry_ref
            _acct_for_mmr = strategy.get("account_id") or ""
            _mmr = await get_maintenance_margin(
                _acct_for_mmr, resolved.execution_symbol, _notional, effective_margin_mode
            )
            if _mmr is not None:
                _mmr_source = "live"
            else:
                _mmr        = fallback_mmr(effective_leverage)
                _mmr_source = "fallback"
                logger.warning(
                    f"strategy={strategy_id}: live maintenance-margin lookup failed for "
                    f"{resolved.execution_symbol} — using conservative fallback "
                    f"mmr={_mmr:.4%} (leverage={effective_leverage})"
                )
            _sl_final, _sl_source = compute_guaranteed_sl(
                _entry_ref, effective_leverage, _open_side, _strategy_sl, _mmr
            )
            _sl_dist_pct     = abs(_sl_final - _entry_ref) / _entry_ref * 100
            sl_price         = Decimal(str(_sl_final))
            payload.sl_price = sl_price
            _meta = dict(payload.signal_metadata or {})
            _meta["sl_source"]       = _sl_source
            _meta["sl_distance_pct"] = round(_sl_dist_pct, 4)
            _meta["entry_ref"]       = _entry_ref
            _meta["mmr"]             = round(_mmr, 6)
            _meta["mmr_source"]      = _mmr_source
            payload.signal_metadata  = _meta
            logger.info(
                f"Guaranteed SL: strategy={strategy_id} side={_open_side} "
                f"entry={_entry_ref} sl={_sl_final} source={_sl_source} "
                f"distance={_sl_dist_pct:.3f}% mmr={_mmr:.4%} ({_mmr_source})"
            )

    # ── Guard: reward/risk floor (opening signals carrying a full bracket) ────
    # Last line of defence before the exchange. A bracket whose target is nearer
    # than its stop is a losing shape by construction, and it is exactly what a
    # mispriced bracket looks like from the outside: the 2026-08-11 BTC AI entry
    # reached the exchange with 0.50% of reward against 1.98% of risk. Both legs
    # are measured against the same reference the bracket was priced from, and the
    # distances are SIGNED, so a target on the wrong side of entry fails here too
    # instead of hiding behind an absolute value.
    #
    # Only orders carrying BOTH legs are judged — reward/risk is meaningless
    # without a target, and most TradingView strategies send a stop only.
    if payload.signal in ("open_long", "open_short") \
       and tp_price is not None and sl_price is not None and _ref_price > 0:
        _long   = payload.signal == "open_long"
        _reward = (float(tp_price) - _ref_price) if _long else (_ref_price - float(tp_price))
        _risk   = (_ref_price - float(sl_price)) if _long else (float(sl_price) - _ref_price)
        if _reward <= 0 or _risk <= 0:
            _detail = (
                f"Rejected {payload.signal} for strategy {strategy_id}: bracket is on the "
                f"wrong side of the entry (ref={_ref_price} tp={tp_price} sl={sl_price})."
            )
            logger.warning(_detail)
            await _finalize_signal_log(pool, signal_log_id, 422, "guard_rejected", _detail, start_ms)
            raise HTTPException(status_code=422, detail=_detail)
        _rr = _reward / _risk
        if _rr < _MIN_RISK_REWARD:
            _detail = (
                f"Rejected {payload.signal} for strategy {strategy_id}: reward/risk "
                f"{_rr:.2f} is below the {_MIN_RISK_REWARD:.2f} floor "
                f"(ref={_ref_price} tp={tp_price} reward={_reward:.4f} "
                f"sl={sl_price} risk={_risk:.4f})."
            )
            logger.warning(_detail)
            await _finalize_signal_log(pool, signal_log_id, 422, "guard_rejected", _detail, start_ms)
            raise HTTPException(status_code=422, detail=_detail)
        logger.info(
            f"Reward/risk check passed: strategy={strategy_id} rr={_rr:.2f} "
            f"(ref={_ref_price} tp={tp_price} sl={sl_price})"
        )

    order_id = uuid.uuid4()

    if resolved.coupling_used:
        logger.info(
            f"Symbol coupling applied for order {order_id}: "
            f"incoming {payload.base_asset}-{payload.quote_asset} → "
            f"{resolved.execution_symbol} via {resolved.coupling_used}. "
            f"Price stripped: {resolved.price_stripped}"
        )

    # Decision-time mark snapshot (migration 070). Already in hand for a market open;
    # fetched here for a priced (limit) order and for every close signal, which never
    # reach the sizing read above. call_executor_get is bounded at 10s and never
    # raises, get_mark_price returns None on failure, and the try/except is a third
    # layer: an order must never fail because telemetry could not be gathered.
    if _decision_mark is None:
        try:
            _mp_snap = await get_mark_price(
                strategy.get("account_id") or "", resolved.execution_symbol
            )
            if _mp_snap:
                _decision_mark = Decimal(str(_mp_snap))
            else:
                logger.info(
                    f"strategy={strategy_id}: mark price unavailable for "
                    f"{resolved.execution_symbol} — order {order_id} proceeds with "
                    f"mark_price_at_decision NULL"
                )
        except Exception as _e:
            logger.warning(
                f"strategy={strategy_id}: decision-mark snapshot failed for "
                f"{resolved.execution_symbol}: {_e!r} — proceeding without it"
            )

    await _log_webhook_call(pool, strategy_id, 200)
    await _log_order(pool, payload, order_id, strategy_id, None, resolved.execution_symbol, effective_leverage, effective_margin_mode, signal_log_id, _decision_mark)

    _acct_id    = strategy.get("account_id") or ""
    _acct_label = await _get_account_label(pool, _acct_id)
    _strat_id   = strategy.get("id") or strategy_id
    await publish("orders:received", {
        "event":             "orders:received",
        "order_id":          str(order_id),
        "status":            "received",
        "symbol":            f"{payload.base_asset}-{payload.quote_asset}",
        "side":              payload.side,
        "size":              str(payload.size),
        "signal":            payload.signal,
        "signal_source":     payload.signal_source or "",
        "actual_fill_price": None,
        "account_id":        _acct_id,
        "account_label":     _acct_label,
        "strategy_id":       _strat_id,
        "timestamp":         datetime.now(timezone.utc).isoformat(),
    })

    asyncio.create_task(
        _process_order(
            pool, order_id, payload, strategy, resolved,
            price, tp_price, sl_price, effective_leverage, effective_margin_mode,
            signal_log_id=signal_log_id, start_ms=start_ms,
            account_id=_acct_id, account_label=_acct_label, strategy_id=_strat_id,
        )
    )

    return OrderResponse(order_id=order_id, status="received", message="OK")


async def _create_strategy_position(pool, payload: WebhookPayload, strategy: dict, opening_order_id: uuid.UUID, result: OrderResult, effective_leverage: int, effective_margin_mode: str = "isolated", fill_size=None) -> None:
    """Create a new strategy position record in the database."""
    async with pool.acquire() as conn:
        entry_price = result.actual_fill_price or payload.price or payload.indicator_price or 0
        # Use exchange-confirmed fill size when available (avoids lot-rounding drift).
        db_size = fill_size if fill_size is not None else payload.size

        # Look up pair_id
        pair = await conn.fetchrow(
            "SELECT tp.id FROM trading_pairs tp JOIN assets b ON tp.base_asset_id = b.id JOIN assets q ON tp.quote_asset_id = q.id WHERE b.symbol = $1 AND q.symbol = $2",
            payload.base_asset, payload.quote_asset
        )
        pair_id = pair['id'] if pair else None

        # Positions use long/short; orders use buy/sell
        pos_side = "long" if payload.side == "buy" else "short"

        position_id = await conn.fetchval(
            """
            INSERT INTO strategy_positions (
                strategy_id, exchange, symbol, pair_id, side, entry_price, size,
                leverage, margin_mode, opening_order_id, status, opened_at
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7,
                $8, $9, $10, 'open', NOW()
            )
            RETURNING id
            """,
            strategy['id'],
            strategy.get('exchange', 'auto'),
            f"{payload.base_asset}-{payload.quote_asset}",
            pair_id,
            pos_side,
            entry_price,
            db_size,
            effective_leverage,
            effective_margin_mode,
            opening_order_id,
        )

    await emit_notification("position.opened", {
        "position_id": str(position_id),
        "strategy_id": strategy['id'],
        "symbol": f"{payload.base_asset}-{payload.quote_asset}",
        "side": pos_side,
        "size": str(db_size),
        "entry_price": str(entry_price),
        "leverage": effective_leverage,
        "opened_at": datetime.now(timezone.utc).isoformat(),
    })


async def _apply_position_fill(
    pool, strategy: dict, payload: WebhookPayload, pos_symbol: str, opening_order_id: uuid.UUID,
    result: OrderResult, effective_leverage: int, effective_margin_mode: str = "isolated",
) -> None:
    """
    Top up an existing open leg for (strategy, pos_symbol, side) or create a new
    strategy_position via _create_strategy_position. Shared by the synchronous
    market/filled-limit path in _process_order and the reconciler's pending-limit fill
    detection, so a fill is materialized identically regardless of how it was detected.
    """
    pos_side = "long" if payload.side == "buy" else "short"
    fill_price_val = (
        result.actual_fill_price or payload.price or payload.indicator_price or Decimal("0")
    )
    # Use exchange-confirmed fill size if the caller supplied one (e.g. BloFin lot-rounding
    # means _to_contracts(payload.size) != payload.size; using the rounded-back base coins
    # keeps DB and exchange in sync).
    fill_size = result.actual_fill_size if result.actual_fill_size else payload.size

    async with pool.acquire() as conn:
        existing = await conn.fetchrow(
            """SELECT id, size, entry_price FROM strategy_positions
               WHERE strategy_id = $1 AND symbol = $2 AND side = $3
                 AND status = 'open'""",
            strategy['id'], pos_symbol, pos_side,
        )

        if existing:
            old_size  = Decimal(str(existing['size']))
            old_entry = Decimal(str(existing['entry_price']))
            new_size  = old_size + fill_size
            new_entry = (
                (old_entry * old_size + Decimal(str(fill_price_val)) * fill_size)
                / new_size
            )
            await conn.execute(
                """
                UPDATE strategy_positions
                SET size        = $1,
                    entry_price = $2,
                    updated_at  = NOW()
                WHERE id = $3
                """,
                new_size, new_entry, existing['id'],
            )
            logger.info(
                f"Topped up position {existing['id']} for {strategy['id']} "
                f"({pos_symbol} {pos_side}): "
                f"size {old_size}→{new_size}, entry {old_entry:.4f}→{new_entry:.4f}"
            )
        else:
            await _create_strategy_position(
                pool, payload, strategy, opening_order_id, result,
                effective_leverage, effective_margin_mode,
                fill_size=fill_size,
            )


async def close_strategy_position(
    pool,
    strategy: dict,
    symbol: str,
    side: str,
    close_size: Optional[Decimal] = None,
    closing_order_id: Optional[uuid.UUID] = None,
    reason: Optional[str] = None,
    skip_exchange: bool = False,
    fill_price=None,
    realized_pnl=None,
    close_fee=None,
) -> dict:
    """
    Canonical close/reduce routine. Atomic: exchange call before DB write.
    - close_size=None or >= open size  → full close (status='closed')
    - close_size < open size           → partial reduce (status stays 'open') — any
      resting TP/SL trigger is re-applied at the new, smaller size afterward (a
      resting trigger is not auto-resized by the exchange when the position shrinks)
    - skip_exchange=True               → exchange already executed; pass fill_price/realized_pnl
      (and close_fee, since there's no call_executor_close_position result to pull it from)
    - realized_pnl/close_fee are the RAW exchange-reported figures (what lands on the
      closing order's own pnl/exchange_fee columns, unchanged). strategy_positions.
      pnl_realized and the strategy's booked pnl/capital_allocation are NET of both this
      close's fee and the opening order's fee — the position-level number, unlike the
      order-level one, should reflect the real round-trip economic outcome.
    Returns a dict: {success, status, actual_fill_price, realized_pnl, ...} — realized_pnl
    in the return value stays the RAW figure, matching orders.pnl semantics.
    """
    from app.executor_client import call_executor_close_position, get_trigger_orders

    async with pool.acquire() as conn:
        pos = await conn.fetchrow(
            """
            SELECT sp.id, sp.size, sp.opening_order_id, sp.entry_price, sp.opened_at,
                   oo.exchange_fee AS open_fee
            FROM strategy_positions sp
            LEFT JOIN orders oo ON oo.id = sp.opening_order_id
            WHERE sp.strategy_id = $1 AND sp.symbol = $2 AND sp.side = $3 AND sp.status = 'open'
            """,
            strategy['id'], symbol, side,
        )

    if pos is None:
        logger.info(
            f"close_strategy_position: no open {side} {symbol} for strategy {strategy['id']}"
        )
        return {
            "success": False,
            "status": "no_position_to_close",
            "error_msg": f"No open {side} position for {symbol}",
        }

    current_size = Decimal(str(pos['size']))
    eff_close_size = (
        min(Decimal(str(close_size)), current_size)
        if close_size is not None else current_size
    )
    is_full = eff_close_size >= current_size
    acct_id = strategy.get('account_id') or ""

    # A partial reduce leaves any resting TP/SL sized to the OLD position — capture
    # its price(s) now, before anything changes, so they can be re-applied at the new
    # size once the reduce lands (modify-stops resolves the live size itself; the
    # tolerance is closed by resizing, not by inventing new stops).
    pre_tp = pre_sl = None
    pre_read_failed = False
    if not is_full:
        existing_triggers = await get_trigger_orders(acct_id, symbol, side=side)
        if existing_triggers is None:
            pre_read_failed = True
        else:
            for t in existing_triggers:
                px = t.get("triggerPx")
                if px is None:
                    continue
                if t.get("tpsl") == "tp":
                    pre_tp = float(px)
                elif t.get("tpsl") == "sl":
                    pre_sl = float(px)

    fee = close_fee
    if not skip_exchange:
        close_result = await call_executor_close_position(
            account_id=acct_id,
            symbol=symbol,
            side=side,
            size=eff_close_size if not is_full else None,
        )
        if not close_result.get('success'):
            return close_result
        fill_price   = close_result.get('actual_fill_price')
        realized_pnl = close_result.get('realized_pnl')
        fee          = close_result.get('fee')

        # Prefer what actually filled over what we asked for. The exchange rounds
        # the request to its lot step (0.002325 BTC -> 2.325 contracts -> 2.3),
        # and writing the request down instead left the DB size 0.000025 adrift
        # from the exchange on 2026-07-30, which the reconciler then flagged as a
        # divergence it will never heal (it refuses to grow a position).
        # Only trusted for a PARTIAL reduce: on a full close the position is
        # zeroed regardless, and a short fill there is a problem to surface, not
        # to silently adopt as the new truth.
        _filled = close_result.get('actual_fill_size')
        if _filled is not None and not is_full:
            try:
                _filled_dec = Decimal(str(_filled))
                if _filled_dec > 0 and _filled_dec != eff_close_size:
                    logger.info(
                        f"close_strategy_position: exchange filled {_filled_dec} of the "
                        f"{eff_close_size} requested for {symbol} {side} (lot rounding) "
                        f"— recording the fill"
                    )
                if _filled_dec > 0:
                    eff_close_size = min(_filled_dec, current_size)
            except (InvalidOperation, TypeError, ValueError):
                logger.warning(
                    f"close_strategy_position: unparseable actual_fill_size "
                    f"{_filled!r} for {symbol} {side} — keeping the requested size"
                )

    fill_price_f   = float(fill_price)   if fill_price   is not None else None
    realized_pnl_f = float(realized_pnl) if realized_pnl is not None else None

    # Net position-level pnl only for a FULL close — a partial reduce doesn't touch
    # pnl_realized at all (see the UPDATE below), so there's nothing to net here.
    open_fee_f = float(pos['open_fee']) if pos['open_fee'] is not None else 0.0
    close_fee_f = float(fee) if fee is not None else 0.0
    net_realized_pnl_f = (
        realized_pnl_f - open_fee_f - close_fee_f if realized_pnl_f is not None else None
    )

    # ── Give every executed close an order row ───────────────────────────
    # The tree lists a position's orders as `id = opening_order_id OR
    # closes_position_id = sp.id`, so a close with no order row is invisible:
    # position 7b023a64 had 74% taken off at 64932.3 on 2026-07-30 and showed
    # only its entry. Four callers reach here with closing_order_id=None —
    # manual_close, flatten_on_disable, flip_close, and the reconciler's partial
    # reduction — and every one of them left the same hole. The webhook path is
    # unaffected: it creates its order first and passes the id in.
    #
    # This is the same synthetic row _handle_full_external_close already writes
    # for full external closes, moved here so the partial and manual paths get it
    # too. It also fixes an under-count: the reconciler sums
    # `orders.pnl WHERE closes_position_id = sp.id` as prior_close_pnl, and
    # closes that never got a row were missing from that sum.
    if closing_order_id is None:
        _close_side   = "sell" if side == "long" else "buy"
        _close_signal = (
            "exchange_close" if reason == "Closed on exchange"
            else ("close_long" if side == "long" else "close_short")
        )
        _source = {
            "manual_close":       "manual",
            "Closed on exchange": "reconciler",
        }.get(reason or "", "system")
        try:
            async with pool.acquire() as conn:
                _row = await conn.fetchrow(
                    """
                    INSERT INTO orders
                      (symbol, side, signal, order_type, size, platform,
                       strategy_id, account_id, status, actual_fill_price,
                       pnl, raw_webhook, signal_source, exchange_fee)
                    VALUES
                      ($1, $2, $3, 'market', $4, 'exchange',
                       $5, $6, 'filled', $7,
                       $8, '{}'::jsonb, $9, $10)
                    RETURNING id
                    """,
                    symbol, _close_side, _close_signal, float(eff_close_size),
                    strategy['id'], acct_id or None,
                    fill_price_f, realized_pnl_f, _source,
                    float(fee) if fee is not None else None,
                )
            closing_order_id = _row["id"]
        except Exception as _oe:
            # The close itself already executed on the exchange — a missing audit
            # row must not roll it back or report failure.
            logger.error(
                f"close_strategy_position: close executed for position {pos['id']} "
                f"but creating its order row failed: {_oe}"
            )

    async with pool.acquire() as conn:
        async with conn.transaction():
            if is_full:
                updated = await conn.fetchrow(
                    """
                    UPDATE strategy_positions
                    SET status           = 'closed',
                        closing_price    = $1,
                        pnl_realized     = CASE WHEN $2::numeric IS NOT NULL THEN $2::numeric
                                                ELSE pnl_realized END,
                        closing_order_id = $3,
                        close_reason     = $4,
                        closed_at        = NOW(),
                        updated_at       = NOW()
                    WHERE id = $5 AND status = 'open'
                    RETURNING id
                    """,
                    fill_price_f,
                    net_realized_pnl_f,
                    closing_order_id,
                    reason,
                    pos['id'],
                )
            else:
                updated = await conn.fetchrow(
                    """
                    UPDATE strategy_positions
                    SET size       = size - $1,
                        updated_at = NOW()
                    WHERE id = $2 AND status = 'open'
                    RETURNING id
                    """,
                    eff_close_size,
                    pos['id'],
                )

            if updated is not None and closing_order_id is not None:
                await conn.execute(
                    "UPDATE orders SET closes_position_id = $1 WHERE id = $2",
                    pos['id'],
                    closing_order_id,
                )

    if updated is None:
        logger.warning(f"close_strategy_position: race condition on position {pos['id']}")
        return {
            "success": False,
            "status": "race_condition",
            "error_msg": "Position already closed by concurrent request",
        }

    if not is_full:
        await _resize_stops_after_partial_close(
            pool, acct_id, symbol, side,
            pre_tp, pre_sl, pre_read_failed,
            opening_order_id=pos['opening_order_id'],
        )

    logger.info(
        f"{'Closed' if is_full else 'Partially closed'} position {pos['id']} "
        f"for strategy {strategy['id']} ({symbol} {side}), "
        f"close_size={eff_close_size}, fill={fill_price_f}, "
        f"pnl_gross={realized_pnl_f}, pnl_net={net_realized_pnl_f}"
    )

    if is_full:
        await emit_notification("position.closed", {
            "position_id": str(pos['id']),
            "strategy_id": strategy['id'],
            "symbol": symbol,
            "side": side,
            "size": str(pos['size']),
            "entry_price": str(pos['entry_price']),
            "opened_at": pos['opened_at'].isoformat(),
            "closing_price": fill_price_f,
            "pnl_realized": net_realized_pnl_f,
            "close_reason": reason,
            "closed_at": datetime.now(timezone.utc).isoformat(),
        })

    if is_full and net_realized_pnl_f is not None:
        await _book_realized_pnl(pool, strategy['id'], net_realized_pnl_f)

    ret: dict = {
        "success":           True,
        "status":            "filled",
        "actual_fill_price": fill_price,
        "realized_pnl":      realized_pnl,
        "fee":               fee,
        "is_full_close":     is_full,
        "position_id":       str(pos['id']),
    }
    if not skip_exchange:
        ret["exchange_order_id"] = close_result.get('exchange_order_id')
        ret["raw_response"] = close_result.get('raw_response')
    return ret


async def _resize_stops_after_partial_close(
    pool,
    acct_id: str,
    symbol: str,
    side: str,
    pre_tp: Optional[float],
    pre_sl: Optional[float],
    pre_read_failed: bool,
    opening_order_id: Optional[uuid.UUID],
) -> None:
    """
    After a partial close/reduce lands, re-apply the position's TP/SL at the prices
    captured before the reduce (by close_strategy_position, via get_trigger_orders) —
    modify-stops resolves the now-smaller live position_size itself, so re-placing the
    SAME prices resizes the resting trigger(s) to match. If that pre-read was unknown,
    fall back to the stops recorded on the position's opening order. If neither source
    yields a price, nothing is re-applied (a confirmed-empty pre-read means there was
    nothing to resize; an unknown-with-no-fallback is logged, not swallowed).
    """
    from app.executor_client import call_executor_modify_stops

    tp_price, sl_price = pre_tp, pre_sl

    if pre_read_failed:
        tp_price = sl_price = None
        if opening_order_id is not None:
            async with pool.acquire() as conn:
                rec = await conn.fetchrow(
                    "SELECT tp_price, sl_price FROM orders WHERE id = $1",
                    opening_order_id,
                )
            if rec:
                tp_price = float(rec['tp_price']) if rec['tp_price'] is not None else None
                sl_price = float(rec['sl_price']) if rec['sl_price'] is not None else None
        logger.warning(
            f"close_strategy_position: pre-close trigger read UNKNOWN for {symbol} {side}"
            f" — falling back to opening-order stops (tp={tp_price}, sl={sl_price})"
        )

    if tp_price is None and sl_price is None:
        if pre_read_failed:
            logger.error(
                f"close_strategy_position: could not determine TP/SL to resize after "
                f"partial close of {symbol} {side} (pre-read unknown, no recorded "
                f"fallback) — any resting trigger may now be OVERSIZED relative to "
                f"the reduced position"
            )
            if opening_order_id is not None:
                await _flag_sl_unconfirmed(
                    pool, opening_order_id,
                    "partial-close stop resize could not be attempted — TP/SL price "
                    "unknown (pre-read failed, no recorded fallback)",
                )
        return  # confirmed-empty pre-read: no resting stops, nothing to resize

    result = await call_executor_modify_stops(
        account_id=acct_id, symbol=symbol, side=side,
        tp_price=tp_price, sl_price=sl_price,
    )
    sl_ok = result.get("sl_ok")
    tp_ok = result.get("tp_ok")
    if sl_price is not None and sl_ok is not True:
        logger.error(
            f"close_strategy_position: post-partial-close stop resize FAILED to confirm "
            f"SL for {symbol} {side} — position may be UNPROTECTED at the new size: "
            f"{result.get('error_msg')}"
        )
        if opening_order_id is not None:
            await _flag_sl_unconfirmed(pool, opening_order_id, result.get("error_msg"))
    elif tp_price is not None and tp_ok is not True:
        logger.warning(
            f"close_strategy_position: post-partial-close TP resize did not land for "
            f"{symbol} {side} (sl_ok={sl_ok}): {result.get('error_msg')}"
        )
    else:
        logger.info(
            f"close_strategy_position: resized resting stops for {symbol} {side} to the "
            f"new position size (sl_ok={sl_ok}, tp_ok={tp_ok})"
        )


async def _flag_sl_unconfirmed(pool, opening_order_id: uuid.UUID, detail: Optional[str]) -> None:
    """Write the same self-heal flag the post-fill reconciler path uses (see
    reconciler._is_guard_managed) so the liquidation-safety guard picks up a
    genuinely-missing resting SL on its next pass instead of it staying silent."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE orders
            SET signal_metadata = COALESCE(signal_metadata, '{}'::jsonb) || $1::jsonb,
                updated_at = NOW()
            WHERE id = $2
            """,
            json.dumps({
                "sl_placement_unconfirmed":       True,
                "sl_placement_unconfirmed_at":     datetime.now(timezone.utc).isoformat(),
                "sl_placement_unconfirmed_detail": detail,
            }),
            opening_order_id,
        )
    logger.error(
        f"close_strategy_position: flagged opening_order={opening_order_id} for "
        f"liquidation-safety guard self-heal next pass"
    )


async def sync_position_pnl(pool) -> None:
    """Propagate realized PnL from closing orders to positions, and book the strategy's
    allocation on the pnl_realized NULL->value transition (the external-close booking point).
    Idempotent: a row is booked once, when it first goes NULL -> value.

    sub.total is NET of fees: gross pnl from the closing order(s) minus their own
    exchange_fee, minus the opening order's exchange_fee. orders.pnl itself stays the raw
    exchange-reported figure — only this position-level rollup (and the strategy booking
    it feeds) reflects the real round-trip economic outcome."""
    async with pool.acquire() as conn:
        # (1) First attribution (NULL -> value): set AND book.
        newly = await conn.fetch(
            """
            UPDATE strategy_positions sp
            SET pnl_realized = sub.total,
                updated_at   = NOW()
            FROM (
                SELECT o.closes_position_id AS pid,
                       COALESCE(SUM(o.pnl), 0) - COALESCE(SUM(o.exchange_fee), 0)
                           - COALESCE(oo.exchange_fee, 0) AS total
                FROM orders o
                JOIN strategy_positions sp2 ON sp2.id = o.closes_position_id
                LEFT JOIN orders oo ON oo.id = sp2.opening_order_id
                WHERE o.closes_position_id IS NOT NULL AND o.pnl IS NOT NULL
                GROUP BY o.closes_position_id, oo.exchange_fee
            ) sub
            WHERE sp.id = sub.pid
              AND sp.pnl_realized IS NULL
              -- Only a CLOSED position is booked here. A partial close links its
              -- order to the still-open position; booking it then, and again when
              -- close_strategy_position books the final leg and branch (2) books
              -- the correction, counted every partial twice (sol-ai-6486 +64.15).
              AND sp.status = 'closed'
            RETURNING sp.id, sp.strategy_id, sp.pnl_realized
            """
        )
        # (2) Corrections (already-booked, value changed): update, and book the
        # DELTA. This used to update the position and deliberately not re-book,
        # to avoid double-counting the whole figure — but that left the strategy
        # permanently behind its own positions. social-btc-astro booked 1.609267
        # for position 75c43386 at close, a later correction moved its
        # pnl_realized to 3.481933, and strategies.pnl_total kept the old number:
        # 5.099169 booked against 6.971835 of closed positions, adrift by exactly
        # the 1.872666 difference. capital_allocation is derived from that total,
        # so the error feeds straight into position sizing and the drawdown stop.
        #
        # Booking (new - old) is the correct middle ground: the original amount
        # stays booked once, and only the revision moves the total. It stays
        # idempotent through the IS DISTINCT FROM guard — once the value settles,
        # no row is returned and nothing is booked.
        corrected = await conn.fetch(
            """
            WITH sub AS (
                SELECT o.closes_position_id AS pid,
                       COALESCE(SUM(o.pnl), 0) - COALESCE(SUM(o.exchange_fee), 0)
                           - COALESCE(oo.exchange_fee, 0) AS total
                FROM orders o
                JOIN strategy_positions sp2 ON sp2.id = o.closes_position_id
                LEFT JOIN orders oo ON oo.id = sp2.opening_order_id
                WHERE o.closes_position_id IS NOT NULL AND o.pnl IS NOT NULL
                GROUP BY o.closes_position_id, oo.exchange_fee
            ),
            changed AS (
                SELECT sp.id, sp.strategy_id,
                       sp.pnl_realized AS prev,
                       sub.total       AS next
                FROM strategy_positions sp
                JOIN sub ON sp.id = sub.pid
                WHERE sp.pnl_realized IS NOT NULL
                  AND sp.pnl_realized IS DISTINCT FROM sub.total
            )
            UPDATE strategy_positions sp
            SET pnl_realized = changed.next,
                updated_at   = NOW()
            FROM changed
            WHERE sp.id = changed.id
            RETURNING sp.id, changed.strategy_id, changed.prev, changed.next
            """
        )
    for r in newly:
        await _book_realized_pnl(pool, str(r['strategy_id']), r['pnl_realized'])
    for r in corrected:
        delta = float(r['next']) - float(r['prev'])
        logger.info(
            f"sync_position_pnl: position {r['id']} pnl_realized corrected "
            f"{r['prev']} -> {r['next']}, booking delta {delta:+.8f} to {r['strategy_id']}"
        )
        await _book_realized_pnl(pool, str(r['strategy_id']), delta)


async def _process_order(
    pool, order_id: uuid.UUID, payload: WebhookPayload, strategy: dict, resolved,
    price, tp_price, sl_price, effective_leverage: int, effective_margin_mode: str = "isolated",
    signal_log_id: Optional[int] = None, start_ms: float = 0.0,
    account_id: str = "", account_label: str = "", strategy_id: str = "",
):
    try:
        # Record last signal timestamp (best-effort, non-blocking)
        try:
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE strategies SET last_signal_at = NOW() WHERE id = $1",
                    strategy['id'],
                )
        except Exception as e:
            logger.warning(f"Failed to update last_signal_at for {strategy['id']}: {e}")

        # ── Handle target_position = "flat" ──────────────────────────────
        if payload.target_position == "flat":
            flat_symbol = resolved.execution_symbol

            # Look up open position by execution symbol (not by recency)
            async with pool.acquire() as conn:
                # Every open leg, not the first one found: on a hedge account a
                # strategy can hold a long AND a short on this symbol, and closing
                # one while reporting success would leave the other running with the
                # caller believing it was shut.
                open_legs = await conn.fetch(
                    """
                    SELECT symbol, side
                    FROM strategy_positions
                    WHERE strategy_id = $1 AND symbol = $2 AND status = 'open'
                    ORDER BY side
                    """,
                    strategy['id'], flat_symbol,
                )

            # target_position=flat is two different instructions depending on the
            # signal it rides on. A close_long/close_short means "close THIS leg
            # whole" — the flag is there to say the size field is not what decides
            # the quantity — so it must not reach across to the other leg. Only a
            # flat carried by an entry signal means "be flat in this symbol", and
            # that one takes every leg. On a net account there is only ever one leg,
            # so this distinction changes nothing there.
            _flat_side = {"close_long": "long", "close_short": "short"}.get(payload.signal)
            if _flat_side:
                _other = [l for l in open_legs if l["side"] != _flat_side]
                open_legs = [l for l in open_legs if l["side"] == _flat_side]
                if _other:
                    logger.info(
                        f"target_position=flat on {payload.signal} for {strategy['id']}: "
                        f"closing the {_flat_side} leg of {flat_symbol} only, leaving "
                        f"{', '.join(l['side'] for l in _other)} open"
                    )

            if not open_legs:
                logger.info(
                    f"target_position=flat for {strategy['id']}: "
                    f"no open {(_flat_side + ' ') if _flat_side else ''}"
                    f"{flat_symbol} position — ignoring"
                )
                await _update_order_status(pool, order_id, "no_position", payload, None, account_id, account_label, strategy_id)
                return

            leg_results = []
            for leg in open_legs:
                leg_results.append(await close_strategy_position(
                    pool, strategy,
                    symbol=leg["symbol"],
                    side=leg["side"],
                    closing_order_id=order_id,
                    reason="signal_flat",
                ))

            # The order row can only carry one outcome, so it carries the honest
            # worst case: a partly-failed flatten must not be recorded as filled.
            close_result = next(
                (r for r in leg_results if not r.get("success")), leg_results[0]
            )

            logger.info(
                f"Flat signal processed for strategy {strategy['id']}: "
                f"{len(leg_results)} leg(s) on {flat_symbol}, results = "
                + ", ".join(f"{l['side']}:{r.get('status')}"
                            for l, r in zip(open_legs, leg_results))
            )

            flat_order_result = None
            if close_result.get("success"):
                fp = close_result.get("actual_fill_price")
                rp = close_result.get("realized_pnl")
                fe = close_result.get("fee")
                flat_order_result = OrderResult(
                    success=True,
                    status="filled",
                    exchange_order_id=close_result.get("exchange_order_id"),
                    raw_response=close_result.get("raw_response"),
                    actual_fill_price=Decimal(str(fp)) if fp is not None else None,
                    realized_pnl=Decimal(str(rp))      if rp is not None else None,
                    fee=Decimal(str(fe))               if fe is not None else None,
                )

            await _update_order_status(
                pool, order_id,
                close_result.get("status", "route_failed"),
                payload,
                flat_order_result,
                account_id,
                account_label,
                strategy_id,
            )

            return
        # ── End flat signal handler ───────────────────────────────────────

        # ── Resolve account_id from strategy record ──────────────────────────
        account_id = strategy.get("account_id") or "acc_blofin_demo_default"

        pos_symbol = resolved.execution_symbol

        # ── Close signals: route through the safe reduce-only close path ──────
        # close_strategy_position(skip_exchange=False) calls the adapter's
        # close_position() which uses a dedicated close endpoint (full) or
        # reduce-only order (partial) — never an uncapped market order.
        if payload.signal in ("close_long", "close_short"):
            pos_side = "long" if payload.signal == "close_long" else "short"
            close_result = await close_strategy_position(
                pool, strategy,
                symbol=resolved.execution_symbol,
                side=pos_side,
                close_size=payload.size,      # clamped to open size inside routine
                closing_order_id=order_id,
                skip_exchange=False,
                reason="signal_close",
            )

            order_result = None
            if close_result.get("success"):
                fp = close_result.get("actual_fill_price")
                rp = close_result.get("realized_pnl")
                fe = close_result.get("fee")
                order_result = OrderResult(
                    success=True,
                    status="filled",
                    exchange_order_id=close_result.get("exchange_order_id"),
                    raw_response=close_result.get("raw_response"),
                    actual_fill_price=Decimal(str(fp)) if fp is not None else None,
                    realized_pnl=Decimal(str(rp)) if rp is not None else None,
                    fee=Decimal(str(fe)) if fe is not None else None,
                )

            await _update_order_status(
                pool, order_id,
                close_result.get("status", "route_failed"),
                payload, order_result, account_id, account_label, strategy_id,
            )
            await _finalize_signal_log(
                pool, signal_log_id, 200,
                "filled" if close_result.get("success") else "route_failed",
                close_result.get("error_msg"), start_ms,
            )
            return
        # ── End close handler ────────────────────────────────────────────────

        # ── Step 6: Same-symbol guard (open signals only) ─────────────────────
        if payload.signal in ("open_long", "open_short"):
            _conflict_reason = None
            try:
                async with pool.acquire() as conn:
                    _conflict_rows = await conn.fetch(
                        """
                        SELECT sp.strategy_id, sp.side
                        FROM strategy_positions sp
                        JOIN strategies s ON sp.strategy_id = s.id
                        WHERE s.account_id   = $1
                          AND sp.symbol      = $2
                          AND sp.status      = 'open'
                          AND sp.strategy_id != $3
                          AND s.enabled      = true
                        """,
                        account_id, pos_symbol, strategy['id'],
                    )
                if _conflict_rows:
                    _open_sides = {r['side'] for r in _conflict_rows}
                    _our_side   = "long" if payload.signal == "open_long" else "short"
                    _opposite   = "short" if _our_side == "long" else "long"
                    _hedge      = await _account_position_mode(pool, account_id) == "hedge"
                    # On a hedge account the opposite side is no longer a conflict —
                    # it is a second, independently-managed leg on the exchange, which
                    # is the whole point of the mode. The SAME side still is: two
                    # strategies long the same coin still merge into one exchange
                    # position with no way to tell whose size is whose, in hedge mode
                    # exactly as in net mode.
                    if _hedge:
                        _conflict_reason = (
                            "same_symbol_conflict" if _our_side in _open_sides else None
                        )
                    else:
                        # status must fit varchar(20); "same_symbol_conflict"=19, "opp_pos_conflict"=16
                        _conflict_reason = (
                            "opp_pos_conflict" if _opposite in _open_sides
                            else "same_symbol_conflict"
                        )
            except Exception as e:
                logger.warning(f"Same-symbol guard DB query failed (continuing): {e}")

            if _conflict_reason:
                logger.warning(
                    f"Strategy {strategy['id']} {payload.signal} rejected: "
                    f"{_conflict_reason} on {pos_symbol} (account={account_id})"
                )
                await _update_order_status(pool, order_id, _conflict_reason, payload, None, account_id, account_label, strategy_id)
                await _finalize_signal_log(pool, signal_log_id, 200, "guard_rejected", _conflict_reason, start_ms)
                return

        # ── Step 7: Min-order-value guard ─────────────────────────────────────
        # Fetch per-instrument min base size from executor; fall back to $1 floor
        _min_base_size = 0.0
        try:
            from app.executor_client import call_executor_get
            _instr_info = await call_executor_get(
                f"/accounts/{account_id}/min-order-size/{pos_symbol}"
            )
            _min_base_size = float(_instr_info.get("min_base_size") or 0.0)
        except Exception as _e:
            logger.warning(f"min-order-size lookup failed for {pos_symbol}: {_e}")

        _price_est  = float(payload.indicator_price or payload.price or 0)
        _order_size = float(payload.size)
        _notional   = _order_size * _price_est
        _size_rejected = (
            (_min_base_size > 0 and _order_size < _min_base_size)
            or (_price_est > 0 and _notional < 1.0)
        )
        if _size_rejected:
            logger.warning(
                f"Order {order_id} rejected: size={_order_size} "
                f"(min_base={_min_base_size:.8g}), "
                f"notional={_notional:.4f} (size={payload.size}, price={_price_est})"
            )
            await _update_order_status(pool, order_id, "size_too_small", payload, None, account_id, account_label, strategy_id)
            await _finalize_signal_log(pool, signal_log_id, 200, "guard_rejected", "size_too_small", start_ms)
            return

        # ── Build OrderRequest for executor ──────────────────────────────────
        order_request = {
            "order_id":       str(order_id),
            "account_id":     account_id,
            "symbol":         pos_symbol,
            "side":           payload.side,
            "signal":         payload.signal,
            "order_type":     payload.order_type,
            "size":           str(payload.size),
            "price":          str(price)    if price    else None,
            "leverage":       effective_leverage,
            "margin_mode":    effective_margin_mode,
            "tp_price":       str(tp_price) if tp_price else None,
            "sl_price":       str(sl_price) if sl_price else None,
            "config":         json.loads(strategy["config"]) if strategy.get("config") else {},
            "signal_log_id":  signal_log_id,
        }

        # ── Call executor ─────────────────────────────────────────────────────
        from app.executor_client import call_executor
        exec_result = await call_executor(order_request)
        result      = OrderResult(**exec_result)
        final_status = result.status

        await _update_order_status(pool, order_id, final_status, payload, result, account_id, account_label, strategy_id)
        # Outcome mirrors the order's actual exchange status: a resting limit is "pending"
        # (not "filled") so the signal log doesn't misreport a phantom fill.
        if result.status == "filled":
            _outcome = "filled"
        elif result.status == "pending":
            _outcome = "pending"
        else:
            _outcome = "route_failed"
        await _finalize_signal_log(
            pool, signal_log_id, 200, _outcome, result.error_msg, start_ms,
        )

        logger.info(f"Order {order_id} processed for strategy {strategy['id']}: {final_status}")

        # Only a CONFIRMED fill creates/tops-up a position. A resting limit
        # (status="pending") must not — the reconciler materializes it once the
        # exchange actually confirms the fill (see _reconcile_pending_orders).
        if result.status == "filled" and payload.base_asset and payload.quote_asset and payload.size:

            # ── Open path: top-up existing or create new position ─────────────
            # (Close signals returned early above via the unified close handler.)
            if payload.signal in ("open_long", "open_short"):
                pos_side = "long" if payload.signal == "open_long" else "short"
                await _apply_position_fill(
                    pool, strategy, payload, pos_symbol, order_id, result,
                    effective_leverage, effective_margin_mode,
                )

                # ── Fill-price stop revalidation ──────────────────────────────
                # The attached SL/TP were computed from a pre-fill reference
                # price; market slippage can leave them degenerate or on the
                # wrong side of the actual fill (seen live: a short filled
                # below its own TP). Re-anchor and modify exchange-side stops.
                if result.actual_fill_price and (tp_price is not None or sl_price is not None):
                    from app.stop_revalidation import revalidate_stops_for_fill
                    _stop_ref = (
                        (payload.signal_metadata or {}).get("entry_ref")
                        or payload.indicator_price or price or result.actual_fill_price
                    )
                    # A bracket asked for in distances (AI market entries) is
                    # re-anchored on any material slippage, not only when a leg
                    # ends up wrong-side: the distances ARE the request, and
                    # letting them drift silently rewrites the reward/risk the
                    # position was sized for.
                    _sl_final, _tp_final, _stop_changes = revalidate_stops_for_fill(
                        pos_side, _stop_ref, result.actual_fill_price,
                        sl_price=sl_price, tp_price=tp_price,
                        distance_based=bool(
                            (payload.signal_metadata or {}).get("stops_from_pct")
                        ),
                    )
                    if _stop_changes:
                        from app.executor_client import call_executor_modify_stops
                        _fix = await call_executor_modify_stops(
                            account_id=account_id, symbol=pos_symbol, side=pos_side,
                            tp_price=float(_tp_final) if _tp_final is not None else None,
                            sl_price=float(_sl_final) if _sl_final is not None else None,
                        )
                        if not _fix.get("success"):
                            logger.error(
                                f"Order {order_id}: fill-price stop re-anchor FAILED to land "
                                f"on exchange — stops may sit wrong-side of fill "
                                f"{result.actual_fill_price}: {_fix.get('error_msg')}"
                            )
                        try:
                            async with pool.acquire() as conn:
                                await conn.execute(
                                    """
                                    UPDATE orders
                                    SET sl_price = COALESCE($2, sl_price),
                                        tp_price = COALESCE($3, tp_price),
                                        signal_metadata = COALESCE(signal_metadata, '{}'::jsonb) || $4::jsonb,
                                        updated_at = NOW()
                                    WHERE id = $1
                                    """,
                                    order_id, _sl_final, _tp_final,
                                    json.dumps({
                                        "stops_reanchored_to_fill": _stop_changes,
                                        "fill_price_at_reanchor":   str(result.actual_fill_price),
                                        "reanchor_landed":          bool(_fix.get("success")),
                                    }),
                                )
                        except Exception as _exc:
                            logger.error(
                                f"Order {order_id}: failed to persist re-anchored stops: {_exc}"
                            )

                # ── Flip: if exchange netted an opposite position, close its DB leg ──
                # Netting is exactly what hedge mode abolishes: there, an entry that
                # comes back carrying realised PnL did NOT eat the opposite leg (which
                # is alive and separately tracked), so running this would close a live
                # position in the DB while it still sits on the exchange. The inference
                # is only valid on a net account.
                flip_pnl = exec_result.get("pnl") or exec_result.get("realized_pnl")
                if await _account_position_mode(pool, account_id) == "hedge":
                    if flip_pnl is not None and float(flip_pnl) != 0:
                        logger.info(
                            f"Hedge account {account_id}: entry on {pos_symbol} reported "
                            f"pnl={flip_pnl} — not treating it as a flip, both legs stand"
                        )
                elif flip_pnl is not None and float(flip_pnl) != 0:
                    opposite_side = "short" if pos_side == "long" else "long"
                    try:
                        async with pool.acquire() as conn:
                            opp_leg = await conn.fetchrow(
                                """SELECT id FROM strategy_positions
                                   WHERE strategy_id=$1 AND symbol=$2 AND side=$3
                                     AND status='open'""",
                                strategy['id'], pos_symbol, opposite_side,
                            )
                        if opp_leg:
                            await close_strategy_position(
                                pool, strategy,
                                symbol=pos_symbol,
                                side=opposite_side,
                                skip_exchange=True,
                                realized_pnl=flip_pnl,
                                fill_price=result.actual_fill_price,
                                reason="flip_close",
                            )
                        else:
                            logger.warning(
                                f"Flip PnL={flip_pnl} from executor but no opposite "
                                f"{opposite_side} leg for strategy {strategy['id']} "
                                f"{pos_symbol} — booking directly"
                            )
                            await _book_realized_pnl(pool, strategy['id'], flip_pnl)
                    except Exception as _fe:
                        logger.warning(
                            f"Flip PnL handling failed for strategy {strategy['id']}: {_fe}"
                        )

    except Exception as e:
        logger.exception(f"Error processing order {order_id}: {e}")
        await _update_order_status(pool, order_id, "route_failed", payload, None, account_id, account_label, strategy_id)
        await _finalize_signal_log(pool, signal_log_id, 200, "route_failed", str(e), start_ms)
