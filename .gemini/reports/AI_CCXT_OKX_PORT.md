# AI signal generator: ccxt updated so OKX uses port 443

## Why
OKX sent "WebSocket port 8443 will be retired soon. Please migrate to port 443."
ccxt 4.5.64 (cached in the image) used wss://ws.okx.com:8443. ccxt 4.5.95 uses :443.
Only ai-signal-generator connects to OKX live; other services are untouched.

## Change
`ai-signal-generator/requirements.txt`: `ccxt` -> `ccxt>=4.5.95` (forces the pip layer to rebuild).

## Proof
```
$ ./scripts/redeploy.sh ai-signal-generator
✓ ai-signal-generator redeployed.
Up 33 seconds (healthy)
$ python -c "...print(ccxt.__version__, p.okx().urls['api']['ws'])"   (inside the container)
4.5.95 wss://ws.okx.com:443/ws/v5
$ wget -qO- http://ai-signal-generator:8005/health
{"status":"ok",...,"collector":{"running":true,"streams":18,"alive":18,...}}
$ docker compose logs --since 2m ai-signal-generator | grep -ciE "8443|error"
0
$ pytest -q tests        (new image, throwaway container)
130 passed, 6 warnings in 1.50s
```
