# AI signal generator: missing numbers on "hold" no longer fail the check

## Change
`ai-signal-generator/app/graph/llm_chain.py`: `size_pct`, `stop_loss_pct`, `take_profit_pct`
now default to 0. Models often leave them out on hold/close answers; that used to fail
validation and trigger an escalation to the premium model. Opens stay safe: node_guard
still rejects any open whose SL/TP is 0. New test `test_hold_without_numeric_fields_parses`.

## Proof
Tests (throwaway container, source mounted):
```
20 passed, 2 warnings in 0.12s
```
Deploy (`./scripts/redeploy.sh ai-signal-generator`):
```
✓ ai-signal-generator redeployed.
Up 30 seconds (healthy)
$ grep -c "default=0.0" app/graph/llm_chain.py   (inside the container)
3
$ wget -qO- http://ai-signal-generator:8005/health
{"status":"ok","service":"ai-signal-generator","collector":{"running":true,"streams":18,"alive":18,...}}
```

## Note
After restart the OKX feed logs a notice: "WebSocket port 8443 will be retired soon.
Please migrate to port 443." Streams reconnect (18/18 alive). The port is chosen by the
ccxt library, not our code; follow-up: update ccxt when OKX retires 8443.
