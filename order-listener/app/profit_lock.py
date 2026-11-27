"""Profit lock: close part of a winning position at a fixed R multiple (migration 076).

Why it exists: the 2026-11-27 audit replayed sol-ai-6486's 131 closed trades on 5m
candles. Keeping every real entry and exit and only adding "close half at +1.5R"
raised the result from +56.97 to +91.03 (PF 1.42 -> 1.70) with the same drawdown.
Moving the stop to break-even on its own made it WORSE at every trigger tried, so the
stop move here only ever follows the partial, never replaces it.

R is the ORIGINAL stop distance of the opening order. orders.sl_price cannot be used
blindly: adjust-stops rewrites it (by design, since 2026-07-30), and a stop already
moved toward entry would shrink R and fire the lock far too early. Sources, in order:
  1. opening order signal_metadata.sl_distance_pct (written at entry, never changed)
  2. |entry - orders.sl_price| ONLY when order_price_history has no rows for the
     order, i.e. the stop has never been moved
otherwise the position is skipped and the reason is noted on it.

Exactly-once: strategy_positions.profit_lock_at is claimed with a conditional UPDATE
BEFORE the exchange call. A failure after the claim misses the lock for that
position instead of repeating it; refusing to repeat a reduce is the safe direction.

Runs inside the reconciler pass (RECONCILE_INTERVAL_SECONDS, default 60s), so the
trigger is seen at minute resolution and fills at market, not as a resting order.
"""
from __future__ import annotations

import json
import logging
from decimal import Decimal
from typing import Optional

logger = logging.getLogger(__name__)


def initial_risk_distance(entry: float, sl_distance_pct, sl_price, stop_ever_moved: bool) -> Optional[float]:
    """Price distance of the original stop, or None if it cannot be known."""
    try:
        if sl_distance_pct is not None and float(sl_distance_pct) > 0:
            return entry * float(sl_distance_pct) / 100.0
    except (TypeError, ValueError):
        pass
    if sl_price is not None and not stop_ever_moved:
        dist = abs(entry - float(sl_price))
        return dist if dist > 0 else None
    return None


def lock_trigger_price(side: str, entry: float, risk_dist: float, r_mult: float) -> float:
    return entry + risk_dist * r_mult if side == "long" else entry - risk_dist * r_mult


def is_triggered(side: str, mark: float, trigger: float) -> bool:
    return mark >= trigger if side == "long" else mark <= trigger


def stop_to_entry_allowed(side: str, entry: float, current_sl, mark: float) -> bool:
    """Tighten-only: entry must be better than the current stop, and the market must
    still be on the profit side of entry (or the new stop would fire immediately)."""
    if side == "long":
        if mark <= entry:
            return False
        return current_sl is None or entry > float(current_sl)
    if mark >= entry:
        return False
    return current_sl is None or entry < float(current_sl)


_CANDIDATES_SQL = """
    SELECT sp.id, sp.strategy_id, sp.symbol, sp.side, sp.size, sp.entry_price,
           sp.opening_order_id, sp.profit_lock_note,
           COALESCE(oo.actual_fill_price, sp.entry_price) AS entry,
           oo.sl_price, oo.signal_metadata,
           EXISTS (SELECT 1 FROM order_price_history h WHERE h.order_id = oo.id) AS stop_moved,
           s.account_id, s.profit_lock_r, s.profit_lock_fraction, s.profit_lock_stop_to_entry
    FROM strategy_positions sp
    JOIN strategies s ON s.id = sp.strategy_id
    LEFT JOIN orders oo ON oo.id = sp.opening_order_id
    WHERE sp.status = 'open'
      AND sp.profit_lock_at IS NULL
      AND s.enabled = true
      AND COALESCE(s.is_deleted, false) = false
      AND s.profit_lock_r IS NOT NULL
"""


_NO_RISK = "skipped: original stop distance unknown"


async def _note(pool, pos_id, note: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE strategy_positions SET profit_lock_note = $2 WHERE id = $1", pos_id, note)


async def run_profit_locks(pool) -> None:
    from app.executor_client import get_mark_price, call_executor_modify_stops
    from app.webhook_handler import _get_strategy, close_strategy_position, persist_effective_stops

    async with pool.acquire() as conn:
        rows = await conn.fetch(_CANDIDATES_SQL)

    for row in rows:
        pos_id, side, sid = row["id"], row["side"], row["strategy_id"]
        try:
            entry = float(row["entry"])
            meta = row["signal_metadata"]
            if isinstance(meta, str):
                meta = json.loads(meta or "{}")
            meta = meta or {}
            risk = initial_risk_distance(entry, meta.get("sl_distance_pct"), row["sl_price"], row["stop_moved"])
            if risk is None:
                if row["profit_lock_note"] != _NO_RISK:
                    await _note(pool, pos_id, _NO_RISK)
                continue

            trigger = lock_trigger_price(side, entry, risk, float(row["profit_lock_r"]))
            mark = await get_mark_price(row["account_id"], row["symbol"])
            if mark is None:
                continue
            mark = float(mark)
            if not is_triggered(side, mark, trigger):
                continue

            # Claim first — exactly once, whatever happens next.
            async with pool.acquire() as conn:
                claimed = await conn.fetchval(
                    "UPDATE strategy_positions SET profit_lock_at = NOW(), "
                    "profit_lock_note = 'claimed' "
                    "WHERE id = $1 AND profit_lock_at IS NULL AND status = 'open' RETURNING id",
                    pos_id,
                )
            if not claimed:
                continue

            strategy = await _get_strategy(pool, sid)
            if not strategy:
                await _note(pool, pos_id, "failed: strategy not found")
                continue

            frac = Decimal(str(row["profit_lock_fraction"]))
            close_size = Decimal(str(row["size"])) * frac
            logger.info(
                f"profit-lock {sid} pos={pos_id} {row['symbol']} {side}: mark {mark} crossed "
                f"{trigger:.6g} (+{row['profit_lock_r']}R, R={risk:.6g}) — closing {frac} = {close_size}"
            )
            res = await close_strategy_position(
                pool, strategy, row["symbol"], side, close_size=close_size, reason="profit_lock",
            )
            if not res.get("success"):
                await _note(pool, pos_id, f"failed: partial close {res.get('status')}: {res.get('error_msg')}")
                logger.error(f"profit-lock {sid} pos={pos_id}: partial close failed: {res}")
                continue
            note = (f"closed {close_size} at "
                    f"{res.get('actual_fill_price')} (+{row['profit_lock_r']}R trigger {trigger:.6g})")

            if row["profit_lock_stop_to_entry"]:
                async with pool.acquire() as conn:
                    cur_sl = await conn.fetchval(
                        "SELECT sl_price FROM orders WHERE id = $1", row["opening_order_id"])
                mark2 = await get_mark_price(row["account_id"], row["symbol"])
                mark2 = float(mark2) if mark2 is not None else mark
                if stop_to_entry_allowed(side, entry, cur_sl, mark2):
                    ms = await call_executor_modify_stops(
                        account_id=row["account_id"], symbol=row["symbol"], side=side, sl_price=entry,
                    )
                    if ms.get("success"):
                        await persist_effective_stops(
                            pool, sid, row["opening_order_id"], None, entry, ms.get("preserved") or [],
                        )
                        note += f"; stop moved to entry {entry}"
                    else:
                        note += f"; stop move FAILED: {ms.get('error_msg')}"
                        logger.error(f"profit-lock {sid} pos={pos_id}: stop to entry failed: {ms}")
                else:
                    note += f"; stop left at {cur_sl} (entry not tighter, or mark {mark2} back past entry)"

            await _note(pool, pos_id, note)
            logger.info(f"profit-lock {sid} pos={pos_id}: {note}")
        except Exception as e:
            logger.error(f"profit-lock {sid} pos={pos_id}: unexpected error: {e}", exc_info=True)
