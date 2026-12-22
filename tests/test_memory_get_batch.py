"""memory_get 混批讀取。用假 Mem0 和假資料庫連線驗請求次數和順序，不啟動服務。"""
import asyncio
from collections import Counter
import json
from unittest.mock import MagicMock

import httpx
import pytest

import server as s
from store import Mem0Store, PgStore


FIRST = "aaaa0001-0000-4000-8000-000000000001"
SECOND = "bbbb0002-0000-4000-8000-000000000002"
OLD = "cccc0003-0000-4000-8000-000000000003"
MISSING = "deadbeef-0000-4000-8000-000000000004"


def note(mid, text):
    return dict(id=mid, memory=text, user_id=s.USER_ID, agent_id="author",
                metadata={"type": "note", "project": "demo"})


def copy_of(mid, *, to="reader", text="舊留言", day="01"):
    return dict(id="dddd0004-0000-4000-8000-0000000000" + day, memory=text,
                user_id=s.MSG_ARCHIVE_UID, created_at="2026-01-" + day, agent_id="author",
                metadata={"orig_id": mid, "type": "message", "to": to,
                          "from": "author", "archived_at": "2026-01-" + day})


class Records:
    def __init__(self):
        self.live = {FIRST: note(FIRST, "甲"), SECOND: note(SECOND, "乙")}
        self.archive = [copy_of(OLD)]
        self.calls = Counter()
        self.fault = {}

    def respond(self, req):
        if req.url.path == "/memories":
            uid = req.url.params["user_id"]
            key = ("list", uid)
            rows = self.archive if uid == s.MSG_ARCHIVE_UID else self.live.values()
            data = {"results": [r for r in rows if r.get("user_id") == uid]}
        elif req.url.path == "/entities":
            key, data = ("entities", ""), []
        elif req.url.path == "/search":
            filters = json.loads(req.content)["filters"]
            key = ("search", filters["user_id"])
            data = {"results": [r for r in self.archive
                                if r["metadata"]["orig_id"] == filters.get("orig_id")]}
        else:
            mid = req.url.path.removeprefix("/memories/")
            key = ("get", mid)
            data = self.live.get(mid)
        self.calls[key] += 1
        if key in self.fault:
            return httpx.Response(self.fault[key], text="測試後端內文")
        return httpx.Response(200, content=json.dumps(data).encode())


@pytest.fixture
def db(monkeypatch):
    records = Records()
    transport = httpx.MockTransport(records.respond)
    monkeypatch.setattr(s, "STORE", Mem0Store(
        http=lambda: httpx.Client(transport=transport, base_url="http://example.invalid")))
    monkeypatch.setattr(s, "LIST_CACHE_S", 0)
    monkeypatch.setenv("RT_MSG_ACL", "on")
    token = s.current_agent.set("reader")
    try:
        yield records
    finally:
        s.current_agent.reset(token)


def test_registered_mcp_tool_keeps_order_and_errors(db):
    ids = f"{FIRST},{MISSING[:8]},{SECOND[:8]}"
    parts = asyncio.run(s._mcp_call_tool_orig("memory_get", {"ids": ids})).content
    rows = [json.loads(part.text) for part in parts]
    assert [r["id"] for r in rows] == [FIRST, MISSING[:8], SECOND]
    assert rows[0]["text"] == "甲" and rows[2]["text"] == "乙"
    assert "找不到" in rows[1]["error"]


def test_mixed_and_repeated(db):
    rows = s.memory_get(f"{SECOND.upper()}，{MISSING[:8]} {FIRST[:8]}、{SECOND},xyz,{OLD[:13]}")
    assert [r["id"] for r in rows] == [SECOND, MISSING[:8], FIRST, "xyz", OLD]
    assert rows[0] == s._fmt(db.live[SECOND]) and rows[2] == s._fmt(db.live[FIRST])
    assert "找不到" in rows[1]["error"] and "格式" in rows[3]["error"]
    assert rows[4]["archived"] == "2026-01-01" and rows[4]["text"] == "舊留言"
    assert db.calls == {("get", SECOND): 1, ("list", s.USER_ID): 1,
                        ("list", s.OPS_UID): 1, ("list", s.MSG_ARCHIVE_UID): 1}


def test_short_misses_share_one_archive_listing(db):
    ids = [f"{i:08x}" for i in range(10)]
    rows = s.memory_get(",".join(ids))
    assert [r["id"] for r in rows] == ids
    assert all("找不到" in r["error"] for r in rows)
    assert db.calls == {("list", uid): 1 for uid in (s.USER_ID, s.OPS_UID, s.MSG_ARCHIVE_UID)}


def test_full_ids_ignore_stale_list_and_never_fetch_lists(db, monkeypatch):
    monkeypatch.setattr(s, "_list_all", lambda: [note(FIRST, "舊值")])
    db.fault["get", OLD] = 404
    rows = s.memory_get(f"{FIRST},{FIRST},{OLD}")
    assert [r["text"] for r in rows] == ["甲", "舊留言"]
    assert db.calls == {("get", FIRST): 1, ("get", OLD): 1, ("search", s.MSG_ARCHIVE_UID): 1}


@pytest.mark.parametrize("uid", [s.USER_ID, s.OPS_UID, s.MSG_ARCHIVE_UID])
def test_failed_list_tried_once_and_full_ids_survive(db, uid):
    db.fault["list", uid] = 503
    rows = s.memory_get(f"{OLD[:8]},{FIRST},{MISSING[:8]},{SECOND}")
    assert [r.get("text") for r in rows] == [None, "甲", None, "乙"]
    assert "暫時" in rows[0]["error"] and rows[0]["error"] == rows[2]["error"]
    assert db.calls["list", uid] == 1


def test_point_failure_is_local_and_safe(db):
    db.fault["get", SECOND] = 503
    rows = s.memory_get(f"{SECOND},{FIRST}")
    assert "暫時" in rows[0]["error"] and "測試後端" not in rows[0]["error"]
    assert rows[1]["text"] == "甲"
    with pytest.raises(s.ShownError, match="暫時"):
        s.memory_get(SECOND)


def test_pg_point_failure_keeps_next_row(monkeypatch):
    pg = PgStore(dsn="fake", embed=lambda texts: [])
    connection = MagicMock()
    monkeypatch.setattr(pg, "_connect", connection)
    monkeypatch.setattr(s, "STORE", pg)
    execute = connection.return_value.__enter__.return_value.execute
    execute.return_value.fetchone.side_effect = [
        TimeoutError(), (SECOND, s.USER_ID, "author", "乙", {"type": "note"}, None, None)]
    failed, good = s.memory_get(f"{FIRST},{SECOND}")
    assert failed["id"] == FIRST and "暫時" in failed["error"]
    assert good["id"] == SECOND and good["text"] == "乙"
    assert [call.args[1] for call in execute.call_args_list] == [(FIRST,), (SECOND,)]


def test_mem0_incomplete_list_keeps_full_ids(db, monkeypatch):
    monkeypatch.setattr(s.STORE, "cap", 2)
    # /entities 沒有分區總數，儲存層不可把剛好滿頁的列表視為完整。
    rows = s.memory_get(f"{FIRST[:8]},{SECOND[:8]},{FIRST},{SECOND}")
    assert all("不完整" in r["error"] for r in rows[:2])
    assert [r["text"] for r in rows[2:]] == ["甲", "乙"]
    assert db.calls["list", s.USER_ID] == db.calls["entities", ""] == 1


def test_old_search_fallback(db, monkeypatch):
    monkeypatch.setattr(s, "_kw_corpus", lambda uid: [])
    monkeypatch.setattr(s, "RERANK_ENABLED", False)
    db.fault["get", FIRST] = 503
    assert s.memory_search(FIRST) == []
    assert s.memory_search("12345678---") == []
    assert db.calls == {("get", FIRST): 1, ("search", s.USER_ID): 2}


def test_bad_record_and_archive_failure_only_affect_matching_ids(db):
    db.live[FIRST]["memory"] = None
    db.fault["search", s.MSG_ARCHIVE_UID] = 503
    rows = s.memory_get(f"{FIRST[:8]},{SECOND[:8]},{OLD},{SECOND}")
    assert [r.get("text") for r in rows] == [None, "乙", None, "乙"]
    assert "暫時" in rows[0]["error"] and "暫時" in rows[2]["error"]


def test_short_ids_keep_first_full_record_in_both_layers(db, monkeypatch):
    current = db.live[FIRST]
    copy = dict(current, user_id=s.OPS_UID)
    monkeypatch.setattr(s.STORE, "list", lambda uid: [current] if uid == s.USER_ID else [copy])
    assert s.memory_get(FIRST[:8]) == [s._fmt(current)]


@pytest.mark.parametrize("width", [8, 36])
def test_hidden_and_expired_live_messages_do_not_fall_back_to_copies(db, width):
    db.live[FIRST].update(user_id=s.OPS_UID, metadata={"type": "message", "from": "author", "to": "other"})
    db.live[SECOND]["expiration_date"] = "2000-01-01"
    db.archive = [copy_of(FIRST), copy_of(SECOND), copy_of(OLD, to="other")]
    rows = s.memory_get(",".join(mid[:width] for mid in [FIRST, SECOND, OLD, MISSING]))
    assert len(rows) == 4 and "找不到" in rows[3]["error"]
    assert all(r["error"] == rows[3]["error"] for r in rows)


def test_hidden_message_does_not_cause_ambiguity(db):
    same = FIRST[:8] + SECOND[8:]
    db.live[same] = dict(note(same, "別封"), user_id=s.OPS_UID,
                         metadata={"type": "message", "to": "other"})
    assert s.memory_get(FIRST[:8]) == [s._fmt(db.live[FIRST])]
    db.live[same]["metadata"]["to"] = "reader"
    assert "多給幾碼" in s.memory_get(FIRST[:8])[0]["error"]


@pytest.mark.parametrize("width", [8, 36])
def test_earliest_visible_archived_copy(db, width):
    later = copy_of(OLD, day="03")
    later["metadata"]["orig_expiration_date"] = "資料待補"
    db.archive = [later, copy_of(OLD, day="02", text="第一份可讀的"), copy_of(OLD, to="other")]
    row, = s.memory_get(OLD[:width])
    assert row["text"] == "第一份可讀的" and row["archived"] == "2026-01-02"


def test_point_requires_expected_layer(db):
    db.live[FIRST]["user_id"] = s.ARCHIVE_UID
    db.live[SECOND].pop("user_id")
    rows = s.memory_get(f"{FIRST},{SECOND},{OLD}")
    assert "找不到" in rows[0]["error"] and "分區" in rows[1]["error"]
    assert rows[2]["text"] == "舊留言"


@pytest.mark.parametrize("bad", ["", "xyz,12345678---", ",".join([FIRST] * 11)])
def test_invalid_input_never_touches_store(db, bad):
    with pytest.raises(ValueError):
        s.memory_get(bad)
    assert not db.calls
