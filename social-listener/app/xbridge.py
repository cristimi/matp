"""
X posts from the phone bridge (CT 233), read over its read-only HTTP API.

The bridge watches the X app's notifications for the trader and saves each new
post as a folder: notification.json, screenshots (shot-NN.png), their OCR
(shot-NN.txt) and the merged OCR (post.txt). See docs/xbridge-api.md.

This module only reads. It turns one folder into the same record shape the
Telegram path builds, so the rest of the listener judges both the same way.
"""
import difflib
import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx

from app.config import settings

log = logging.getLogger(__name__)

# The bridge names folders in the phone's local time.
_LOCAL_TZ = ZoneInfo("CET")

# <YYYYMMDD-HHMMSS>-<notification id>[-rerun]. The notification id is the phone's
# slot number and repeats between posts, so it never identifies a post on its own.
_FOLDER = re.compile(r"^(\d{8})-(\d{6})-(.+?)(-rerun)?$")

# The phone's status bar, repeated at the top of every screenshot: icons, the
# battery percent and the clock, e.g. '"IEX OO 9S 100 % SS} 11:08'.
_STATUS_BAR = re.compile(r"\d{1,3}\s?%.{0,20}\b\d{1,2}:\d{2}\s*$")

# Lines that are the phone's screen, not the post.
_NOISE = [
    re.compile(r"post your reply", re.I),
    re.compile(r"^\s*(reply|repost|like|bookmark|share)\s*$", re.I),
    re.compile(r"^\s*(follow|following|subscribe)\s*$", re.I),
    re.compile(r"^\s*←?\s*post\s*$", re.I),                     # "Post" page title
    re.compile(r"^\s*translate post\s*$", re.I),
]


def parse_folder(folder_id: str) -> dict | None:
    """Split a folder name into its parts, or None if it is not a post folder."""
    m = _FOLDER.match(folder_id)
    if not m:
        return None
    date, time, notif, rerun = m.groups()
    return {
        "key_id": int(date + time) * 10 + (1 if rerun else 0),
        "folder_time": datetime.strptime(date + time, "%Y%m%d%H%M%S").replace(tzinfo=_LOCAL_TZ),
        "notif_id": notif,
        "rerun": bool(rerun),
    }


def _junk(line: str) -> bool:
    """A line that is mostly OCR debris (emoji read as symbols, icon fragments)."""
    s = line.strip()
    if not s:
        return False
    good = sum(ch.isalnum() or ch.isspace() for ch in s)
    return good / len(s) < 0.5


def clean_ocr(text: str) -> str:
    """Drop the phone's screen furniture and OCR debris, keep the post's own lines.

    Conservative on purpose: anything that might be part of the post stays, because
    the model also sees the screenshots and can ignore a stray line, but cannot
    recover a number this function threw away.
    """
    out: list[str] = []
    for line in (text or "").splitlines():
        if _STATUS_BAR.search(line) or any(p.search(line) for p in _NOISE) or _junk(line):
            continue
        line = line.rstrip()
        if not line and (not out or not out[-1]):
            continue   # collapse blank runs
        out.append(line)
    return "\n".join(out).strip()


def similarity(a: str, b: str) -> float:
    """How alike two post texts are, 0..1, ignoring case and spacing."""
    def norm(s: str) -> str:
        return re.sub(r"\s+", " ", (s or "").lower()).strip()
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    # A failed capture only has the notification text, the first ~280 characters,
    # while its re-capture has the whole post. Compare the shorter text against the
    # same length of the longer one, so "the start of the same post" still matches.
    n = min(len(a), len(b))
    if n >= 40:
        a, b = a[:n], b[:n]
    return difflib.SequenceMatcher(None, a, b).ratio()


def find_repost(text: str, posted_at: datetime, recent: list[dict],
                window_minutes: int, threshold: float) -> dict | None:
    """The earlier post this one repeats, if any.

    `recent` rows carry channel_msg_id, posted_at and text. The trader deletes a
    post and reposts a corrected copy minutes later; acting on both would double a
    trade. Only an EARLIER post inside the window counts.
    """
    best, best_score = None, 0.0
    for r in recent:
        age = (posted_at - r["posted_at"]).total_seconds()
        if age < 0 or age > window_minutes * 60:
            continue
        score = similarity(text, r["text"])
        if score >= threshold and score > best_score:
            best, best_score = r, score
    if best is None:
        return None
    return {**best, "score": round(best_score, 3)}


_ENTRY_ACTIONS = ("OPEN", "FLIP", "ADD")


def find_same_call(rec: dict, recent: list[dict], window_hours: float,
                   price_tolerance: float) -> dict | None:
    """An earlier entry that was taken and that this post merely repeats, if any.

    The model sometimes re-reads an entry he already announced (shown again on a
    chart, or in a quoted post) as a new one. Independent of wording: the same
    entry action, the same direction, at the same price, within the window.
    """
    # Only a new entry is checked. An ADD names the ORIGINAL entry price as often as
    # its own, so a real scale-in would look like a repeat.
    if rec.get("action_type") not in ("OPEN", "FLIP") or not rec.get("direction"):
        return None
    ref = rec.get("reference_price")
    if not ref:
        return None
    for r in sorted(recent, key=lambda x: x["posted_at"], reverse=True):
        # Only an entry that was actually TAKEN blocks: one skipped by a gate (stale
        # price, too old) left nothing to repeat.
        if not r.get("acted") or r.get("action_type") not in _ENTRY_ACTIONS:
            continue
        age = (rec["posted_at"] - r["posted_at"]).total_seconds()
        if age < 0 or age > window_hours * 3600:
            continue
        if r.get("direction") != rec["direction"] or not r.get("reference_price"):
            continue
        if abs(float(r["reference_price"]) - float(ref)) <= float(ref) * price_tolerance:
            return r
    return None


class XBridge:
    """Thin client for the bridge's read-only API."""

    def __init__(self, base_url: str | None = None, token: str | None = None):
        self._client = httpx.AsyncClient(
            base_url=(base_url or settings.xbridge_url).rstrip("/"),
            headers={"Authorization": f"Bearer {token if token is not None else settings.xbridge_token}"},
            timeout=settings.xbridge_timeout_seconds,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def list_posts(self, since: str | None = None) -> list[dict]:
        r = await self._client.get("/posts", params={"since": since} if since else None)
        r.raise_for_status()
        return r.json()

    async def get(self, folder_id: str, name: str) -> bytes:
        r = await self._client.get(f"/posts/{folder_id}/{name}")
        r.raise_for_status()
        return r.content

    async def to_record(self, post: dict) -> dict:
        """Build the record for one listed post folder (see list_posts)."""
        folder, files = post_name(post), set(post.get("files") or [])
        meta = parse_folder(folder)

        notif = {}
        if "notification.json" in files:
            notif = json.loads(await self.get(folder, "notification.json"))
        notif_text = (notif.get("big") or notif.get("text") or "").strip()

        if "post.txt" in files:
            ocr = (await self.get(folder, "post.txt")).decode("utf-8", "replace")
        else:
            # Capture failed part-way: use whatever per-screenshot OCR exists.
            parts = [(await self.get(folder, n)).decode("utf-8", "replace")
                     for n in sorted(f for f in files if re.fullmatch(r"shot-\d+\.txt", f))]
            ocr = "\n".join(parts)

        images: list[tuple[bytes, str]] = []
        for name in sorted(f for f in files if re.fullmatch(r"shot-\d+\.png", f)):
            if len(images) >= settings.xbridge_max_images:
                break
            data = await self.get(folder, name)
            if len(data) > settings.image_max_bytes:
                log.warning("xbridge %s/%s is %d bytes, over the image limit — skipped",
                            folder, name, len(data))
                continue
            images.append((data, "image/png"))

        when = notif.get("when")
        if when:
            posted_at = datetime.fromtimestamp(int(when) / 1000, tz=timezone.utc)
        else:
            posted_at = meta["folder_time"].astimezone(timezone.utc)

        sha = hashlib.sha256(b"".join(d for d, _ in images)).hexdigest() if images else None
        return {
            "channel_msg_id": meta["key_id"],
            "posted_at":      posted_at,
            "raw_text":       clean_ocr(ocr),
            "preview_text":   notif_text,
            "x_url":          f"xbridge:{folder}",
            "images":         images,
            "image_bytes":    images[0][0] if images else None,
            "has_image":      bool(images),
            "image_sha":      sha,
            "merged_msg_ids": [meta["key_id"]],
            "capture_complete": capture_status(post) == "captured",
            "capture_status": capture_status(post),
            "notif_id":       meta["notif_id"],
            "folder":         folder,
        }


def post_name(post: dict) -> str:
    return post.get("name") or post["id"]


def capture_status(post: dict) -> str | None:
    """The bridge's verdict from done.json: "captured" (screenshots + OCR),
    "not_found" (only the notification text), "superseded" (a "-rerun" folder
    replaces this one), or None while the capture is still running."""
    done = post.get("done")
    if not done:
        return None
    return done.get("status") or "captured"


def ready(post: dict) -> bool:
    """Whether a folder is finished and should be judged. The bridge writes
    done.json last; a superseded folder is never judged, its rerun is."""
    return capture_status(post) not in (None, "superseded")


def finished(post: dict) -> bool:
    """Whether nothing more will happen to this folder (judged or skipped for good)."""
    return capture_status(post) is not None
