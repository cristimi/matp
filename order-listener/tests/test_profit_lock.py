"""Profit lock (migration 076): pure decisions + the exactly-once runner."""
import pytest
from decimal import Decimal

from app import profit_lock as pl


# ── pure decisions ────────────────────────────────────────────────────────────

def test_risk_prefers_entry_time_metadata_even_after_stop_moved():
    # A stop already moved to 70.6 must not shrink R: metadata says 1.5% of 70.0.
    assert pl.initial_risk_distance(70.0, 1.5, 70.6, stop_ever_moved=True) == pytest.approx(1.05)


def test_risk_falls_back_to_sl_price_only_when_never_moved():
    assert pl.initial_risk_distance(70.0, None, 71.05, stop_ever_moved=False) == pytest.approx(1.05)
    assert pl.initial_risk_distance(70.0, None, 71.05, stop_ever_moved=True) is None
    assert pl.initial_risk_distance(70.0, None, 70.0, stop_ever_moved=False) is None


def test_trigger_and_crossing_are_direction_aware():
    assert pl.lock_trigger_price("short", 70.0, 1.0, 1.5) == pytest.approx(68.5)
    assert pl.lock_trigger_price("long", 70.0, 1.0, 1.5) == pytest.approx(71.5)
    assert pl.is_triggered("short", 68.4, 68.5) and not pl.is_triggered("short", 68.6, 68.5)
    assert pl.is_triggered("long", 71.6, 71.5) and not pl.is_triggered("long", 71.4, 71.5)


def test_stop_to_entry_is_tighten_only():
    # short: entry 70, stop 71 -> moving to 70 tightens; a stop already at 69.9 is better.
    assert pl.stop_to_entry_allowed("short", 70.0, 71.0, 68.5)
    assert not pl.stop_to_entry_allowed("short", 70.0, 69.9, 68.5)
    # market back above entry on a short: a stop at entry would fire at once.
    assert not pl.stop_to_entry_allowed("short", 70.0, 71.0, 70.2)
    assert pl.stop_to_entry_allowed("long", 70.0, 69.0, 71.5)
    assert not pl.stop_to_entry_allowed("long", 70.0, 70.1, 71.5)


# ── runner ────────────────────────────────────────────────────────────────────

class _Conn:
    def __init__(self, st): self.st = st
    async def fetch(self, q, *a): return self.st["rows"]
    async def fetchval(self, q, *a):
        if "SET profit_lock_at" in q:
            if self.st["claimed"]:
                return None
            self.st["claimed"] = True
            return a[0]
        if "SELECT sl_price" in q:
            return self.st["cur_sl"]
    async def execute(self, q, *a):
        self.st["notes"].append(a[-1])


class _Acq:
    def __init__(self, c): self.c = c
    async def __aenter__(self): return self.c
    async def __aexit__(self, *a): return False


class _Pool:
    def __init__(self, st): self.c = _Conn(st)
    def acquire(self): return _Acq(self.c)


def _row(**kw):
    r = dict(id="p1", strategy_id="sol-ai-6486", symbol="SOL-USDT", side="short", size=Decimal("2.8"),
             entry_price=70.0, opening_order_id="o1", profit_lock_note=None, entry=70.0, sl_price=71.05,
             signal_metadata={"sl_distance_pct": 1.5}, stop_moved=False, account_id="acct",
             profit_lock_r=Decimal("1.5"), profit_lock_fraction=Decimal("0.5"), profit_lock_stop_to_entry=True)
    r.update(kw)
    return r


async def _run(monkeypatch, st, marks):
    import app.executor_client as ec
    import app.webhook_handler as wh
    calls = {"close": [], "stops": [], "persist": []}
    it = iter(marks)

    async def mark(acct, sym): return next(it)
    async def close(pool, strategy, symbol, side, close_size=None, reason=None):
        calls["close"].append((symbol, side, close_size, reason))
        return {"success": True, "actual_fill_price": 68.4}
    async def stops(**kw):
        calls["stops"].append(kw)
        return {"success": True, "preserved": [{"tpsl": "tp", "triggerPx": "67.9"}]}
    async def persist(*a): calls["persist"].append(a); return (None, a[4])
    async def strat(pool, sid): return {"id": sid, "account_id": "acct"}

    monkeypatch.setattr(ec, "get_mark_price", mark)
    monkeypatch.setattr(ec, "call_executor_modify_stops", stops)
    monkeypatch.setattr(wh, "close_strategy_position", close)
    monkeypatch.setattr(wh, "persist_effective_stops", persist)
    monkeypatch.setattr(wh, "_get_strategy", strat)
    await pl.run_profit_locks(_Pool(st))
    return calls


def _st(rows, cur_sl=71.05):
    return {"rows": rows, "claimed": False, "cur_sl": cur_sl, "notes": []}


@pytest.mark.asyncio
async def test_not_reached_does_nothing(monkeypatch):
    st = _st([_row()])
    calls = await _run(monkeypatch, st, [68.6])          # trigger is 68.425
    assert calls["close"] == [] and not st["claimed"]


@pytest.mark.asyncio
async def test_reached_closes_half_then_moves_stop_to_entry(monkeypatch):
    st = _st([_row()])
    calls = await _run(monkeypatch, st, [68.4, 68.4])
    assert calls["close"] == [("SOL-USDT", "short", Decimal("1.40"), "profit_lock")]
    assert calls["stops"][0]["sl_price"] == 70.0 and "tp_price" not in calls["stops"][0]
    assert calls["persist"][0][4] == 70.0
    assert "stop moved to entry 70.0" in st["notes"][-1]


@pytest.mark.asyncio
async def test_already_claimed_never_fires_twice(monkeypatch):
    st = _st([_row()]); st["claimed"] = True
    calls = await _run(monkeypatch, st, [68.0])
    assert calls["close"] == []


@pytest.mark.asyncio
async def test_unknown_risk_is_skipped_and_noted(monkeypatch):
    st = _st([_row(signal_metadata={}, stop_moved=True)])
    calls = await _run(monkeypatch, st, [])
    assert calls["close"] == [] and st["notes"] == [pl._NO_RISK]


@pytest.mark.asyncio
async def test_stop_not_moved_when_already_tighter(monkeypatch):
    st = _st([_row()], cur_sl=69.5)
    calls = await _run(monkeypatch, st, [68.4, 68.4])
    assert len(calls["close"]) == 1 and calls["stops"] == []
    assert "stop left at 69.5" in st["notes"][-1]
