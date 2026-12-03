# social-listener: X (@astronomer_zero) via the phone bridge — built, dry-run only

## What changed (nothing deployed; production still reads Telegram)
- `SOCIAL_SOURCE` = `telegram` (default) | `x`. Telegram code kept; Telethon imported only in telegram mode.
- `app/xbridge.py`: read-only client for CT 233 (`docs/xbridge-api.md`). Judges a folder once `done.json`
  exists; skips `superseded` (its `-rerun` replaces it); `not_found` = notification text only.
  Cleans OCR (status bar per screenshot, "Post your reply", junk). posted_at from notification `when`.
- Repost guard: a post >=85% like one judged in the last 30 min is non-actionable (levels still apply).
  Compares the start of both texts, so a truncated failed capture matches its full re-capture.
  (The folder's trailing number repeats between posts, so it is not used as an id.)
- Extractor v8: X prompt (OCR + up to 6 screenshots), quoted post = context only, `own_text` returned,
  final check that the action is stated in his NEW text.
- X rows use tag `x:astronomer_zero` (own stance history; starts flat).
- `app/x_dryrun.py`: replays posts, price at post time + 90 s, no DB writes, no orders.
- Added `tzdata`; compose passes `SOCIAL_SOURCE`, `XBRIDGE_URL`, `XBRIDGE_TOKEN` (default telegram).

## Proof
Tests: `70 passed in 0.31s` (7 new in tests/test_xbridge.py).

Bridge: health with token OK; without token `401`.

Dry run 1 found the 10:54 post ("Overall hard inval for me is here", quoting "I double size of longs")
read as **ADD LONG** — action taken from the quoted post. After the prompt's final-check rule, dry run 2
reads it as **STOP LONG SL 52321**. Dry run 2 (start flat, net account):

| Post (CET) | Capture | His new text (start) | AI reads | MATP would | Why |
|---|---|---|---|---|---|
| 05:13 `0` | not_found | $btc\n\nMain reason I said i want lower yesterday is FOMC coming up on | NONE | nothing | skipped/not_actionable  |
| 05:15 `3` | captured | $btc shorts IV  61k+ -> sub 59k now. Up 3.57 RR now. (Still likely hea | TRIM SHORT @59000 | nothing | skipped/trim_side_mismatch  |
| 05:27 `2-rerun` | captured | $btc  Main reason I said I want lower yesterday is FOMC coming up on t | NONE | nothing | skipped/not_actionable  |
| 05:28 `4-rerun` | not_found | Those who search my clues and hints on my timeline and put them togeth | NONE | nothing | skipped/not_actionable  |
| 05:29 `5-rerun` | captured | Those who search the hints and clues on my timeline and put them toget | NONE | nothing | skipped/not_actionable  |
| 06:22 `3-rerun` | captured | $btc  Yep slowly heading even lower as announced 5 hrs ago. Thank you  | NONE SHORT @61302.2 | nothing | skipped/not_actionable  |
| 06:25 `3` | captured | Are you entertained? | NONE | nothing | skipped/not_actionable  |
| 06:31 `3-rerun` | captured | $btc  And by the way, the dump into the FOMC low is usually very harsh | NONE SHORT | nothing | skipped/not_actionable  |
| 06:55 `3-rerun` | captured | $btc\n\nThe post that will prepare your mind:\n\nPart 4 from last week | NONE | nothing | skipped/not_actionable  |
| 07:17 `3` | captured | 😉 | NONE | nothing | skipped/not_actionable  |
| 07:28 `3-rerun` | captured | $btc  And, we have touchdown! 61k+ -> 56.7k.  That's it.  I fully clos | FLIP LONG @56700 | nothing | skipped/stale_price  |
| 08:08 `3-rerun` | captured | $btc  So I just flipped shorts into longs at 56.7k.  Whilst we were in | FLIP LONG @56700 | open_long | acted/ok  |
| 08:27 `3-rerun` | captured | $btc FOMC reversal longs  So since I anticipate a lot of questions aro | OPEN LONG @56700 | nothing | skipped/no_state_change  |
| 08:31 `3` | captured | $btc FOMC reversal longs\n\nSo since I anticipate a lot of questions a | OPEN LONG @56700 | nothing | skipped/not_actionable repost of 20261203-082725-3-rerun (0.99) |
| 09:03 `3` | captured | Discomfort is your friend. Comfort is your enemy. | NONE | nothing | skipped/not_actionable  |
| 10:44 `0` | captured | $btc  Lows are taken. I double size of longs.  And I'm full size long  | ADD LONG @56700 | add_long | acted/add_at_market  |
| 10:54 `2` | captured | $btc longs\n\nOverall hard inval for me is here just in case price doe | STOP LONG SL 52321 | nothing | skipped/stop_only  |

Note: the 52,321 stop would be refused live by the existing tighten-only rule (below the 56.7k entry
= `stop_would_widen_risk`); order-listener's guaranteed SL stays.

## Live switch (2026-12-03, Cristi's request)
- New strategy `social-btc-x-506b` "Social BTC (AstronomerZero on X)", Blofin **demo** account
  (the only Blofin account), settings copied from `social-btc-astro`: BTC-USDT, 20x isolated,
  margin/trade 15, max drawdown 50%, intrabar. Allocation 100, taken from stopped `hype-test-7db4`
  (171.40 -> 71.40), one transaction, logged as actor `claude:x-source-setup`.
- `.env` (backup `.env.bak-20261203`, now git-ignored): `SOCIAL_SOURCE=x`, `XBRIDGE_TOKEN`,
  `SOCIAL_EXECUTION_STRATEGY_ID=social-btc-x-506b`. `./scripts/redeploy.sh social-listener`.

Proof:
```
LIVE execution armed: strategy=social-btc-x-506b (Social BTC (AstronomerZero on X)) account=blofin-blofin-demo-v5vr allocation=100 margin/trade=15 leverage=20x isolated position_mode=net
X source: @astronomer_zero via http://192.168.1.233:8233 (tag x:astronomer_zero)
BRAIN msg 202612030728521 FLAT->LONG open_long leg=LONG [acted/backfill_replay] mode=shadow
BRAIN msg 202612031044400 LONG->LONG add_long leg=LONG [skipped/backfill_no_add] mode=shadow
BRAIN msg 202612031054390 LONG->LONG none leg=None [skipped/stop_only] mode=shadow
orders_sent (x:astronomer_zero, mode=live) = 0
```
Old posts were replayed as backfill (no orders); the recorded LONG was then cleared by the closed-leg
sweep because the new strategy holds no position. The next fresh post trades on the demo account.

## Manual 1/3 long + extractor v9 (2026-12-03, Cristi's request)
- Manual entry matching the trader's "second try (1/3 size)" at 52.3k: `emitter.emit("add_long", open_size=1/3 standard)`
  through order-listener; X leg recorded LONG.
```
strategy social-btc-x-506b mark 52988.9 size 0.00188719 notional 100.0
ok True add_long->81efd31f-5c4b-43e7-9ca0-954318acab29
Guaranteed SL: strategy=social-btc-x-506b side=long entry=52984.7 sl=50573.9 source=liquidation_safe
position: long 0.001900 @ 52962.1 open
```
- Extractor v9: explaining a held trade is NONE (wins over chart entry labels); re-entry after a stop is OPEN, not ADD.
- Same-call guard: a new OPEN/FLIP, same direction, price within 0.3%, within 6 h of an entry that was actually
  taken (`decision='acted'`) is not traded again. ADDs are never treated as repeats.
- X loop: a post that was extracted but changed nothing is no longer re-checked every 10 s.

Proof: `71 passed`. Dry run (all posts) — before: 11:04 read as ADD, 11:48 as OPEN LONG (re-announced entry);
after:
```
20261203-080808-3-rerun  FLIP  BTC  LONG  -> open_long    [acted/ok]
20261203-104440-0        ADD   BTC  LONG  -> add_long     [acted/add_at_market]
20261203-105439-2        STOP  BTC  LONG  -> none         [skipped/stop_only]
20261203-110419-3        OPEN  BTC  LONG  -> none         [skipped/no_state_change]   (dry run cannot see the stop-out)
20261203-114844-4        NONE  BTC  LONG  -> none         [skipped/not_actionable]
20261203-115107-5        NONE  BTC  LONG  -> none         [skipped/not_actionable]
```
Redeployed: `LIVE execution armed: strategy=social-btc-x-506b`, `X source: @astronomer_zero`, extractor file in
container contains the v9 rule (grep count 1); X leg BTC LONG open, position long 0.0019 @ 52962.1.
