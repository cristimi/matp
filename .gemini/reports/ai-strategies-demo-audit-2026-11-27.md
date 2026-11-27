# AI strategies — demo audit (2026-11-27)

Scope: the 7 `ai_engine` strategies. Every account is demo (`blofin-blofin-demo-v5vr`,
`hyperliquid-hyperliquid-hqdy`, both `mode=demo`). No live account exists.
All P&L below is `strategy_positions.pnl_realized`, which is **net of fees** (checked:
SOL closing-order P&L 89.10 − fees 32.13 = 56.97 = sum of positions).

## 1. Results per strategy

```
        strategy_id         |  n  |  pnl   | wins | losses | avg_win | avg_loss |  pf  |   first    |    last
 sol-ai-6486                | 131 |  56.97 |   63 |     68 |    3.07 |    -2.00 | 1.42 | 2026-07-22 | 2026-11-25
 xrp-ai-3844                |  23 |   4.97 |    8 |     15 |    7.53 |    -3.69 | 1.09 | 2026-09-23 | 2026-11-25
 ai-btc-6f8c                |  24 |  -2.93 |   11 |     13 |    1.01 |    -1.08 | 0.79 | 2026-06-20 | 2026-08-20
 hype-breakout-da2e         |   6 |  -9.32 |    2 |      4 |    2.04 |    -3.35 | 0.30 | 2026-07-05 | 2026-07-16
 eth-ai-34d2                |  31 | -17.63 |   12 |     19 |    0.54 |    -1.27 | 0.27 | 2026-07-09 | 2026-09-15
 bnb-ai-scalper-edbb        | 114 | -30.43 |   38 |     76 |    1.31 |    -1.06 | 0.62 | 2026-07-16 | 2026-10-26
 tao-ai-range-rotation-d257 | 367 | -42.19 |  147 |    220 |    1.34 |    -1.08 | 0.82 | 2026-07-09 | 2026-10-26
```

Max drawdown (closed trades) and t-stat (≈2 = unlikely to be luck):

```
 ai-btc-6f8c                |   5.86 |  -0.43
 bnb-ai-scalper-edbb        |  39.86 |  -2.00
 eth-ai-34d2                |  18.60 |  -1.45
 hype-breakout-da2e         |  13.40 |  -1.09
 sol-ai-6486                |  13.35 |   1.55
 tao-ai-range-rotation-d257 |  67.73 |  -1.63
 xrp-ai-3844                |  28.36 |   0.17
```

Monthly (SOL made money in both the Aug–Sep rally 75→124 and the Nov fall to 70):

```
 sol-ai-6486 | 2026-07 |  7 |  -9.51     xrp-ai-3844 | 2026-09 |  4 |  -3.49
 sol-ai-6486 | 2026-08 | 24 |  28.32     xrp-ai-3844 | 2026-10 |  5 | -20.28
 sol-ai-6486 | 2026-09 | 22 |  -3.00     xrp-ai-3844 | 2026-11 | 14 |  28.74
 sol-ai-6486 | 2026-10 | 43 |  11.57
 sol-ai-6486 | 2026-11 | 35 |  29.59
```

Side split: SOL long 56 / +23.46, short 75 / +33.52 (both sides win).
TAO: 364 of 367 trades were shorts. XRP longs 6 / −11.39, shorts 17 / +16.36.

## 2. SOL's profit came from the fallback model, not the configured one

```
 sol-ai-6486 | gemma-4-26b-a4b-it | 107 |  46.41 | 54
 sol-ai-6486 | gemma-4-31b-it     |   9 |  23.63 |  4
 sol-ai-6486 | gpt-oss-120b       |  10 | -11.39 |  3   <- configured primary
```
gemma-only subset: 116 trades, +70.04, PF 1.57, t = 1.95 (2026-08-19 → 2026-11-26).

## 3. Primary models are dead (last 30 days)

```
 sol-ai-6486  | gpt-oss-120b            | 1106 cycles | 1106 failed   (cerebras 402 payment required)
 xrp-ai-3844  | llama-3.3-70b-versatile |  144        |  144 failed   (groq 404 model removed)
 ai-btc-6f8c  | llama-3.3-70b-versatile |   96        |   96 failed
 eth-ai-34d2  | zai-glm-4.7             |  200        |   79 failed   (cerebras 404 model archived)
```
Fallbacks also hit `gemini-2.5-flash/pro` 404 (retired) and Google "prepayment credits are
depleted". SOL was blind on 1106 of 1991 cycles (56%).

## 4. Bug: strategy capital is overstated for SOL and XRP

```
             id             | alloc  | init  |  diff  | pos_pnl
 sol-ai-6486                | 221.12 |   100 | 121.12 |   56.97
 xrp-ai-3844                | 111.94 | 99.99 |  11.95 |    4.97
 (all other strategies: diff == pos_pnl within 0.7)
```
`capital_allocation` / `pnl_total` carry +64.15 (SOL) and +6.98 (XRP) that no trade earned.
Both are the only strategies that use partial closes. Logs since 2026-10-31 show the
`sync_position_pnl` correction path booking correctly, so the extra was most likely booked
before that. Effect: the drawdown stop is measured from a peak that is too high.

## 5. Trade management

Average favourable move reaches ~1.1R, but the average closed trade keeps ~0.09R (SOL).
SOL exit reasons: take-profit +93.88, exchange-closed +48.33, stop-loss −52.64,
AI early close (`signal_close`) −32.60. TAO: stop-loss 140 × = −177.94.

```
 sol-ai-6486                |  1.11 mfe_r | -0.58 mae_r
 tao-ai-range-rotation-d257 |  0.95       | -0.76  (35 trades reached +1R and still lost)
```

BNB and TAO have opened nothing since 2026-10-26: 30 days of `hold` from the cheap scout
model glm-4-flash, which also opened 79 BNB / 356 TAO trades that lost −21.64 / −45.78.

## 6. Verdict

Only **sol-ai-6486** is a candidate, and not yet. Conditions before real money:
1. Make `gemma-4-26b-a4b-it` its primary model (what actually earned the profit), fix keys.
2. Fix the capital over-booking.
3. Run 4 more weeks on demo with the pinned model; go live only if t ≥ 2 and PF ≥ 1.3 hold.
4. Start live small: $100 allocation, $1–2 risk per trade, trade-only API key.

Everything else: stop (BTC, ETH, BNB, TAO, HYPE) or keep observing (XRP, 23 trades only).
Note: Hyperliquid strategies run on testnet, ~1% away from mainnet prices.
