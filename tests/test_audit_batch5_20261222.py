"""總體檢第 5 批：公告欄網頁寄信的重送防重。頁面逾時不代表沒寄到，同一份內容重送只能有一封。"""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))
sys.path.insert(0, os.path.dirname(__file__))
import conftest  # noqa: E402,F401
import server  # noqa: E402
from op_ledger import OpLedger  # noqa: E402
from store import Mem0Store  # noqa: E402


@pytest.fixture
def db(monkeypatch, tmp_path):
    """真的 Mem0Store 防重流程，只把最底下的讀寫換成記憶體。"""
    rows = []
    s = Mem0Store("http://mem0.invalid", "k")

    def add(uid, agent, text, md):
        rows.append({"id": str(uuid.uuid4()), "user_id": uid, "agent_id": agent, "memory": text,
                     "metadata": dict(md), "created_at": "2026-12-22T00:00:00+00:00"})
        return rows[-1]
    ledger = OpLedger(str(tmp_path / "op.db"))
    monkeypatch.setattr(s, "_ledger", lambda: ledger)
    monkeypatch.setattr(s, "add", add)
    monkeypatch.setattr(s, "list", lambda uid, agent=None, *a, **k: [r for r in rows if not agent or r["agent_id"] == agent])
    monkeypatch.setattr(s, "search", lambda *a, **k: [])
    monkeypatch.setattr(s, "get", lambda i: next((r for r in rows if r["id"] == i), None))
    monkeypatch.setattr(server, "STORE", s)
    monkeypatch.setattr(server, "TOKENS", {"t-claude": "claude", "t-codex": "codex"})
    server._list_invalidate()
    yield rows
    server._list_invalidate()


def mails(rows):
    return [r["metadata"] for r in rows if r["metadata"].get("type") == "message"]


def form(**k):
    return {"to": "codex", "subject": "繼續", "body": "", "needs_action": "yes", "project": "demo", **k}


def test_same_operation_id_sends_once(db):
    op = str(uuid.uuid4())
    a, b = server._board_send(form(operation_id=op)), server._board_send(form(operation_id=op))
    assert server._first_id(a) == server._first_id(b) and len(mails(db)) == 1
    assert mails(db)[0]["from"] == "user" and mails(db)[0]["needs_action"]


def test_new_id_or_no_id_is_a_new_mail(db):
    server._board_send(form(operation_id=str(uuid.uuid4())))
    server._board_send(form(operation_id=str(uuid.uuid4())))
    server._board_send(form())  # 還開著的舊頁面
    assert len(mails(db)) == 3


def test_same_id_other_content_is_refused(db):
    op = str(uuid.uuid4())
    server._board_send(form(operation_id=op))
    with pytest.raises(Exception):
        server._board_send(form(operation_id=op, subject="別件事"))
    with pytest.raises(ValueError):
        server._board_send(form(operation_id="不是編號"))
    assert len(mails(db)) == 1
