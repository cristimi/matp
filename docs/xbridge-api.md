# xbridge read-only API (CT 233 → MATP)

Contract between the phone bridge (CT 233, built by the homelab project) and
MATP's `social-listener` (CT 250). MATP only reads; it never writes to CT 233.

## Service

- Runs in CT 233, listens on `0.0.0.0:8233` (plain HTTP, home network only).
- No Zoraxy route, no router port forward.
- Serves only `/opt/xbridge/posts`, read-only. Only `GET` is allowed; any other
  method returns 405.
- Every request needs the header `Authorization: Bearer <token>`. A missing or
  wrong token returns 401. The token is a random 32+ character string. Store it
  in CT 233 (for example `/opt/xbridge/api.token`, mode 600) and in MATP's
  `.env` as `XBRIDGE_TOKEN`.
- Rejects any path that leaves the posts folder (`..`, absolute paths, symlinks
  pointing outside) with 404.

## Endpoints

### `GET /health`

`{"ok": true}`. Needs the token too.

### `GET /posts?since=<folder name>`

Lists post folders, oldest first. `since` is optional: when it's given, only
folders whose name sorts after it are returned.

```json
[
  {
    "id": "20261202-213455-1234",
    "mtime": 1796250000.12,
    "files": ["notification.json", "post.txt", "shot-01.png", "shot-01.txt"]
  }
]
```

- `id`: the folder name, exactly as it is on disk (including `-rerun`).
- `mtime`: the newest modification time (Unix seconds) of any file in the folder.
  MATP uses it to decide whether a capture is still running.
- `files`: the file names in the folder, sorted.

### `GET /posts/<id>/<file>`

Returns the raw file. Content types: `.json` → `application/json`, `.txt` →
`text/plain; charset=utf-8`, `.png` → `image/png`. Unknown folder or file → 404.

## How MATP uses it

- Polls `/posts?since=<last id>` every 10 s.
- A folder counts as complete when it has `post.txt`. A folder without `post.txt`
  is retried until it's 3 minutes old; after that MATP uses the text in
  `notification.json` only.
- MATP never asks for a folder to be deleted or changed.
