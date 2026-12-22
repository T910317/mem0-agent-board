"""走真的 HTTP：2026-07-28 版連線規格要通；腳本來的請求不夾公告、摘要、門牌，AI 用戶端照夾。"""
import json

import pytest
from starlette.testclient import TestClient

import server


@pytest.fixture(scope="module")
def client():
    # 連線管理員一個程序只能啟動一次，所以整個檔案共用一個
    with TestClient(server.app, base_url="http://localhost") as c:
        yield c


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setitem(server.TOKENS, "tok-wire", "claude")
    monkeypatch.setattr(server, "_list_all", lambda *a, **k: [])
    monkeypatch.setattr(server, "_bulletin_rows_nowait", lambda: [
        {"id": "b1", "level": "critical", "title": "停電", "body": "", "expires_at": "", "posted_by": "user"}])
    monkeypatch.setattr(server, "_bulletin_banner", lambda rows: "【公告】停電")
    return "tok-wire"


def _rpc(client, token, method, params, **headers):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream", **headers})
    body = r.text
    if "data:" in body:
        body = [x[5:] for x in body.splitlines() if x.startswith("data:")][-1]
    return r.status_code, json.loads(body)


NEW = "2026-07-28"
META = {"_meta": {"io.modelcontextprotocol/protocolVersion": NEW, "io.modelcontextprotocol/clientCapabilities": {},
                  "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"}}}


@pytest.mark.parametrize("version", ["2025-06-18", "2025-11-25", NEW])
def test_tools_list_on_old_and_new_protocol(client, token, version):
    code, out = _rpc(client, token, "tools/list", META if version == NEW else {},
                     **{"MCP-Protocol-Version": version, "Mcp-Method": "tools/list"})
    assert code == 200 and any(t["name"] == "inbox" for t in out["result"]["tools"])


@pytest.mark.parametrize("ua,flag,banner", [
    ("claude-code/2.1 (node)", None, True), ("Python-urllib/3.12", None, False), ("curl/8.5", None, False),
    ("node", None, True), ("undici", None, True), ("my-gantt", None, False), ("Mozilla/5.0 WindowsPowerShell/5.1", None, False),
    ("curl/8.5", "1", True), ("claude-code/2.1", "0", False)])
def test_scripts_get_plain_result(client, token, monkeypatch, ua, flag, banner):
    monkeypatch.setattr(server, "_door_for", lambda *a: _text("【門牌】有人在動"))
    monkeypatch.setattr(server, "_digest_for", lambda *a: _text("【額度】快用完"))
    monkeypatch.setattr(server, "_SCRIPT_UA_EXTRA", {"my-gantt"})
    headers = {"User-Agent": ua, **({"X-RT-Bulletin": flag} if flag else {})}
    code, out = _rpc(client, token, "tools/call", {"name": "claim_check", "arguments": {}}, **headers)
    texts = "".join(c["text"] for c in out["result"]["content"])
    assert code == 200 and not out["result"].get("isError")
    assert [w in texts for w in ("【公告】", "【額度】", "【門牌】")] == [banner] * 3


async def _text(s):
    return s


def test_unknown_protocol_version_still_classified(client, token):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "1999-01-01", "Mcp-Method": "tools/list"})
    assert r.status_code == 400 and server._monitor.classify_400(r.content) == "協定版本不支援"
