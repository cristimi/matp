# SOL profit lock — half off at +1.5R, rest to entry (2026-11-27)

Request: adjust SOL's stops to raise profit, per the audit's suggestions.
Backup/tag from earlier today still applies (`pre-ai-audit-fixes-20261127`).

## 1. Replay first — the stop move alone loses money

SOL's 131 closed trades replayed on Blofin demo 5m candles (37,800 bars, 2026-07-20 →
now). Every real entry and real exit kept; only the new rule changes a trade, and only
where the rule would have acted before the real exit. Stop-before-target inside a bar.

```
=== all 131
A actual                           n=131 pnl=  56.97 win%=  48 pf=1.42 maxDD=13.35
F BE at 1.0R (lock 0.1R)           n=131 pnl=  44.75 win%=  51 pf=1.38 maxDD=15.59
F BE at 1.0R (lock 0.25R)          n=131 pnl=  50.74 win%=  53 pf=1.43 maxDD=17.66
F BE at 1.5R (lock 0.25R)          n=131 pnl=  56.14 win%=  48 pf=1.43 maxDD=15.16
G 50% at 1.0R, BE 1.0              n=131 pnl=  75.63 win%=  53 pf=1.64 maxDD=13.26
G 50% at 1.25R, BE None            n=131 pnl=  83.49 win%=  50 pf=1.66 maxDD=13.30
G 50% at 1.5R, BE None             (=91.03, duplicated key in the printout)
G 50% at 1.5R, BE 1.5              n=131 pnl=  91.62 win%=  49 pf=1.70 maxDD=13.26
G 50% at 1.75R, BE None            n=131 pnl=  85.35 win%=  48 pf=1.63 maxDD=13.35
G 50% at 2.0R, BE None             n=131 pnl=  58.76 win%=  47 pf=1.43 maxDD=13.35
=== gemma 116
A actual                           n=116 pnl=  70.04 win%=  50 pf=1.57 maxDD=13.35
G 50% at 1.5R, BE 1.5              n=116 pnl= 101.98 win%=  52 pf=1.88 maxDD=13.26
TP distance in R (gemma): min 1.94 median 2.00 max 3.93; below 1.5R: 0 of 116
```

Chosen: close 50% at +1.5R, then move the remaining stop to entry. 1.25–1.75R is a flat
plateau (+26 to +35), so 1.5R is not a knife-edge pick. Break-even alone is rejected.
(A first replay version had a bug that counted partial exits twice; found while
checking the biggest movers, fixed, and the numbers above are from the fixed run.)

## 2. What was built

- `db/migrations/076_profit_lock.sql`: `strategies.profit_lock_r` (NULL = off),
  `profit_lock_fraction` (0.5), `profit_lock_stop_to_entry` (true);
  `strategy_positions.profit_lock_at` / `profit_lock_note`. `db/init.sql` updated.
- `order-listener/app/profit_lock.py`, run by the reconciler every pass (60s).
  R = the ORIGINAL stop distance (`signal_metadata.sl_distance_pct`, written at entry),
  so an earlier stop move can't make it fire early. Claims `profit_lock_at` BEFORE the
  exchange call: once per position, a failure misses rather than repeats. Partial goes
  through `close_strategy_position` (stops resized to the new size), then the stop move
  is tighten-only and keeps the TP.
- `persist_effective_stops` split out of the adjust-stops route so both share it.

## 3. Verification

Tests in the running container:
```
106 passed, 2 warnings in 9.83s      (97 existing + 9 new in tests/test_profit_lock.py)
```

Live on the Blofin demo, on the disabled test strategy hype-test-7db4 (enabled for the
test, trigger 0.02R so it fires at once; restored afterwards):
```
open positions before: 0
open: 200 received OK
profit-lock hype-test-7db4 pos=730edd2f... HYPE-USDT long: mark 66.131 crossed 66.0624 (+0.02R, R=1.32079) — closing 0.5 = 0.30000000000000000000
close_strategy_position: resized resting stops for HYPE-USDT long to the new position size (sl_ok=True, tp_ok=True)
Partially closed position 730edd2f... close_size=0.3, fill=66.129
position: size 0.3, entry 66.036, note 'closed 0.3 at 66.129 (+0.02R trigger 66.0624); stop moved to entry 66.036'
opening order now: sl 66.036 tp 70.006 orig sl dist % 2.0001
price history: [{'seq': 0, 'source': 'adjust_stops', 'sl_price': 66.036, 'tp_price': 70.006, 'size': 0.6}]
exchange triggers: [('sl', '66.036', '3'), ('tp', '70.006', '3')]      <- 3 contracts = 0.3 HYPE
cleanup close: 200 filled True
restored: {'enabled': False, 'stop_reason': 'user', 'profit_lock_r': None}
exchange triggers left: []
```
Booking after a real partial close (also confirms this morning's double-count fix):
```
 hype-test-7db4 | gap 0.000000
 xrp-ai-3844    | gap 0.000000
 sol-ai-6486    | gap 0.000000
```
Test cost on demo: −0.01 net on hype-test-7db4.

Baseline check (throwaway DB): builds, `strategies` count 0, 5 `profit_lock%` columns.

Turned on for SOL:
```
 sol-ai-6486 | t | 1.5 | 0.5 | t
```
No SOL position open now; the first real lock happens on SOL's next winning trade.
Listener healthy, no profit-lock errors in the log.

Not committed: the pre-existing uncommitted `ai-signal-generator/app/graph/llm_chain.py`
and `tests/test_llm_chain.py` changes (not made in this session).
