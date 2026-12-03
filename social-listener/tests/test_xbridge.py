from datetime import datetime, timedelta, timezone

from app import xbridge


def test_parse_folder():
    m = xbridge.parse_folder("20261202-213455-1234")
    assert m["key_id"] == 202612022134550 and m["notif_id"] == "1234" and not m["rerun"]
    r = xbridge.parse_folder("20261202-213712-1234-rerun")
    assert r["key_id"] == 202612022137121 and r["notif_id"] == "1234" and r["rerun"]
    assert xbridge.parse_folder("notes") is None


def test_key_fits_bigint():
    assert xbridge.parse_folder("20991231-235959-x-rerun")["key_id"] < 2**63


def test_clean_ocr_drops_screen_noise_keeps_numbers():
    raw = "\n".join([
        "\"AX O© 87 % BS! 21:34",
        "@astronomer zero",
        "Closed longs at 91.2k, flipped short.",
        "",
        "",
        "©®§¤",
        "SL 93,100  TP 88k",
        "Post your reply",
        "21:30 · 02 Dec 26 · 4,512 Views",
    ])
    out = xbridge.clean_ocr(raw)
    assert "87 %" not in out and "Post your reply" not in out and "©" not in out
    assert "Closed longs at 91.2k" in out and "SL 93,100  TP 88k" in out
    assert "21:30 · 02 Dec 26 · 4,512 Views" in out     # the post time line stays
    assert "\n\n\n" not in out


def test_status_bar_mid_post_dropped_but_times_kept():
    raw = 'text one\n"IEX OO 9S 100 % SS} 11:08\nmore text\n12:30 entry here\n"AX O© 100 % BS! 11:08'
    out = xbridge.clean_ocr(raw)
    assert "100 %" not in out and "12:30 entry here" in out and "more text" in out


def test_truncated_notification_matches_full_recapture():
    full = ("$btc FOMC reversal longs So since I anticipate a lot of questions around this "
            "trade, here is the plan in detail with entries and the invalidation level. " * 4)
    assert xbridge.similarity(full[:280], full) > 0.95


def test_find_repost_inside_window_only():
    t0 = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)
    recent = [{"channel_msg_id": 1, "posted_at": t0, "text": "Flipped short here at 91.2k, SL 93.1k"}]
    hit = xbridge.find_repost("Flipped short here at 91.2k, SL 93.0k", t0 + timedelta(minutes=4),
                              recent, 30, 0.85)
    assert hit and hit["channel_msg_id"] == 1
    assert xbridge.find_repost("Flipped short here at 91.2k, SL 93.0k", t0 + timedelta(minutes=45),
                               recent, 30, 0.85) is None
    assert xbridge.find_repost("Taking profit on the long, out fully", t0 + timedelta(minutes=4),
                               recent, 30, 0.85) is None
    # only an EARLIER post can be the original
    assert xbridge.find_repost("Flipped short here at 91.2k, SL 93.1k", t0 - timedelta(minutes=1),
                               recent, 30, 0.85) is None


def test_ready_follows_done_json():
    running = {"name": "20261203-110419-3", "done": None, "files": ["notification.json"]}
    captured = {"name": "a", "done": {"status": "captured"}}
    failed = {"name": "a", "done": {"status": "not_found"}}
    superseded = {"name": "a", "done": {"status": "superseded"}}
    assert not xbridge.ready(running) and not xbridge.finished(running)
    assert xbridge.ready(captured) and xbridge.ready(failed)
    assert not xbridge.ready(superseded) and xbridge.finished(superseded)


def test_folder_time_is_cet():
    t = xbridge.parse_folder("20261203-080808-3")["folder_time"]
    assert t.utcoffset().total_seconds() == 3600


def test_source_tag_follows_source():
    from app.config import Settings
    assert Settings(social_source="x").source_tag == "x:astronomer_zero"
    assert Settings(social_source="telegram").source_tag == "telegram:AstronomerZero"
    assert Settings(social_source="x", source_tag="custom").source_tag == "custom"


def test_same_call_blocks_reannounced_entry():
    t0 = datetime(2026, 12, 3, 10, 4, tzinfo=timezone.utc)
    first = {"channel_msg_id": 1, "posted_at": t0, "is_actionable": True, "acted": True,
             "action_type": "OPEN", "direction": "LONG", "reference_price": 52300}
    again = {"posted_at": t0 + timedelta(minutes=44), "action_type": "OPEN",
             "direction": "LONG", "reference_price": 52300}
    assert xbridge.find_same_call(again, [first], 6, 0.003)["channel_msg_id"] == 1
    # different price, other side, too late, or a non-entry: not the same call
    assert xbridge.find_same_call({**again, "reference_price": 54000}, [first], 6, 0.003) is None
    assert xbridge.find_same_call({**again, "direction": "SHORT"}, [first], 6, 0.003) is None
    assert xbridge.find_same_call({**again, "posted_at": t0 + timedelta(hours=7)}, [first], 6, 0.003) is None
    assert xbridge.find_same_call({**again, "action_type": "TRIM"}, [first], 6, 0.003) is None
    assert xbridge.find_same_call({**again, "action_type": "FLIP"}, [first], 6, 0.003)["channel_msg_id"] == 1
    # an earlier entry that was skipped (stale price, too old) does not block
    assert xbridge.find_same_call(again, [{**first, "acted": False}], 6, 0.003) is None
    # a scale-in is never treated as a repeat
    assert xbridge.find_same_call({**again, "action_type": "ADD"}, [first], 6, 0.003) is None
