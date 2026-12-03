"""Dry run: judge captured X posts with the CURRENT extractor and gates. No orders.

Reads post folders from the phone bridge API, or from a local copy of
/opt/xbridge/posts, sends each one to the extractor exactly as the live X source
would, and runs the state machine on it, carrying the stance from post to post.

Writes nothing to the database and sends nothing to order-listener. It reads the
database only for the LLM keys and the execution account's position mode.

    python -m app.x_dryrun [--dir /path/to/posts] [--out result.json] [--start FLAT]

Each post is judged as of its post time plus a typical live capture delay, with
the market price from the 1m candle stream at that moment — so it shows what the
listener would have decided live, not what it would decide now.
"""
import argparse
import asyncio
import json
import os
import time
from datetime import datetime, timedelta, timezone

from app import db, marketdata, xbridge
from app.config import settings
from app.extractor import extract
from app.legs import Legs
from app.statemachine import evaluate


class LocalBridge(xbridge.XBridge):
    """The same interface as the API client, over a local copy of the posts folder."""

    def __init__(self, root: str):
        self.root = root

    async def close(self) -> None:
        pass

    async def list_posts(self, since: str | None = None) -> list[dict]:
        out = []
        for name in sorted(os.listdir(self.root)):
            path = os.path.join(self.root, name)
            if not os.path.isdir(path) or (since and name <= since):
                continue
            files = sorted(os.listdir(path))
            done = None
            if "done.json" in files:
                with open(os.path.join(path, "done.json")) as f:
                    done = json.load(f)
            out.append({"name": name, "done": done, "files": files})
        return out

    async def get(self, folder_id: str, name: str) -> bytes:
        with open(os.path.join(self.root, folder_id, name), "rb") as f:
            return f.read()


async def _price_at(asset: str | None, when: datetime) -> float | None:
    if not asset:
        return None
    try:
        return await marketdata.get_close_at(asset, int(when.timestamp() * 1000))
    except Exception:  # noqa: BLE001
        return None


async def run(bridge, start: str, out_path: str | None, since: str | None = None) -> list[dict]:
    from app.config_secrets import apply_llm_key_overrides
    from app.main import _resolve_multi_position

    await db.init_db()
    await apply_llm_key_overrides(db.pool(), settings)
    multi = await _resolve_multi_position()

    legs = {}   # asset -> Legs, starting from --start for every asset
    seen: list[dict] = []   # judged posts, for the repost check
    rows: list[dict] = []

    for post in await bridge.list_posts(since):
        meta = xbridge.parse_folder(xbridge.post_name(post))
        if meta is None or not xbridge.ready(post):
            continue   # still running, or superseded by its "-rerun" folder
        rec = await bridge.to_record(post)
        # Most folders were re-captured afterwards ("backfilled"), so their finish
        # time is not when a live run would have judged them. Use the typical live
        # delay instead: notification within seconds, capture 30-90 s.
        decided_at = rec["posted_at"] + timedelta(seconds=settings.xbridge_dryrun_delay_seconds)

        t0 = time.time()
        ext = await extract(rec["raw_text"], rec["preview_text"], rec["image_bytes"],
                            images=rec["images"], x_post=True)
        rec = {**rec, **ext}
        note = ""
        if ext["failed"]:
            note = "extraction failed"

        hit = xbridge.find_repost(rec.get("own_text") or rec["raw_text"], rec["posted_at"],
                                  seen, settings.xbridge_repost_window_minutes,
                                  settings.xbridge_repost_similarity)
        if hit is not None and rec["is_actionable"]:
            rec["is_actionable"] = False
            note = f"repost of {hit['folder']} ({hit['score']:.2f})"
        if rec["is_actionable"]:
            same = xbridge.find_same_call(rec, seen, settings.xbridge_same_call_hours,
                                          settings.xbridge_same_call_price_tolerance)
            if same is not None:
                rec["is_actionable"] = False
                note = f"same call as {same['folder']}"
        seen.append({"channel_msg_id": rec["channel_msg_id"], "posted_at": rec["posted_at"],
                     "text": rec.get("own_text") or rec["raw_text"], "folder": rec["folder"],
                     "is_actionable": rec["is_actionable"], "action_type": rec["action_type"],
                     "direction": rec["direction"], "reference_price": rec["reference_price"],
                     "acted": False})

        asset = (rec["asset"] or "").upper() or None
        cur = legs.get(asset) or Legs.from_stance(start)
        mark = await _price_at(asset, decided_at)
        implied = await _price_at(asset, rec["posted_at"]) if rec["reference_price"] is None else None

        if rec["is_actionable"]:
            d = evaluate(rec, "live", cur, mark, implied, now=decided_at, multi=multi)
        else:
            d = {"decision": "skipped", "reason": "not_actionable", "intended_signal": "none",
                 "from_state": cur.label(), "to_state": cur.label(), "advance": False,
                 "to_legs": cur, "size_fraction": None, "trigger_price": None}
        seen[-1]["acted"] = d["decision"] == "acted"
        if d["advance"] and asset:
            legs[asset] = d["to_legs"]

        row = {
            "folder": rec["folder"],
            "posted_at_utc": rec["posted_at"].isoformat(),
            "delay_s": round((decided_at - rec["posted_at"]).total_seconds()),
            "capture": rec["capture_status"],
            "screenshots": len(rec["images"]),
            "own_text": rec.get("own_text"),
            "action": rec["action_type"], "asset": asset, "direction": rec["direction"],
            "actionable": rec["is_actionable"], "confidence": rec["confidence"],
            "reference_price": rec["reference_price"], "stop_price": rec["stop_price"],
            "take_profit_price": rec["take_profit_price"],
            "size_fraction": rec["size_fraction"], "trigger_price": rec["trigger_price"],
            "mark": mark,
            "from": d["from_state"], "to": d["to_state"],
            "signal": d["intended_signal"], "decision": d["decision"], "reason": d["reason"],
            "note": note, "model": rec["model"], "llm_seconds": round(time.time() - t0, 1),
            "reasoning": (rec["raw_llm_json"] or {}).get("reasoning"),
        }
        rows.append(row)
        print(f"{row['folder']}  {row['action']:<5} {asset or '-':<4} {row['direction'] or '-':<5} "
              f"conf={row['confidence']:.2f} -> {row['signal']:<12} "
              f"[{row['decision']}/{row['reason']}] {note}", flush=True)

    if out_path:
        with open(out_path, "w") as f:
            json.dump(rows, f, indent=2, default=str)
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", help="local copy of /opt/xbridge/posts (default: the bridge API)")
    ap.add_argument("--out", help="write the full result as JSON here")
    ap.add_argument("--since", help="only folders whose name sorts after this")
    ap.add_argument("--start", default="FLAT", help="stance before the first post: FLAT, LONG or SHORT")
    a = ap.parse_args()
    bridge = LocalBridge(a.dir) if a.dir else xbridge.XBridge()
    asyncio.run(run(bridge, a.start, a.out, a.since))


if __name__ == "__main__":
    main()
