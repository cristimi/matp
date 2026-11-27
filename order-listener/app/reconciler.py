"""
Reconciler: detects external position changes (closes, liquidations, partial reductions)
and syncs the DB. Uses a miss-streak counter to avoid acting on transient API glitches.

Safety rule: never close or shrink a row on a single exchange read.
A discrepancy must hold for RECONCILE_MISS_THRESHOLD consecutive passes before acting.
"""

import asyncio
import logging
import os
import uuid
from decimal import Decimal
from typing import Optional

logger = logging.getLogger(__name__)

RECONCILE_MISS_THRESHOLD: int = int(os.environ.get("RECONCILE_MISS_THRESHOLD", "3"))
_SIZE_EPSILON_ABS = Decimal("0.000001")          # absolute floor
_SIZE_EPSILON_REL = Decimal("0.005")             # 0.5% of db_size — absorbs lot-rounding drift

# How near an externally-detected fill must land to a resting SL/TP before the close
# is named after that trigger rather than the generic "Closed on exchange". Ordinary
# trigger slippage is far tighter than this — the 2026-07-30 SOL stop-out filled
# 0.003% from its trigger — so 0.15% leaves room for a fast market while staying well
# inside the distance any sane stop keeps from its take-profit.
_TRIGGER_MATCH_TOL_PCT = 0.15

# Liquidation-safety guard (Phase 3, safety-sl-fix-report.md): when an active SL is
# found on the wrong side of live liquidation, tighten it to land this fraction of the
# entry->liquidation distance back from liq, toward entry. 10% is comparable in
# magnitude to the Phase 1/2 open-time conservatism buffer (both land the tightened
# BTC-40x-short case within ~1% of each other — see the phase 3 report) while being
# proportional to the actual live distance rather than a fixed price offset, so it
# scales sensibly across symbols/leverage.
_TIGHTEN_MARGIN_FRAC = Decimal("0.10")
# Absolute floor for the pull-back, as a fraction of entry price — guards the edge case
# where entry->liq distance is itself tiny (extreme leverage), where 10% of it could be
# smaller than exchange tick/rounding noise and risk landing back on the unsafe side.
_TIGHTEN_MIN_MARGIN_FRAC = Decimal("0.0005")
# Hard cap: never pull back more than this fraction of the distance, so a pathological
# tiny-distance case can't push the new SL past entry itself.
_TIGHTEN_MAX_MARGIN_FRAC = Decimal("0.90")


async def reconcile_once(pool) -> None:
    """
    Single reconciliation pass:
    0. Reconcile pending (resting) limit orders — detect fills/cancels.
    1. Load all open positions grouped by account.
    2. Fetch live exchange positions per account.
    3. Compare and update miss counters; act when threshold reached.
    4. Run sync_position_pnl to propagate realized PnL from close orders.
    """
    from app.executor_client import get_account_positions, get_position_history
    from app.webhook_handler import close_strategy_position, sync_position_pnl

    # Pending-order reconciliation runs unconditionally (independent of whether any
    # position rows exist yet — a strategy's very first order may still be resting).
    await _reconcile_pending_orders(pool)

    # Load open positions with account_id from strategy
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT sp.id, sp.strategy_id, sp.symbol, sp.side,
                   sp.size, sp.opened_at, sp.reconcile_miss_count,
                   sp.reconcile_divergent, sp.opening_order_id,
                   s.account_id
            FROM strategy_positions sp
            JOIN strategies s ON sp.strategy_id = s.id
            WHERE sp.status = 'open'
              AND COALESCE(s.is_deleted, false) = false
            """
        )

    if not rows:
        await sync_position_pnl(pool)
        await _recover_manual_close_pnl(pool)
        return

    # Excursion telemetry (migration 069). Runs before any miss-count processing so the
    # final sample of a position's life is taken on the same pass that may close it.
    # Write-only: nothing below reads mfe/mae, and a failure here must never affect
    # reconciliation, hence the blanket catch.
    try:
        await _sample_excursions(pool, rows)
    except Exception as e:
        logger.error(f"reconciler: excursion sampling failed (non-fatal): {e}", exc_info=True)

    # Profit lock (migration 076): bank part of a winner at a fixed R multiple, for
    # strategies that opt in (strategies.profit_lock_r). Its own catch, so a failure
    # here can never stop the rest of the reconciliation pass.
    try:
        from app.profit_lock import run_profit_locks
        await run_profit_locks(pool)
    except Exception as e:
        logger.error(f"reconciler: profit lock failed (non-fatal): {e}", exc_info=True)

    # Group open positions by account_id
    by_account: dict[str, list] = {}
    for row in rows:
        acct = row["account_id"]
        if acct not in by_account:
            by_account[acct] = []
        by_account[acct].append(row)

    # Fetch live exchange positions once per account.
    # get_account_positions returns None when the exchange/executor is unreachable (UNKNOWN).
    # UNKNOWN must NOT be treated as "no positions": we skip the whole account this pass so a
    # transient outage can never close or shrink a position. The rows stay 'open' in the DB
    # (the dashboard renders them as stale).
    exchange_map: dict[str, dict[tuple, Decimal]] = {}
    unknown_accounts: set[str] = set()
    for acct_id in by_account:
        positions = await get_account_positions(acct_id)
        if positions is None:
            unknown_accounts.add(acct_id)
            logger.warning(
                f"reconciler: positions UNKNOWN for account {acct_id} "
                f"(exchange/executor unreachable) — leaving its "
                f"{len(by_account[acct_id])} open position(s) untouched this pass"
            )
            continue
        pos_map: dict[tuple, Decimal] = {}
        raw_by_key: dict[tuple, dict] = {}
        for p in positions:
            try:
                sym  = p.get("symbol") or p.get("instId") or ""
                side = (p.get("side") or "").lower()
                size = Decimal(str(p.get("size") or "0"))
                if sym and side and size > 0:
                    pos_map[(sym, side)] = size
                    raw_by_key[(sym, side)] = p
            except Exception as e:
                logger.warning(f"reconciler: bad position entry from exchange: {p}: {e}")
        exchange_map[acct_id] = pos_map
        logger.debug(f"reconciler: account {acct_id} has {len(pos_map)} live positions")

        # Belt-and-suspenders liquidation-safety guard: backfill liquidation_price and
        # detect/tighten any SL on the wrong side of the exchange's own live liq price.
        # Uses the positions/rows already fetched above — no extra position reads.
        await _guard_liquidation_safety(pool, acct_id, by_account[acct_id], raw_by_key)

    # Process each open DB row
    for row in rows:
        acct_id   = row["account_id"]
        if acct_id in unknown_accounts:
            # Exchange state UNKNOWN this pass — do not increment misses, do not act.
            continue
        pos_id    = row["id"]
        symbol    = row["symbol"]
        side      = row["side"]
        db_size   = Decimal(str(row["size"]))
        miss_count = row["reconcile_miss_count"]
        opened_at  = row["opened_at"]

        ex_map  = exchange_map.get(acct_id, {})
        ex_size = ex_map.get((symbol, side))  # None if not found

        if ex_size is None:
            ex_size_dec = Decimal("0")
        else:
            ex_size_dec = ex_size

        size_diff = db_size - ex_size_dec
        _tol = max(_SIZE_EPSILON_ABS, db_size * _SIZE_EPSILON_REL)

        if ex_size is not None and abs(size_diff) <= _tol:
            # Sizes match within tolerance — reset miss counter and clear any divergence flag
            already_divergent = row.get("reconcile_divergent", False)
            if miss_count != 0 or already_divergent:
                async with pool.acquire() as conn:
                    await conn.execute(
                        """
                        UPDATE strategy_positions
                        SET reconcile_miss_count    = 0,
                            reconcile_divergent     = FALSE,
                            reconcile_exchange_size = NULL,
                            reconcile_divergence_at = NULL,
                            updated_at              = NOW()
                        WHERE id = $1
                        """,
                        pos_id,
                    )
                logger.debug(f"reconciler: position {pos_id} ({symbol} {side}) match reset (divergent={already_divergent})")
            continue

        if ex_size is not None and ex_size_dec > db_size + _tol:
            # Exchange size LARGER than DB — flag divergence; never grow from reconciliation.
            # Reset miss counter: the position IS confirmed present (positive evidence it is
            # not disappearing). Flag the size discrepancy so the dashboard can surface it.
            logger.warning(
                f"reconciler: position {pos_id} ({symbol} {side}) "
                f"exchange_size={ex_size_dec} > db_size={db_size} — flagging divergence"
            )
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE strategy_positions
                    SET reconcile_miss_count    = 0,
                        reconcile_divergent     = TRUE,
                        reconcile_exchange_size = $1,
                        reconcile_divergence_at = COALESCE(reconcile_divergence_at, NOW()),
                        updated_at              = NOW()
                    WHERE id = $2
                    """,
                    ex_size_dec,
                    pos_id,
                )
            logger.info(
                f"reconciler: position {pos_id} ({symbol} {side}) divergence flagged "
                f"(exchange={ex_size_dec} > db={db_size})"
            )
            continue

        # Discrepancy: absent or smaller on exchange → increment miss counter
        new_miss = miss_count + 1
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE strategy_positions SET reconcile_miss_count = $1,"
                " updated_at = NOW() WHERE id = $2 AND status = 'open'",
                new_miss,
                pos_id,
            )
        logger.info(
            f"reconciler: position {pos_id} ({symbol} {side}) miss {new_miss}/{RECONCILE_MISS_THRESHOLD}"
            f" db={db_size} exchange={ex_size_dec}"
        )

        if new_miss < RECONCILE_MISS_THRESHOLD:
            continue

        # Threshold reached — act
        strategy = {"id": row["strategy_id"], "account_id": acct_id}

        if ex_size is None or ex_size_dec <= _SIZE_EPSILON_ABS:
            # Full external close
            await _handle_full_external_close(
                pool, strategy, symbol, side, pos_id, opened_at,
                acct_id, get_position_history, db_size,
            )
        else:
            # Partial reduction
            reduce_by = size_diff  # db_size - ex_size_dec
            logger.info(
                f"reconciler: partial reduction position {pos_id} ({symbol} {side})"
                f" by {reduce_by} to match exchange {ex_size_dec}"
            )
            result = await close_strategy_position(
                pool, strategy,
                symbol=symbol,
                side=side,
                close_size=reduce_by,
                reason="Closed on exchange",
                skip_exchange=True,
            )
            if result.get("success"):
                async with pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE strategy_positions SET reconcile_miss_count = 0 WHERE id = $1",
                        pos_id,
                    )

    await sync_position_pnl(pool)
    await _recover_manual_close_pnl(pool)
    logger.debug("reconciler: pass complete")


# ── Excursion telemetry (migration 069) ──────────────────────────────────────────
# One mark-price read per open position per reconciler pass, folded into
# strategy_positions.mfe_price/mae_price. Pure telemetry: no branch anywhere in this
# service, order-executor or ai-signal-generator reads these columns, so nothing here
# can move a stop, size an order or gate a signal.
#
# RESOLUTION: sampling at RECONCILE_INTERVAL_SECONDS (default 60s) cannot see a wick
# between two reads. What lands in the DB is a LOWER BOUND on the true excursion, never
# the exact extreme — see migration 069's header and always read the columns alongside
# excursion_samples.

async def _sample_excursions(pool, rows: list) -> None:
    """Fold this pass's mark price into each open position's MFE/MAE.

    `rows` is the open-position set reconcile_once already loaded (it carries
    account_id, resolved via the strategies join — strategy_positions has no
    account_id column of its own).

    get_mark_price returns None on any failure and never raises. A None is skipped
    silently: excursion_samples is NOT incremented, so the sample count stays an
    honest record of how much of the position's life was actually observed.
    """
    from app.executor_client import get_mark_price

    targets = [r for r in rows if r["account_id"] and r["symbol"]]
    if not targets:
        return

    # Concurrent: one HTTP hop per position, and this homelab's cross-container calls
    # can take seconds under load. Serial reads would stretch a pass past its interval.
    marks = await asyncio.gather(
        *(get_mark_price(r["account_id"], r["symbol"]) for r in targets),
        return_exceptions=True,
    )

    sampled = 0
    skipped = 0
    for row, mark in zip(targets, marks):
        if isinstance(mark, BaseException):
            # get_mark_price documents that it never raises; treat a surprise as a miss.
            logger.warning(
                f"reconciler: excursion mark-price raised for position {row['id']} "
                f"({row['symbol']}): {mark!r} — skipping this sample"
            )
            skipped += 1
            continue
        if mark is None:
            skipped += 1
            continue
        try:
            mark_dec = Decimal(str(mark))
        except Exception:
            logger.warning(
                f"reconciler: excursion unparseable mark price {mark!r} for position "
                f"{row['id']} ({row['symbol']}) — skipping this sample"
            )
            skipped += 1
            continue
        if mark_dec <= 0:
            skipped += 1
            continue

        async with pool.acquire() as conn:
            updated = await conn.execute(_EXCURSION_UPDATE_SQL, row["id"], mark_dec)
        # "UPDATE 0" when the position closed between the load and now — expected, not an error.
        if updated.endswith(" 0"):
            skipped += 1
        else:
            sampled += 1

    if sampled or skipped:
        logger.info(
            f"reconciler: excursion sampled {sampled}/{len(targets)} open position(s)"
            + (f", {skipped} skipped (mark price unavailable or position closed)" if skipped else "")
        )


# Single statement so the extremes are read and written atomically — two reconciler
# passes can never interleave a read-modify-write and lose a sample.
#
# ref  : the R denominator, |entry - opening order sl_price|, with entry =
#        COALESCE(opening order actual_fill_price, entry_price). Same definition the
#        forensics report used, so old and new numbers stay comparable. NULLIF(...,0)
#        collapses "no stop", "stop == entry" and a missing opening order into a NULL
#        denominator, which leaves mfe_r/mae_r NULL rather than writing a garbage number.
# ext  : the new extremes, direction-aware. For a long, favourable is higher and adverse
#        is lower; for a short, the reverse. COALESCE seeds both from the first sample.
_EXCURSION_UPDATE_SQL = """
    WITH ref AS (
        SELECT sp.id,
               COALESCE(oo.actual_fill_price, sp.entry_price) AS entry,
               NULLIF(
                   ABS(COALESCE(oo.actual_fill_price, sp.entry_price) - oo.sl_price),
                   0
               ) AS risk_dist
        FROM strategy_positions sp
        LEFT JOIN orders oo ON oo.id = sp.opening_order_id
        WHERE sp.id = $1
    ),
    ext AS (
        SELECT sp.id,
               sp.side,
               CASE WHEN sp.side = 'long'
                    THEN GREATEST(COALESCE(sp.mfe_price, $2::numeric), $2::numeric)
                    ELSE LEAST   (COALESCE(sp.mfe_price, $2::numeric), $2::numeric)
               END AS new_mfe,
               CASE WHEN sp.side = 'long'
                    THEN LEAST   (COALESCE(sp.mae_price, $2::numeric), $2::numeric)
                    ELSE GREATEST(COALESCE(sp.mae_price, $2::numeric), $2::numeric)
               END AS new_mae
        FROM strategy_positions sp
        WHERE sp.id = $1
    )
    UPDATE strategy_positions sp
    SET mfe_price = ext.new_mfe,
        mae_price = ext.new_mae,
        mfe_r = CASE
                    WHEN ref.risk_dist IS NULL OR ref.entry IS NULL THEN NULL
                    WHEN ext.side = 'long' THEN (ext.new_mfe - ref.entry) / ref.risk_dist
                    ELSE                        (ref.entry - ext.new_mfe) / ref.risk_dist
                END,
        mae_r = CASE
                    WHEN ref.risk_dist IS NULL OR ref.entry IS NULL THEN NULL
                    WHEN ext.side = 'long' THEN (ext.new_mae - ref.entry) / ref.risk_dist
                    ELSE                        (ref.entry - ext.new_mae) / ref.risk_dist
                END,
        excursion_samples  = sp.excursion_samples + 1,
        excursion_first_at = COALESCE(sp.excursion_first_at, NOW()),
        excursion_last_at  = NOW(),
        updated_at         = NOW()
    FROM ref, ext
    WHERE sp.id = ref.id
      AND sp.id = ext.id
      AND sp.status = 'open'
"""


async def _guard_liquidation_safety(
    pool, acct_id: str, db_rows: list, raw_by_key: dict,
) -> None:
    """
    After-fill belt-and-suspenders (Phase 3 of docs/process/reports/
    safety-sl-fix-report.md): cross-check each open position's CURRENTLY-active SL
    against the exchange's own reported liquidation_price. The Phase 1/2 open-time
    formula estimates a safe SL before the position exists (from a derived/fallback
    MMR plus a conservatism buffer); this guard checks the real thing once it does.

    Authoritative "current SL" source: the exchange's own resting SL trigger order
    (get_trigger_orders), NOT any DB column. strategy_positions has no sl_price column,
    and the /strategies/{id}/adjust-stops management route can change a position's live
    stop without writing anything back to the DB — so orders.sl_price (the value at the
    ORIGINAL fill) can silently go stale. If no resting SL trigger is found this pass,
    no comparison is made — this guard only ever tightens an EXISTING stop, never
    invents one.

    db_rows: this account's open strategy_positions rows (from the caller's already-
    fetched query). raw_by_key: (symbol, side) -> live position dict for this account
    (from the caller's already-fetched get_account_positions() call — no extra read).
    """
    import json
    from datetime import datetime, timezone
    from app.executor_client import get_trigger_orders, call_executor_modify_stops
    from app.webhook_handler import _infer_price_decimals

    async def _is_guard_managed(opening_order_id) -> bool:
        """True if this position's missing SL is OUR gap to close, not an intentional
        no-SL choice to respect — either because a prior pass of THIS guard
        successfully placed the resting SL that's since vanished, or because a caller
        (currently: the post-fill path in _reconcile_pending_orders) explicitly
        flagged the SL as unconfirmed after modify-stops failed to land it."""
        if opening_order_id is None:
            return False
        async with pool.acquire() as conn:
            meta_row = await conn.fetchrow(
                """
                SELECT signal_metadata->>'liq_safety_tightened' AS guard_flag,
                       signal_metadata->>'sl_placement_unconfirmed' AS unconfirmed_flag
                FROM orders WHERE id = $1
                """,
                opening_order_id,
            )
        return bool(meta_row and (
            meta_row["guard_flag"] == "true" or meta_row["unconfirmed_flag"] == "true"
        ))

    async def _place_and_verify(symbol, side, new_sl, current_tp) -> Optional[Decimal]:
        """
        Call modify-stops for the (already safety-margined) new_sl and trust its own
        honest, centrally-verified contract — order-executor's modify-stops route now
        does its own read-back+retry (3 attempts / 1.5s) and only reports sl_ok=True
        once a resting SL is CONFIRMED at the requested price (see
        docs/process/reports/modify-stops-contract-fix-report.md). This used to run
        its own duplicate verify+retry loop here because the route's top-level
        'success' used to lie (Hyperliquid could return success=True with a per-leg
        'error' inside `placed`); now that the route is honest, re-verifying here
        would just double the retries for no benefit. Kept as a named wrapper (not
        inlined at the call site) because it still owns the one thing modify-stops
        can't know: new_sl was computed with a liquidation-safety margin by the
        caller, so a confirmed landing at that price is safe by construction — no
        second read-back needed to prove it. Returns the landed SL price (Decimal) on
        confirmed success, else None.
        """
        result = await call_executor_modify_stops(
            account_id=acct_id, symbol=symbol, side=side,
            tp_price=current_tp, sl_price=new_sl,
        )
        if result.get("sl_ok") is True:
            return Decimal(str(new_sl))
        logger.warning(
            f"reconciler: liquidation-safety modify-stops for {acct_id}/{symbol} did not "
            f"land a confirmed safe SL — {result.get('error_msg')} (will retry next pass)"
        )
        return None

    for row in db_rows:
        symbol = row["symbol"]
        side   = row["side"]
        pos    = raw_by_key.get((symbol, side))
        if not pos:
            continue  # not live on exchange this pass — size-reconciliation path handles it

        liq_raw = pos.get("liquidation_price")
        if liq_raw is None:
            continue  # exchange didn't report one (e.g. some cross-margin states) — can't guard
        try:
            liq_price = Decimal(str(liq_raw))
        except Exception:
            continue
        if liq_price <= 0:
            continue

        # Backfill strategy_positions.liquidation_price — was always NULL before this guard.
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE strategy_positions
                SET liquidation_price = $1, updated_at = NOW()
                WHERE id = $2 AND status = 'open'
                  AND (liquidation_price IS NULL OR liquidation_price != $1)
                """,
                liq_price, row["id"],
            )

        trigger_orders = await get_trigger_orders(acct_id, symbol, side=side)
        if trigger_orders is None:
            logger.warning(
                f"reconciler: trigger-orders UNKNOWN for {acct_id}/{symbol} "
                f"(executor/exchange unreachable) — skipping liquidation-safety check this pass"
            )
            continue

        sl_triggers = [
            t for t in trigger_orders
            if t.get("tpsl") == "sl" and t.get("triggerPx") is not None
        ]
        tp_triggers = [
            t for t in trigger_orders
            if t.get("tpsl") == "tp" and t.get("triggerPx") is not None
        ]
        current_tp = None
        if tp_triggers:
            try:
                current_tp = float(Decimal(str(tp_triggers[0]["triggerPx"])))
            except Exception:
                current_tp = None

        opening_order_id = row["opening_order_id"]

        if not sl_triggers:
            # Never invent a stop for a position we never touched — but if a PRIOR
            # pass of this guard placed one and it's since vanished (e.g. the
            # modify-stops leg-rejection race above), that's our gap to close, not an
            # intentional no-SL choice to respect.
            if not await _is_guard_managed(opening_order_id):
                continue
            logger.error(
                f"reconciler: position {row['id']} ({symbol} {side}) is guard-managed "
                f"but has NO resting SL trigger — exchange-side stop is MISSING, "
                f"re-establishing protection"
            )
            active_sl_for_log = None
        else:
            try:
                active_sl = Decimal(str(sl_triggers[0]["triggerPx"]))
            except Exception:
                continue
            is_unsafe = (
                (side == "short" and active_sl >= liq_price) or
                (side == "long"  and active_sl <= liq_price)
            )
            if not is_unsafe:
                continue
            logger.warning(
                f"reconciler: UNSAFE SL detected for position {row['id']} ({symbol} {side}) "
                f"active_sl={active_sl} liquidation_price={liq_price} — "
                f"SL is on the wrong side of live liquidation"
            )
            active_sl_for_log = active_sl

        entry_raw = pos.get("entry_price")
        try:
            entry_price = Decimal(str(entry_raw)) if entry_raw is not None else None
        except Exception:
            entry_price = None
        if not entry_price or entry_price <= 0:
            logger.error(
                f"reconciler: cannot tighten SL for {row['id']} ({symbol} {side}) — "
                f"no usable entry_price from exchange this pass"
            )
            continue

        distance = abs(liq_price - entry_price)
        if distance <= 0:
            logger.error(
                f"reconciler: cannot tighten SL for {row['id']} ({symbol} {side}) — "
                f"liquidation_price == entry_price ({liq_price}), degenerate distance"
            )
            continue

        margin = max(distance * _TIGHTEN_MARGIN_FRAC, entry_price * _TIGHTEN_MIN_MARGIN_FRAC)
        margin = min(margin, distance * _TIGHTEN_MAX_MARGIN_FRAC)
        new_sl = (liq_price - margin) if side == "short" else (liq_price + margin)
        new_sl = round(float(new_sl), _infer_price_decimals(float(entry_price)))

        landed_sl = await _place_and_verify(symbol, side, new_sl, current_tp)
        if landed_sl is None:
            logger.error(
                f"reconciler: liquidation-safety tighten FAILED (unverified) for {row['id']} "
                f"({symbol} {side}) — position may be UNPROTECTED; will retry next pass"
            )
            continue

        logger.warning(
            f"reconciler: liquidation-safety TIGHTENED SL for {row['id']} ({symbol} {side}): "
            f"{active_sl_for_log} -> {landed_sl} (liq={liq_price}, margin={margin}, "
            f"tp_preserved={current_tp})"
        )

        if opening_order_id is None:
            logger.warning(
                f"reconciler: position {row['id']} has no opening_order_id — "
                f"tighten applied but not recorded in signal_metadata"
            )
            continue

        audit_patch = {
            "liq_safety_tightened":         True,
            "liq_safety_tightened_at":      datetime.now(timezone.utc).isoformat(),
            "liq_safety_prior_sl":          float(active_sl_for_log) if active_sl_for_log is not None else None,
            "liq_safety_new_sl":            float(landed_sl),
            "liq_safety_liquidation_price": float(liq_price),
            # Resolved (if it was set): this pass just confirmed a landed, safe SL.
            "sl_placement_unconfirmed":     False,
        }
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE orders
                SET signal_metadata = COALESCE(signal_metadata, '{}'::jsonb) || $1::jsonb,
                    updated_at = NOW()
                WHERE id = $2
                """,
                json.dumps(audit_patch), opening_order_id,
            )


async def _reconcile_pending_orders(pool) -> None:
    """
    Detect fills and cancels for resting limit orders (orders.status='pending', placed via
    the webhook path and left resting on the exchange by order-executor since Part 1).

    Fill vs cancel disambiguation: a pending order that has fallen off the executor's
    open-orders list has either filled or been cancelled/expired externally. We distinguish
    by comparing the account's live exchange position for (symbol, side) against what the
    DB already has tracked for that strategy: any exchange size beyond what's already
    tracked is attributed to the oldest not-yet-reconciled pending order for that key
    (orders are processed received_at-ascending, and the DB position is re-read fresh for
    each order, so a second pending order on the same key sees the first order's
    just-applied top-up and can't double-claim the same fill). If nothing beyond what's
    already tracked shows up, the order is marked cancelled and no position is touched.

    Partial fills: if the exchange shows less size attributable than the order's own size
    but more than the reconciler's tolerance, the order is still marked 'filled' with the
    exchange-confirmed (smaller) fill_size — this mirrors how a market order's fill_size can
    already differ from the requested size elsewhere in this codebase (e.g. Blofin lot
    rounding) and is still recorded as 'filled' rather than a separate partial status.

    TP/SL: live investigation (see Part 2 report) found both adapters attach tp/sl at
    order-placement time already — Blofin inline on the order body (but its trigger only
    activates once that specific order fills, sized to that order's own size), Hyperliquid
    via linked 'waitingForFill' child orders in the normalTpsl grouping (pre-sized to the
    ORIGINAL requested size, not any eventual partial-fill size). Neither is guaranteed to
    match the final confirmed position size, so once a fill is materialized here we
    unconditionally (re)apply modify-stops using the order's own tp_price/sl_price — cheap,
    idempotent, and guarantees the trigger size matches the real fill size even under a
    partial fill or Blofin's per-order (non-position-aware) trigger stacking.

    UNKNOWN safety: if the executor is unreachable for an account's open-orders or positions
    fetch, that account's pending orders are left untouched this pass (mirrors the open-
    position UNKNOWN handling in reconcile_once).
    """
    import json
    from datetime import datetime, timezone
    from app.executor_client import (
        get_account_positions, get_account_open_orders, call_executor_modify_stops,
        get_order_fill_fee,
    )
    from app.webhook_handler import _apply_position_fill, _update_order_status, _get_account_label
    from app.models import WebhookPayload, OrderResult

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT o.id, o.strategy_id, o.symbol, o.side, o.size, o.price,
                   o.tp_price, o.sl_price, o.exchange_order_id, o.leverage,
                   o.margin_mode, o.signal,
                   s.account_id
            FROM orders o
            JOIN strategies s ON o.strategy_id = s.id
            WHERE o.status = 'pending'
              AND COALESCE(s.is_deleted, false) = false
            ORDER BY o.received_at ASC
            """
        )
    if not rows:
        return

    by_account: dict[str, list] = {}
    for row in rows:
        by_account.setdefault(row["account_id"], []).append(row)

    for acct_id, order_rows in by_account.items():
        open_orders = await get_account_open_orders(acct_id)
        if open_orders is None:
            logger.warning(
                f"reconciler: open-orders UNKNOWN for account {acct_id} — leaving "
                f"{len(order_rows)} pending order(s) untouched this pass"
            )
            continue
        positions = await get_account_positions(acct_id)
        if positions is None:
            logger.warning(
                f"reconciler: positions UNKNOWN for account {acct_id} — leaving "
                f"{len(order_rows)} pending order(s) untouched this pass"
            )
            continue

        resting_ids = {str(o.get("order_id")) for o in open_orders}
        pos_by_key: dict[tuple, dict] = {}
        for p in positions:
            sym  = p.get("symbol") or ""
            side = (p.get("side") or "").lower()
            if sym and side:
                pos_by_key[(sym, side)] = p

        account_label = await _get_account_label(pool, acct_id)

        for row in order_rows:
            exch_oid = row["exchange_order_id"]
            if not exch_oid:
                continue  # never got an exchange id at placement — nothing to check against
            if str(exch_oid) in resting_ids:
                continue  # still resting — nothing to do this pass

            symbol     = row["symbol"]
            pos_side   = "long" if row["side"] == "buy" else "short"
            order_size = Decimal(str(row["size"]))
            tol        = max(_SIZE_EPSILON_ABS, order_size * _SIZE_EPSILON_REL)

            async with pool.acquire() as conn:
                existing = await conn.fetchrow(
                    """SELECT id, size, entry_price FROM strategy_positions
                       WHERE strategy_id = $1 AND symbol = $2 AND side = $3 AND status = 'open'""",
                    row["strategy_id"], symbol, pos_side,
                )
            old_size  = Decimal(str(existing["size"]))        if existing else Decimal("0")
            old_entry = Decimal(str(existing["entry_price"])) if existing else Decimal("0")

            live       = pos_by_key.get((symbol, pos_side))
            exch_size  = Decimal(str(live.get("size")))        if live else Decimal("0")
            exch_entry = Decimal(str(live.get("entry_price"))) if live else Decimal("0")

            available = exch_size - old_size

            base_asset, quote_asset = symbol.split("-", 1)
            synthetic_payload = WebhookPayload(
                base_asset=base_asset, quote_asset=quote_asset,
                side=row["side"], order_type="limit",
                size=order_size, price=row["price"],
                leverage=row["leverage"], margin_mode=row["margin_mode"],
                signal=row["signal"], timestamp=datetime.now(timezone.utc),
                token="reconciler", signal_source="reconciler",
            )
            strategy_stub = {"id": row["strategy_id"]}

            if available > tol:
                fill_size = min(order_size, available)
                # Back-solve the marginal price of just this fill from the exchange's
                # blended aggregate entry, so _apply_position_fill's top-up blend
                # reproduces the exchange-confirmed entry_price exactly (reduces to
                # exch_entry itself when there's no pre-existing DB leg, i.e. old_size=0).
                marginal_price = (
                    (exch_entry * exch_size - old_entry * old_size) / fill_size
                    if fill_size > 0 else exch_entry
                )
                # Placement-time fills get their fee synchronously inside submit_order;
                # a fill detected here (order rested, then filled between polls) never
                # went through that path, so it must be looked up explicitly — otherwise
                # exchange_fee stays NULL on every order that doesn't fill immediately.
                fill_fee = await get_order_fill_fee(acct_id, symbol, str(exch_oid))

                result = OrderResult(
                    success=True, status="filled",
                    exchange_order_id=str(exch_oid),
                    actual_fill_price=Decimal(str(marginal_price)),
                    actual_fill_size=fill_size,
                    fee=fill_fee,
                )
                await _apply_position_fill(
                    pool, strategy_stub, synthetic_payload, symbol, row["id"], result,
                    effective_leverage=int(row["leverage"] or 1),
                    effective_margin_mode=row["margin_mode"] or "isolated",
                )
                await _update_order_status(
                    pool, row["id"], "filled", synthetic_payload, result,
                    acct_id, account_label, row["strategy_id"],
                )
                logger.info(
                    f"reconciler: pending order {row['id']} ({symbol} {pos_side}) FILLED "
                    f"fill_size={fill_size} fill_price={marginal_price}"
                )

                if row["tp_price"] is not None or row["sl_price"] is not None:
                    # A limit can fill away from its requested price (price
                    # improvement) — stops computed from the request price can
                    # end up degenerate or on the wrong side of the actual fill
                    # (seen live: SL $0.09 from fill; fill below its own SL).
                    from app.stop_revalidation import revalidate_stops_for_fill
                    _sl_final, _tp_final, _stop_changes = revalidate_stops_for_fill(
                        pos_side, row["price"], marginal_price,
                        sl_price=row["sl_price"], tp_price=row["tp_price"],
                    )
                    if _stop_changes:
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
                                    row["id"], _sl_final, _tp_final,
                                    json.dumps({"stops_reanchored_to_fill": _stop_changes,
                                                "fill_price_at_reanchor": str(marginal_price)}),
                                )
                        except Exception as _exc:
                            logger.error(
                                f"reconciler: failed to persist re-anchored stops for order "
                                f"{row['id']}: {_exc}"
                            )
                    stop_result = await call_executor_modify_stops(
                        account_id=acct_id, symbol=symbol, side=pos_side,
                        tp_price=_tp_final, sl_price=_sl_final,
                    )
                    sl_requested = row["sl_price"] is not None
                    sl_ok = stop_result.get("sl_ok")
                    if sl_requested and sl_ok is not True:
                        # modify-stops cancels-then-places: a rejected SL leg here
                        # leaves a position that JUST filled with NO stop at all.
                        # Fire-and-forget logging isn't enough — flag it so the
                        # liquidation-safety guard's self-heal path (see
                        # _is_guard_managed) re-establishes protection on its next
                        # pass instead of this gap silently persisting.
                        logger.error(
                            f"reconciler: post-fill modify-stops FAILED to confirm SL for "
                            f"order {row['id']} ({symbol} {pos_side}) — position may be "
                            f"UNPROTECTED after fill: {stop_result.get('error_msg')}"
                        )
                        async with pool.acquire() as conn:
                            pos_row = await conn.fetchrow(
                                """
                                SELECT opening_order_id FROM strategy_positions
                                WHERE strategy_id = $1 AND symbol = $2 AND side = $3
                                  AND status = 'open'
                                """,
                                row["strategy_id"], symbol, pos_side,
                            )
                        if pos_row and pos_row["opening_order_id"] is not None:
                            async with pool.acquire() as conn:
                                await conn.execute(
                                    """
                                    UPDATE orders
                                    SET signal_metadata = COALESCE(signal_metadata, '{}'::jsonb) || $1::jsonb,
                                        updated_at = NOW()
                                    WHERE id = $2
                                    """,
                                    json.dumps({
                                        "sl_placement_unconfirmed":      True,
                                        "sl_placement_unconfirmed_at":   datetime.now(timezone.utc).isoformat(),
                                        "sl_placement_unconfirmed_detail": stop_result.get("error_msg"),
                                    }),
                                    pos_row["opening_order_id"],
                                )
                            logger.error(
                                f"reconciler: flagged opening_order={pos_row['opening_order_id']} "
                                f"for liquidation-safety guard self-heal next pass"
                            )
                        else:
                            logger.error(
                                f"reconciler: could not flag position for self-heal — no open "
                                f"strategy_position/opening_order_id found for order {row['id']} "
                                f"({symbol} {pos_side}) immediately after fill"
                            )
                    else:
                        logger.info(
                            f"reconciler: post-fill modify-stops for order {row['id']} "
                            f"({symbol} {pos_side}): success={stop_result.get('success')}"
                        )
            else:
                result = OrderResult(success=False, status="cancelled", exchange_order_id=str(exch_oid))
                await _update_order_status(
                    pool, row["id"], "cancelled", synthetic_payload, result,
                    acct_id, account_label, row["strategy_id"],
                )
                logger.info(
                    f"reconciler: pending order {row['id']} ({symbol} {pos_side}) CANCELLED "
                    f"(no matching fill found on exchange)"
                )


def classify_external_close(fill_price, sl_price, tp_price) -> Optional[str]:
    """
    Name an externally-detected close after the trigger it landed on, or None to
    keep the generic label.

    Returns "Stop-loss hit" / "Take-profit hit" when the fill is within
    _TRIGGER_MATCH_TOL_PCT of that resting level, choosing the NEARER level when
    both somehow qualify. None whenever the answer is not clear-cut — an
    unnamed exit is merely uninformative, a wrongly-named one is a lie in the
    trade record.

    Accepts Decimal/str/float for every argument (DB numerics arrive as Decimal).
    """
    try:
        fill = float(fill_price)
    except (TypeError, ValueError):
        return None
    if fill <= 0:
        return None

    tol   = fill * _TRIGGER_MATCH_TOL_PCT / 100.0
    cands = []
    for level, label in ((sl_price, "Stop-loss hit"), (tp_price, "Take-profit hit")):
        if level is None:
            continue
        try:
            dist = abs(fill - float(level))
        except (TypeError, ValueError):
            continue
        if dist <= tol:
            cands.append((dist, label))
    if not cands:
        return None
    return min(cands)[1]


async def _handle_full_external_close(
    pool,
    strategy: dict,
    symbol: str,
    side: str,
    pos_id: uuid.UUID,
    opened_at,
    acct_id: str,
    get_position_history,
    db_size: Decimal,
) -> None:
    from app.webhook_handler import close_strategy_position

    history = await get_position_history(acct_id, symbol, opened_at, side=side)

    close_reason   = history.get("close_reason") or "Closed on exchange"
    closing_price  = history.get("closing_price")
    pnl_realized   = history.get("pnl_realized")
    closed_at      = history.get("closed_at")
    pnl_unconfirmed = False

    # Stale-history guard: reject if history is from before this position opened
    if closed_at and opened_at:
        from datetime import datetime, timezone
        try:
            closed_dt = (
                closed_at if hasattr(closed_at, 'tzinfo')
                else datetime.fromisoformat(str(closed_at).replace("Z", "+00:00"))
            )
            if closed_dt.tzinfo is None:
                closed_dt = closed_dt.replace(tzinfo=timezone.utc)
            opened_dt = opened_at
            if opened_dt.tzinfo is None:
                opened_dt = opened_dt.replace(tzinfo=timezone.utc)
            if closed_dt <= opened_dt:
                logger.warning(
                    f"reconciler: stale history for {pos_id} ({symbol})"
                    f" closed_at={closed_dt} <= opened_at={opened_dt} — using defaults"
                )
                close_reason  = "Closed on exchange"
                closing_price = None
                pnl_realized  = None
                pnl_unconfirmed = True
        except Exception as e:
            logger.warning(f"reconciler: closed_at parse error for {pos_id}: {e}")
            pnl_unconfirmed = True

    if pnl_realized is None and not pnl_unconfirmed:
        pnl_unconfirmed = True

    if pnl_unconfirmed:
        logger.warning(
            f"reconciler: pnl_unconfirmed for position {pos_id} ({symbol} {side})"
            f" close_reason={close_reason}"
        )

    # ── Name the exit when the fill lands on a known trigger ─────────────
    # "Closed on exchange" is accurate but says nothing, and it is what a
    # stop-out looks like from here: the exchange fires its own trigger, no
    # order of ours is involved, and the position is simply gone by the next
    # poll. sol-ai-6486 position c2a2a927 (2026-07-30) filled at 73.87756
    # against a stop resting at 73.88 and was still labelled "Closed on
    # exchange", which is why the loss read as unexplained.
    #
    # Only ever REFINES the generic label — an exchange-supplied reason
    # (notably "Liquidated", which the synthetic order keys off below) wins.
    # Reads the opening order's stops, which the adjust-stops route now keeps
    # current; before that fix these columns held the entry-time values and
    # this comparison would have been meaningless.
    if close_reason == "Closed on exchange" and closing_price:
        try:
            async with pool.acquire() as conn:
                lvl = await conn.fetchrow(
                    """
                    SELECT oo.sl_price, oo.tp_price
                    FROM strategy_positions sp
                    JOIN orders oo ON oo.id = sp.opening_order_id
                    WHERE sp.id = $1
                    """,
                    pos_id,
                )
            if lvl is not None:
                label = classify_external_close(
                    closing_price, lvl["sl_price"], lvl["tp_price"]
                )
                if label:
                    close_reason = label
                    logger.info(
                        f"reconciler: position {pos_id} ({symbol} {side}) fill "
                        f"{float(closing_price)} matches its resting "
                        f"{label.split()[0].lower()} level — labelling '{label}'"
                    )
        except Exception as exc:
            # Naming is cosmetic; never let it block booking the close.
            logger.warning(
                f"reconciler: could not classify close for {pos_id}: {exc}"
            )

    # Create a synthetic closing order carrying the real closed size.
    # Always created — even when pnl is unconfirmed — so the timeline has a close row.
    # pnl is left NULL when unconfirmed; sync_position_pnl / _recover_manual_close_pnl
    # will fill it in once exchange history confirms it.
    synthetic_order_id: Optional[uuid.UUID] = None
    close_side = "sell" if side == "long" else "buy"

    # Reduce the exchange's position-level figures to THIS close's own leg.
    # history["pnl_realized"] is gross for the whole position and history["fee"] covers the
    # legs named by fee_scope. The opening fill's fee is already booked on the opening order
    # and sync_position_pnl subtracts it separately, so a 'round_trip' total must have it
    # removed here or it is counted twice. Earlier partial closes likewise carry their own
    # pnl/fee, so this synthetic order takes only the remainder.
    async with pool.acquire() as conn:
        prior = await conn.fetchrow(
            """
            SELECT COALESCE(oo.exchange_fee, 0)      AS open_fee,
                   COALESCE(SUM(c.exchange_fee), 0)  AS prior_close_fee,
                   COALESCE(SUM(c.pnl), 0)           AS prior_close_pnl
            FROM strategy_positions sp
            LEFT JOIN orders oo ON oo.id = sp.opening_order_id
            LEFT JOIN orders c  ON c.closes_position_id = sp.id AND c.pnl IS NOT NULL
            WHERE sp.id = $1
            GROUP BY oo.exchange_fee
            """,
            pos_id,
        )
    open_fee_f        = float(prior["open_fee"])        if prior else 0.0
    prior_close_fee_f = float(prior["prior_close_fee"]) if prior else 0.0
    prior_close_pnl_f = float(prior["prior_close_pnl"]) if prior else 0.0

    pnl_float = (
        float(pnl_realized) - prior_close_pnl_f
        if pnl_realized is not None and not pnl_unconfirmed else None
    )

    if history.get("fee") is None:
        fee_float = None
    else:
        fee_total  = abs(float(history["fee"]))
        close_legs = (
            fee_total - open_fee_f
            if (history.get("fee_scope") or "close_only") == "round_trip"
            else fee_total
        )
        fee_float = max(close_legs - prior_close_fee_f, 0.0)
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO orders
                  (symbol, side, signal, order_type, size, platform,
                   strategy_id, account_id, status, actual_fill_price,
                   pnl, raw_webhook, signal_source, exchange_fee)
                VALUES
                  ($1, $2, $3, 'market', $4, 'exchange',
                   $5, $6, 'filled', $7,
                   $8, '{}'::jsonb, 'reconciler', $9)
                RETURNING id
                """,
                symbol, close_side,
                "liquidation" if close_reason == "Liquidated" else "exchange_close",
                float(db_size),
                strategy["id"], acct_id,
                float(closing_price) if closing_price else None,
                pnl_float,
                fee_float,
            )
        synthetic_order_id = row["id"]
    except Exception as e:
        logger.error(f"reconciler: failed to create synthetic order for {pos_id}: {e}")

    result = await close_strategy_position(
        pool, strategy,
        symbol=symbol,
        side=side,
        close_size=None,
        closing_order_id=synthetic_order_id,
        reason=close_reason,
        skip_exchange=True,
        fill_price=closing_price,
        realized_pnl=pnl_float if not pnl_unconfirmed else None,
        close_fee=fee_float if not pnl_unconfirmed else None,
    )

    if result.get("success"):
        logger.info(
            f"reconciler: closed position {pos_id} ({symbol} {side})"
            f" reason={close_reason} pnl={pnl_realized}"
            + (" [pnl_unconfirmed]" if pnl_unconfirmed else "")
        )
    else:
        logger.error(
            f"reconciler: failed to close position {pos_id} ({symbol} {side}): {result}"
        )


async def _recover_manual_close_pnl(pool) -> None:
    """
    Fallback PnL recovery for closed positions with pnl_realized=NULL (not yet booked)
    and no attributable close orders (manual UI closes, native-SL, liquidation, etc.).
    Calls /positions/history and applies the stale-history guard. Books via
    _book_realized_pnl on the NULL→value transition (idempotent).
    """
    from app.executor_client import get_position_history
    from datetime import datetime, timezone

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT sp.id, sp.strategy_id, sp.symbol, sp.side, sp.opened_at,
                   sp.size, sp.closing_price, s.account_id,
                   oo.exchange_fee AS open_fee
            FROM strategy_positions sp
            JOIN strategies s ON sp.strategy_id = s.id
            LEFT JOIN orders oo ON oo.id = sp.opening_order_id
            WHERE sp.status = 'closed'
              AND sp.pnl_realized IS NULL
              AND sp.closed_at >= NOW() - INTERVAL '7 days'
              AND COALESCE(s.is_deleted, false) = false
              AND NOT EXISTS (
                SELECT 1 FROM orders o
                WHERE o.closes_position_id = sp.id AND o.pnl IS NOT NULL
              )
            ORDER BY sp.closed_at DESC
            """
        )

    if not rows:
        return

    logger.debug(f"reconciler: {len(rows)} closed positions need PnL history fallback")

    for row in rows:
        pos_id           = row["id"]
        symbol           = row["symbol"]
        side             = row["side"]
        acct_id          = row["account_id"]
        opened_at        = row["opened_at"]
        pos_size         = row["size"]
        pos_closing_price = row["closing_price"]
        open_fee         = float(row["open_fee"]) if row["open_fee"] is not None else 0.0

        try:
            history = await get_position_history(acct_id, symbol, opened_at, side=side)
        except Exception as e:
            logger.warning(f"reconciler: history fetch failed for {pos_id} ({symbol}): {e}")
            continue

        if not history or history.get("pnl_realized") is None:
            logger.debug(
                f"reconciler: pnl_unconfirmed for {pos_id} ({symbol} {side}) — no history PnL"
            )
            continue

        pnl_realized   = history.get("pnl_realized")
        hist_closed_at = history.get("closed_at")

        # Stale-history guard: reject history predating this position's open
        if hist_closed_at and opened_at:
            try:
                closed_dt = (
                    hist_closed_at if hasattr(hist_closed_at, "tzinfo")
                    else datetime.fromisoformat(str(hist_closed_at).replace("Z", "+00:00"))
                )
                if closed_dt.tzinfo is None:
                    closed_dt = closed_dt.replace(tzinfo=timezone.utc)
                opened_dt = opened_at
                if opened_dt.tzinfo is None:
                    opened_dt = opened_dt.replace(tzinfo=timezone.utc)
                if closed_dt <= opened_dt:
                    logger.warning(
                        f"reconciler: stale history for {pos_id} ({symbol})"
                        f" hist_closed_at={closed_dt} <= opened_at={opened_dt} — skipping"
                    )
                    continue
            except Exception as e:
                logger.warning(f"reconciler: stale guard parse error for {pos_id}: {e}")
                continue

        try:
            pnl_float = float(pnl_realized)
            fee_float = abs(float(history["fee"])) if history.get("fee") is not None else None
            # strategy_positions.pnl_realized (and the strategy booking it feeds) is NET
            # of both legs' fees; the synthetic close order's own pnl column below stays
            # the raw, gross figure (matches exchange-reported closedPnl semantics).
            # A 'round_trip' fee already includes the opening fill, so open_fee must not be
            # subtracted a second time — see get_closed_position_details' contract.
            if (history.get("fee_scope") or "close_only") == "round_trip":
                net_pnl_float = pnl_float - (fee_float or 0.0)
            else:
                net_pnl_float = pnl_float - (fee_float or 0.0) - open_fee
            async with pool.acquire() as conn:
                updated_row = await conn.fetchrow(
                    """
                    UPDATE strategy_positions
                    SET pnl_realized = $1, updated_at = NOW()
                    WHERE id = $2 AND status = 'closed'
                      AND pnl_realized IS NULL
                    RETURNING id, strategy_id, pnl_realized
                    """,
                    net_pnl_float,
                    pos_id,
                )
            if updated_row:
                logger.info(
                    f"reconciler: history fallback set pnl_realized={net_pnl_float}"
                    f" (gross={pnl_float}, close_fee={fee_float}, open_fee={open_fee})"
                    f" for {pos_id} ({symbol} {side})"
                )
                from app.webhook_handler import _book_realized_pnl
                await _book_realized_pnl(
                    pool, str(updated_row['strategy_id']), updated_row['pnl_realized']
                )
                # Create a linked synthetic close order if none exists
                close_side = "sell" if side == "long" else "buy"
                try:
                    async with pool.acquire() as conn:
                        await conn.execute(
                            """
                            INSERT INTO orders
                              (symbol, side, signal, order_type, size, platform,
                               strategy_id, account_id, status, actual_fill_price,
                               pnl, raw_webhook, signal_source, closes_position_id, exchange_fee)
                            SELECT $1, $2, 'exchange_close', 'market', $3, 'exchange',
                                   $4, $5, 'filled', $6,
                                   $7, '{}'::jsonb, 'reconciler', $8, $9
                            WHERE NOT EXISTS (
                                SELECT 1 FROM orders o WHERE o.closes_position_id = $8
                            )
                            """,
                            symbol, close_side,
                            float(pos_size),
                            str(updated_row['strategy_id']), acct_id,
                            float(pos_closing_price) if pos_closing_price else None,
                            pnl_float,
                            pos_id,
                            fee_float,
                        )
                except Exception as e:
                    logger.error(f"reconciler: failed to create close order for {pos_id}: {e}")
        except Exception as e:
            logger.error(f"reconciler: pnl recovery update failed for {pos_id}: {e}")
