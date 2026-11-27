# AI strategies — fixes after the demo audit (2026-11-27)

Follows `ai-strategies-demo-audit-2026-11-27.md`. Backup taken first:
`~/backups/backup_strategies_20261127.sql` (strategies + ai_strategy_config, data only,
not in the repo because it holds webhook secrets) and git tag `pre-ai-audit-fixes-20261127`.

## 1. Partial closes were booked into strategy capital twice — fixed

Root cause: `sync_position_pnl` branch (1) booked a partial close while the position was
still open (`pnl_realized IS NULL`); at the full close the final leg was booked, then branch
(2) booked the correction (= the partial) again. The gap equals the partial-close P&L:

```
             id             |  gap  | partial_net_since_fix | n_partials
 sol-ai-6486                | 64.15 |                 70.32 |        128
 xrp-ai-3844                |  6.98 |                  7.96 |         16
 social-btc-astro           |  6.73 |                  7.12 |          6
 ai-btc-6f8c                | -1.02 |                 -0.93 |          3
```

Fix: `order-listener/app/webhook_handler.py` branch (1) also requires `sp.status = 'closed'`.

Deployed and tested in the running container:
```
✓ order-listener redeployed.
running Up 5 seconds (health: starting)
1                                   <- grep of the new line inside the container
97 passed, 2 warnings in 10.27s
```

Rolled-back transaction with a fake open position + partial close order:
```
--- new rule, position still OPEN after a partial close (expect 0 rows):
(0 rows)
--- old rule on the same row (expect 1 row = the double booking):
 00000000-0000-0000-0000-0000000000b1
--- new rule after the position CLOSES (expect 1 row):
 00000000-0000-0000-0000-0000000000b1
ROLLBACK
```

Data corrected (one transaction, logged in `strategy_change_log` by `audit-2026-11-27`):
```
--- before
 sol-ai-6486                | 64.15 | 221.12 | 226.77 |    121.12
 xrp-ai-3844                |  6.98 | 111.94 | 130.54 |     11.95
--- after (alloc | peak | pnl_total | gap_now)
 sol-ai-6486                | 156.97 | 162.62 |     56.97 |  0.0000
 xrp-ai-3844                | 104.96 | 123.56 |      4.97 |  0.0000
 social-btc-astro           |  -0.32 | 106.81 |   -100.32 |  0.0000
 (all 12 strategies: gap_now 0.0000)
```
Note: social-btc-astro (already disabled by its drawdown stop) now shows capital −0.32.

## 2. SOL now runs on the model that earned its profit

Live probe before saving:
```
== gemma-4-26b-a4b-it  {"ok":true,"provider":"google","model":"gemma-4-26b-a4b-it","reason":""}
== gemma-4-31b-it      {"ok":true,"provider":"google","model":"gemma-4-31b-it","reason":""}
```
Saved via `PUT /ai/strategies/sol-ai-6486/config` (the dashboard route, which verifies):
```
200 {"id":"sol-ai-6486","provider":"google","model":"gemma-4-26b-a4b-it","chain":[{"model":"gemma-4-31b-it","provider":"google"}]}
```
Explicit fallback chain = gemma-4-31b only, so no more dead cerebras / gemini-2.5 attempts.

## 3. Four losing strategies stopped

Through `POST /strategies/:id/stop` (same as the Stop button; flattens, then disables):
```
ai-btc-6f8c 200 {"stopped":"ai-btc-6f8c","enabled":false,"legs_closed":0,"errors":[]}
eth-ai-34d2 200 {"stopped":"eth-ai-34d2","enabled":false,"legs_closed":0,"errors":[]}
bnb-ai-scalper-edbb 200 {"stopped":"bnb-ai-scalper-edbb","enabled":false,"legs_closed":0,"errors":[]}
tao-ai-range-rotation-d257 200 {"stopped":"tao-ai-range-rotation-d257","enabled":false,"legs_closed":0,"errors":[]}
```
Nothing was open on either exchange (`/accounts/*/orders` and `/positions` both `[]`).
AI service confirmed: `Scheduler stopped strategy=...` for all four. HYPE was already off.
Still running: sol-ai-6486, xrp-ai-3844 (XRP's primary llama-3.3-70b is gone at groq; it
trades through fallbacks — not changed, not asked).

## 4. First SOL cycle on the new model

```
    triggered_at     | llm_provider |     llm_model      | llm_tier | proposed_action | confidence | gate_passed | gate_rejection_reason | failed_attempts
 2026-11-27 05:00:10 | google       | gemma-4-26b-a4b-it | premium  | hold            |      0.000 | f           | hold_or_adjust        |               0
```
Answered by the new primary on the first try (0 failed attempts; before: gpt-oss-120b failed
1106 of 1106 times in 30 days). A 0.000-confidence hold is normal for this model
(14 of 777 holds in the last 30 days).

Not committed: the uncommitted `ai-signal-generator/app/graph/llm_chain.py` +
`tests/test_llm_chain.py` changes found in the working tree at session start (not made here).
