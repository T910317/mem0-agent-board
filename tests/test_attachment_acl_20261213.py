"""留言權限開著時，附件只給讀得到那封留言的人。"""
import os
import pathlib

import pytest

import server

FID = "0123456789abcdef01234567.png"


@pytest.fixture
def setup(monkeypatch, tmp_path):
    (tmp_path / FID).write_bytes(b"\x89PNG\r\n\x1a\n")
    monkeypatch.setattr(server, "UPLOAD_DIR", str(tmp_path))
    msg = {"id": "m1", "agent_id": "claude", "metadata": {"type": "message", "from": "claude", "to": "codex", "attachments": FID}}
    monkeypatch.setattr(server, "_list_all", lambda *a, **k: [msg])
    monkeypatch.setattr(server, "_list_uid", lambda *a, **k: [])
    monkeypatch.setenv("RT_MSG_ACL", "on")


def _as(who):
    return server.current_agent.set(who)


def test_recipient_can_read(setup):
    tok = _as("codex")
    try:
        assert server.attachment_get(FID) is not None
    finally:
        server.current_agent.reset(tok)


def test_outsider_cannot_read(setup):
    tok = _as("hermes")
    try:
        with pytest.raises(ValueError):
            server.attachment_get(FID)
    finally:
        server.current_agent.reset(tok)


def test_acl_off_keeps_old_behaviour(setup, monkeypatch):
    monkeypatch.setenv("RT_MSG_ACL", "off")
    tok = _as("hermes")
    try:
        assert server.attachment_get(FID) is not None
    finally:
        server.current_agent.reset(tok)


def test_files_route_uses_same_acl(setup):
    from starlette.testclient import TestClient
    c = TestClient(server.app)
    out = {"authorization": "Bearer test-token-claude-0123456789abcdef0123456789"}
    assert c.get("/files/" + FID, headers=out).status_code == 200  # claude 是寄件人
    server.TOKENS["test-token-outsider-0123456789abcdef012345"] = "hermes"
    try:
        r = c.get("/files/" + FID, headers={"authorization": "Bearer test-token-outsider-0123456789abcdef012345"})
        assert r.status_code == 404
    finally:
        server.TOKENS.pop("test-token-outsider-0123456789abcdef012345", None)


def test_attachment_get_is_the_registered_tool():
    """@mcp.tool() 要掛在 attachment_get 上；內部的 _attachment_path 帶 who 參數，掛成工具等於讓 AI 冒用別人身分查附件。"""
    import asyncio
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert "attachment_get" in names
    assert not any(n.startswith("_") for n in names)


def _stop_after_attachments(monkeypatch):
    """讓 _send 過了附件檢查就停（後面要連儲存層），用來只測附件那一關。"""
    class Passed(Exception):
        pass

    def stop(*a, **k):
        raise Passed()
    monkeypatch.setattr(server, "_label", stop)
    return Passed


def test_outsider_cannot_reattach_someone_elses_file(setup, monkeypatch):
    """知道附件編號也不能把別人的圖附到自己的信上（再從那封信讀出來）。"""
    _stop_after_attachments(monkeypatch)
    with pytest.raises(ValueError, match="找不到附件"):
        server._send("hermes", "hermes", "x", "y", False, "", "", attachments=FID)


def test_reader_and_user_can_still_attach(setup, monkeypatch):
    passed = _stop_after_attachments(monkeypatch)
    with pytest.raises(passed):  # 收件人讀得到那封信，可以轉附
        server._send("codex", "claude", "x", "y", False, "", "", attachments=FID)
    (pathlib.Path(server.UPLOAD_DIR) / "ffffffffffffffffffffffff.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    with pytest.raises(passed):  # 使用者剛上傳、還沒掛在任何留言上的圖
        server._send("user", "claude", "x", "y", False, "", "", attachments="ffffffffffffffffffffffff.png")


def test_reattach_unrestricted_when_acl_off(setup, monkeypatch):
    monkeypatch.setenv("RT_MSG_ACL", "off")
    passed = _stop_after_attachments(monkeypatch)
    with pytest.raises(passed):
        server._send("hermes", "hermes", "x", "y", False, "", "", attachments=FID)
