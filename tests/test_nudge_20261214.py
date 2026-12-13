"""告示牌／進度卡軟提醒（2026-12-14）：只在回應多 nudge 欄位，不擋；超過 7 天的舊牌子不上公告欄。"""
import datetime as dt
import uuid

import pytest

import server


@pytest.fixture
def db(monkeypatch):
    rows = []

    def add(uid, agent_id, text, md):
        t = dt.datetime.now(dt.timezone.utc).isoformat()
        r = {"id": str(uuid.uuid4()), "user_id": uid, "agent_id": agent_id, "memory": text, "metadata": dict(md),
             "created_at": t, "updated_at": t}
        rows.append(r)
        return r

    monkeypatch.setattr(server, "_list_all", lambda *a, **k: [{**r, "metadata": dict(r["metadata"])} for r in rows])
    monkeypatch.setattr(server, "_st_add", add)
    monkeypatch.setattr(server, "NUDGE_ON", True)
    return rows


def _row(db, type_, project, agent="codex", hours_ago=0, **md):
    t = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours_ago)).isoformat()
    db.append({"id": str(uuid.uuid4()), "user_id": "x", "agent_id": agent, "memory": "[進行中] 做事",
               "metadata": {"type": type_, "project": project, **md}, "created_at": t, "updated_at": t})


def test_progress_message_without_card_or_claim(db):
    n = server._nudge_send("codex", "pk", "PK029 H5 完成，已上線")
    assert len(n) == 2 and "還沒有進度卡" in n[0] and "告示牌" in n[1]


def test_progress_message_with_fresh_card_and_claim(db):
    _row(db, "status", "pk", hours_ago=2)
    _row(db, "claim", "pk", hours_ago=1, target="vm1")
    assert server._nudge_send("codex", "pk", "完成") == []


def test_stale_card_and_non_progress(db):
    _row(db, "status", "pk", hours_ago=30)
    _row(db, "claim", "pk", hours_ago=1, target="vm1")
    assert "30 小時沒更新" in server._nudge_send("codex", "pk", "完成")[0]
    assert server._nudge_send("codex", "pk", "想問一件事") == []
    assert server._nudge_send("codex", "general", "完成") == []


def test_claim_pile_and_receipt(db):
    for i in range(3):
        _row(db, "claim", "pk", agent="hermes", target=f"t{i}")
    n = server._nudge_claim("hermes", "pk", "已讀 PK-GIT-1")
    assert any("3 張" in x for x in n) and any("message_ack" in x for x in n)
    assert server._nudge_claim("codex", "pk", "改 VM219 設定") == []


def test_nudge_off(db, monkeypatch):
    monkeypatch.setattr(server, "NUDGE_ON", False)
    assert server._nudge_send("codex", "pk", "完成") == [] and server._nudge_claim("hermes", "pk", "已讀") == []


def test_message_send_carries_nudge(db):
    tok = server.current_agent.set("codex")
    try:
        out = server.message_send("claude", "PK 完成了", project="pk")
    finally:
        server.current_agent.reset(tok)
    assert out["sent"] and out.get("nudge")


def test_claim_create_carries_nudge(db, monkeypatch):
    monkeypatch.setattr(server, "_claims", lambda t: [])
    monkeypatch.setattr(server, "_add", lambda text, md: server._st_add("u", "hermes", text, md))
    tok = server.current_agent.set("hermes")
    try:
        out = server.claim_create("pk", "pk029-h5", "已讀 PK-GIT-1，開始做 H5")
    finally:
        server.current_agent.reset(tok)
    assert any("message_ack" in x for x in out["nudge"])


def test_old_claims_hidden_from_board(db):
    _row(db, "claim", "pk", hours_ago=24 * 8, target="old")
    _row(db, "claim", "pk", hours_ago=30, target="stale")
    m = [x for x in server._list_all() if x["metadata"]["type"] == "claim"]
    assert server._claim_hidden(m[0]) and not server._claim_hidden(m[1])


def test_feed_hides_old_claims(db):
    _row(db, "claim", "pk", hours_ago=24 * 8, target="old")
    _row(db, "claim", "pk", hours_ago=2, target="new")
    f = server._feed(20)
    assert [c["target"] for c in f["claims"]] == ["new"] and f["claims_hidden"] == 1


def test_block_mode_gates(db, monkeypatch):
    """NUDGE=block：進度卡沒有就不給寄進度；拿牌子當簽收、堆太多不給掛；沒掛牌仍只提醒。"""
    monkeypatch.setattr(server, "NUDGE_BLOCK", True)
    with pytest.raises(ValueError, match="直接擋"):
        server._nudge_gate_send("pk", "完成了")
    server._nudge_gate_send("pk", "想問一件事")  # 不像進度回報：不擋
    _row(db, "status", "pk", hours_ago=1)
    server._nudge_gate_send("pk", "完成了")  # 有新鮮進度卡：放行（沒掛牌不擋）
    with pytest.raises(ValueError, match="message_ack"):
        server._nudge_gate_claim("hermes", "pk", "t9", "已讀 PK-1")
    for i in range(3):
        _row(db, "claim", "pk", agent="hermes", target=f"t{i}")
    with pytest.raises(ValueError, match="3 張"):
        server._nudge_gate_claim("hermes", "pk", "t9", "改設定")
    server._nudge_gate_claim("hermes", "pk", "t0", "改設定")  # 續期自己同一張：放行


def test_block_mode_off_by_default(db):
    assert server.NUDGE_BLOCK is False
    server._nudge_gate_send("pk", "完成了")
    server._nudge_gate_claim("hermes", "pk", "t9", "已讀")


def test_tool_descriptions_are_static():
    """提醒只出現在工具回應，工具說明不隨資料變動（不破壞提示快取前綴）。"""
    import asyncio
    a = asyncio.run(server.mcp.list_tools())
    b = asyncio.run(server.mcp.list_tools())
    assert [(t.name, t.description) for t in a] == [(t.name, t.description) for t in b]
