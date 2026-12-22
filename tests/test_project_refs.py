"""專案單號的公開工具回歸，只用合成資料、本機暫存索引和行程內的公告欄。"""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import httpx
import pytest

import project_refs
import server as rt


NOW = "2026-01-02T03:04:05Z"
ONE = "abcdef12-1234-4321-8123-123456789001"
TWO = "abcdef23-1234-4321-8123-123456789002"
THREE = "abcdef34-1234-4321-8123-123456789003"


class Records:
    def __init__(self):
        self.rows = {}
        self.keys = {}
        self.calls = []
        self.ids = iter([ONE, TWO, THREE])
        self.raw = False

    def add(self, uid, agent, text, metadata):
        mid = next(self.ids)
        row = dict(id=mid, user_id=uid, agent_id=agent, memory=text, metadata=dict(metadata),
                   created_at=NOW, updated_at=NOW)
        self.rows[mid] = row
        if self.raw:
            result = {k: row[k] for k in ("id", "user_id", "agent_id", "memory", "metadata")}
            result["raw"] = {"results": [{"event": "ADD", "id": mid, "memory": text, "extra": 1}]}
            return result
        return deepcopy(row)

    def add_once(self, uid, agent, text, metadata, key, fingerprint):
        if key in self.keys:
            return self.keys[key], False
        self.keys[key] = self.add(uid, agent, text, metadata)
        return self.keys[key], True

    def get(self, mid):
        return deepcopy(self.rows.get(mid))

    def list(self, uid):
        return [deepcopy(v) for v in self.rows.values() if v["user_id"] == uid]

    def update(self, mid, text, metadata):
        self.rows[mid].update(memory=text, metadata=dict(metadata))

    def delete(self, mid):
        self.rows.pop(mid)

    def search(self, uid, query, filters, *args, **kwargs):
        self.calls.append((uid, query))
        return []


@pytest.fixture
def records(tmp_path, monkeypatch):
    store = Records()
    monkeypatch.setattr(rt, "STORE", store)
    monkeypatch.setattr(rt, "WRITES", None)
    monkeypatch.setattr(rt, "LIST_CACHE_S", 0)
    monkeypatch.setattr(rt, "RERANK_ENABLED", False)
    monkeypatch.setattr(rt, "_refs", None)
    monkeypatch.setattr(rt, "_routes", lambda: {})
    monkeypatch.setenv("RT_MSG_ACL", "on")
    monkeypatch.setenv("RT_REF_INDEX_PATH", str(tmp_path / "refs.db"))
    (tmp_path / "refs.db.allow-init").touch()
    rt._start_refs()
    assert rt._refs
    token = rt.current_agent.set("claude")
    try:
        yield store
    finally:
        if rt._refs:
            rt._refs.close()
        rt.current_agent.reset(token)


def note(project="alpha", operation_id=""):
    return rt.memory_add("note", project, "測試內容", operation_id=operation_id)


def message():
    return rt.message_send("codex", "測試標題", "測試內容", project="alpha", ref="附件說明")


@pytest.mark.parametrize("raw", [False, True])
def test_new_read_legacy_and_retry(records, raw):
    records.raw = raw
    first = note(operation_id=ONE)
    result = first["result"]["results"][0]
    assert result["id"] == ONE
    assert result["ref"] == first["readback"]["record"]["ref"] == "alpha#abcdef"
    if raw:
        assert result["extra"] == 1
    assert note(operation_id=ONE)["result"]["results"][0]["ref"] == "alpha#abcdef"
    assert len(records.rows) == 1
    assert rt.memory_list()["items"][0]["ref"] == "alpha#abcdef"
    assert rt.memory_get("ALPHA~ABCDEF")[0]["resolved_ref"] == "alpha#abcdef"
    assert rt.memory_get("abcdef12-12")[0]["id"] == ONE
    assert rt.memory_get(ONE)[0]["id"] == ONE
    assert rt.memory_get("abcdef12")[0]["id"] == ONE
    assert rt.memory_search("alpha#abcdef")[0]["id"] == ONE
    assert rt.memory_search("alpha#abcdef", project="beta") == []
    assert rt.memory_search("alpha#abcdef", type="message") == []
    assert rt.memory_search("alpha#abcdef", agent="codex") == []
    assert not records.calls
    rt.memory_search("issue#123456")
    assert records.calls == [(rt.USER_ID, "issue#123456")]


def test_collision_order_and_deleted_reservation(records, tmp_path):
    note()
    rt.memory_delete(ONE, "已結束", rt.memory_get(ONE)[0]["version"])
    rt._refs.close()
    rt._start_refs()
    assert not (tmp_path / "refs.db.allow-init").exists()
    # memory_delete 的內部歷史副本佔用 TWO，但不發單號。
    assert note()["result"]["results"][0]["ref"] == "alpha#abcdef3"
    assert rt.memory_get("alpha#abcdef")[0]["error"] == rt.memory_get("alpha#123456")[0]["error"]
    assert [r["id"] for r in rt.refs("alpha")] == [THREE]


def test_exact_prefix_binding_only(records):
    records.ids = iter([ONE, ONE[:-1] + "2", THREE])
    note()
    second = note()["result"]["results"][0]
    assert second["ref"] == "alpha#" + second["id"].replace("-", "")
    assert "error" in rt.memory_get("abcdef12")[0]
    assert "error" in rt.memory_get("alpha#abcdef1")[0]
    assert note("beta")["result"]["results"][0]["ref"] == "beta#abcdef"
    assert rt.memory_get("beta#abcdef")[0]["id"] == THREE
    assert [r["id"] for r in rt.refs("alpha", limit=1, offset=1)] == [second["id"]]


def test_status_and_mixed_batch(records):
    note()
    status = rt.project_set_status("alpha", "第一版")
    assert status["readback"]["record"]["ref"] == "alpha#abcdef2"
    rt.project_set_status("alpha", "第二版", base_version=status["version"])
    rows = rt.memory_get("alpha#abcdef2,abcdef12,alpha#123456,ALPHA#ABCDEF2")
    assert [row["id"] for row in rows] == [TWO, ONE, "alpha#123456"]
    assert "第二版" in rows[0]["text"] and "error" in rows[-1]
    with pytest.raises(ValueError):
        rt.memory_get("alpha#abcdef " * 11)


def test_message_preserves_ref_and_visibility(records):
    assert message()["result"]["results"][0]["display_ref"] == "alpha#abcdef"
    rt.current_agent.set("codex")
    item, = rt.inbox()
    assert item["ref"] == "附件說明" and item["display_ref"] == "alpha#abcdef"
    assert rt.memory_get("alpha#abcdef")[0]["id"] == ONE
    assert rt.memory_search("alpha#abcdef", archived=True) == []
    assert rt.memory_search("alpha#abcdef") == []
    assert rt.memory_search("alpha#abcdef", messages=True)[0]["id"] == ONE
    rt.current_agent.set("observer")
    assert rt.memory_get("alpha#abcdef")[0]["error"] == rt.memory_get("alpha#000000")[0]["error"]
    assert rt.refs("alpha") == []
    assert rt.memory_search("alpha#abcdef", messages=True) == []


def test_short_input_never_writes(records):
    message()
    before = deepcopy(records.rows)
    for code in ("alpha#abcdef", "alpha~abcdef", "abcdef12"):
        with pytest.raises(ValueError):
            rt.message_close(code, "完成")
        with pytest.raises(ValueError):
            rt.message_send("codex", "回覆", reply_to=" " + code + " ")
        with pytest.raises(ValueError):
            rt.message_send("codex", "取代", closes=code)
        with pytest.raises(ValueError):
            rt.message_recall(code, "撤回")
        with pytest.raises(ValueError):
            rt.message_vote(code, 1)
        with pytest.raises(ValueError):
            rt.memory_update(code, "更新", "版本")
        with pytest.raises(ValueError):
            rt.memory_delete(code, "理由", "版本")
        rt.current_agent.set("codex")
        with pytest.raises(ValueError):
            rt.message_ack(code)
        rt.current_agent.set("claude")
    assert records.rows == before
    rt.message_send("codex", "回覆", reply_to=ONE)
    assert records.rows[TWO]["metadata"]["reply_to"] == ONE


def test_archive_uses_same_copy_and_utc_across_reads(records):
    message()
    original = records.rows.pop(ONE)
    for i in range(12):
        cid = f"00000000-0000-4000-8000-{i:012}"
        md = dict(original["metadata"], orig_id=ONE, orig_created=NOW if i >= 10 else "2025-01-01T00:00Z",
                  archived_at="2026-01-03", to="codex" if i == 10 else "observer")
        row = dict(original, id=cid, user_id=rt.MSG_ARCHIVE_UID, metadata=md, memory=f"副本 {i}",
                   created_at="2026-01-03T09:00:00+08:00" if i == 11 else "2026-01-03T02:00:00Z")
        records.rows[cid] = row
    rt.current_agent.set("codex")
    assert rt.refs("alpha") == []
    assert "error" in rt.memory_get("alpha#abcdef")[0]
    rt.current_agent.set("observer")
    assert rt.refs("alpha")[0]["id"] == ONE
    result = rt.memory_get("alpha#abcdef")[0]
    assert result["text"] == "副本 11" and result["archived"] == "2026-01-03"
    assert rt.memory_search("alpha#abcdef", archived=True)[0]["id"] == ONE
    assert rt.memory_search("alpha#abcdef", messages=True) == []


def test_disabled_recovery_is_explicit(records, tmp_path):
    note()
    rt._refs.close()
    (tmp_path / "refs.db").rename(tmp_path / "backup.db")
    rt._start_refs()
    assert rt._refs is None and not (tmp_path / "refs.db").exists()
    assert "ref" not in note()["result"]["results"][0]
    assert rt.memory_get(ONE)[0]["id"] == ONE
    with pytest.raises(rt.ShownError, match="尚未就緒"):
        rt.memory_get("alpha#abcdef")
    assert rt.memory_get("alpha#abcdef,abcdef12")[1]["id"] == ONE
    rt.memory_search("alpha#abcdef")
    assert records.calls == [(rt.USER_ID, "alpha#abcdef")]


def test_concurrent_independent_connections_are_stable(records, tmp_path):
    peer = project_refs.Registry(tmp_path / "refs.db")
    rows = [dict(id=mid, created_at=NOW, metadata={"type": "note", "project": "alpha"}) for mid in (ONE, TWO)]
    try:
        with ThreadPoolExecutor(2) as pool:
            a, b = [task.result() for task in [pool.submit(rt._refs.issue, rows[0]), pool.submit(peer.issue, rows[1])]]
        assert sorted(map(len, (a.code, b.code))) == [6, 7]
        assert rt._refs.issue(rows[1]) == b and peer.issue(rows[0]) == a
    finally:
        peer.close()


def test_board_read_only_page(records, monkeypatch):
    link = note()["result"]["results"][0]["board_url"]
    assert link == "/board/r/alpha/abcdef"

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=rt.AuthMiddleware(None)),
                                     base_url="http://localhost") as client:
            assert (await client.get(link)).status_code == 401
            # 模擬公告欄已驗過的測試使用者，不用帳號或密碼。
            monkeypatch.setattr(rt, "_cookie_ok", lambda request: True)
            page = await client.get(link)
            assert page.status_code == 200 and "測試內容" in page.text and ONE in page.text
            assert "<script" not in page.text and "content-security-policy" in page.headers
            assert (await client.get("/board/r/beta/abcdef")).status_code == 404

    asyncio.run(check())


def test_registered_mcp_tool_with_old_and_new_numbers(records):
    note()
    note()
    ids = "alpha~abcdef,abcdef23,錯字,alpha#000000"
    parts = asyncio.run(rt._mcp_call_tool_orig("memory_get", {"ids": ids})).content
    rows = [json.loads(part.text) for part in parts]
    assert [r["id"] for r in rows] == [ONE, TWO, "錯字", "alpha#000000"]
    assert rows[0]["ref"] == "alpha#abcdef" and rows[1]["ref"] == "alpha#abcdef2"
    assert "error" in rows[2] and "error" in rows[3]


def test_missing_evidence_does_not_issue_or_rewrite(records, monkeypatch):
    records.raw = True
    monkeypatch.setattr(records, "get", lambda mid: None)
    response = note()
    assert response["result"]["results"][0]["id"] == ONE
    assert "ref" not in response["result"]["results"][0]
    assert len(records.rows) == 1 and rt.refs("alpha") == []


@pytest.mark.parametrize("change", [
    {"created_at": "2026-01-03T00:00Z"}, {"expiration_date": "2000-01-01T01:00Z"},
    {"expiration_date": "未知"}, {"user_id": "other"},
    {"metadata": {"project": "beta", "type": "note"}},
])
def test_original_must_still_match(records, change):
    note()
    records.rows[ONE].update(change)
    assert "error" in rt.memory_get("alpha#abcdef")[0] and rt.refs("alpha") == []


def test_no_implicit_initialization_or_token_reuse(tmp_path):
    path = tmp_path / "fresh.db"
    with pytest.raises(FileNotFoundError):
        project_refs.Registry(path)
    assert not path.exists()
    (tmp_path / "fresh.db.allow-init").touch()
    project_refs.Registry(path).close()
    marker = tmp_path / "fresh.db.initialized"
    marker.write_text("mismatch", encoding="ascii")
    with pytest.raises(ValueError, match="不符"):
        project_refs.Registry(path)


def test_parse_only_exact_ascii_ref():
    for value in ("Kilo#123456", "local_demo#123456", "foo #abcdef", "alpha#abcdef suffix",
                  "alpha#12345", "alpha~" + "a" * 33, "alpha＃abcdef", "alpha#abcdef!"):
        assert project_refs.parse(value) is None
