# Roadmap: TensorTrade added as a low-priority idea

Date: 2026-11-27

## What changed
Added one entry to the end of the "Deferred Backlog" list in `docs/ROADMAP.md`:
"Idea (low priority): reinforcement-learning signal source via TensorTrade".

It records the review of https://github.com/tensortrade-org/tensortrade:
- Simulation/backtest only, no real-exchange connectors.
- Only possible fit: an extra signal source, trained offline, fed through the
  order-listener guards like the other signal sources.
- Deferred because its own README shows agents lose money at a 0.1% fee, it has
  heavy dependencies (Ray/RLlib, sometimes TensorFlow), and the host is already
  under high load.
- If picked up: sandbox outside the compose stack first; integrate only if a
  fee-inclusive backtest beats buy-and-hold and the existing strategies.

No code or running services changed. Nothing to redeploy.

## Proof

```
$ git diff --stat docs/ROADMAP.md
 docs/ROADMAP.md | 14 ++++++++++++++
 1 file changed, 14 insertions(+)

$ grep -n "TensorTrade" docs/ROADMAP.md
226:- **Idea (low priority): reinforcement-learning signal source via TensorTrade** — reviewed
```
