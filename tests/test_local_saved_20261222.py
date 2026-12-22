"""額度頁「本地幫你省了幾次雲端請求」：只算成功的，不混進各家提供商。"""
import os
import sys
import tempfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "tests"))
os.environ.setdefault("MEM0_API_KEY", "test")
os.environ.setdefault("MCP_TOKEN_CODEX", "tok-codex-abcdef")
os.environ.setdefault("MONITOR_DIR", tempfile.mkdtemp())
import server  # noqa: E402
import usage  # noqa: E402

NOW = 1797949800.0  # 2026-12-22 22:30 台北


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(usage, "_db", None)
    usage._conn(str(tmp_path / "u.db"))
    monkeypatch.setattr(server, "_usage", usage)
    yield
    usage._db = None


def test_counts_and_hidden_from_providers():
    assert usage.view(NOW)["local_saved"] is None
    usage.tokens_add("localask", 100, 10, now=NOW)
    usage.tokens_add("localask-mini", 1000, 50, requests=89, now=NOW - 86400)
    usage.tokens_add("localask-mini", 1, 1, requests=5, now=NOW - 40 * 86400)
    usage.tokens_add("lmstudio-mini", 7, 7, now=NOW)
    v = usage.view(NOW)
    s = v["local_saved"]
    assert (s["today"], s["days30"], s["total"], s["tokens"]) == (1, 90, 95, 1162)
    assert [p["id"] for p in v["providers"]] == ["lmstudio-mini"]
    o = usage.overview(NOW)
    assert o["local_saved"]["total"] == 95 and [p["id"] for p in o["providers"]] == ["lmstudio-mini"]


def test_local_ask_success_only(monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_URL", "http://x/v1")
    monkeypatch.setattr(server, "TOOL_SERIAL", False)
    res = {"text": "好", "model": "m", "input_tokens": 9, "output_tokens": 1}
    monkeypatch.setattr(server.local_llm, "ask", lambda *a: dict(res))
    assert server.local_ask("摘要", text="內容")["text"] == "好"
    assert usage.view(time.time())["local_saved"]["today"] == 1
    monkeypatch.setattr(server.local_llm, "ask", lambda *a: {**res, "error": "回了空白"})
    server.local_ask("摘要", text="內容")
    assert usage.view(time.time())["local_saved"]["today"] == 1

    def boom(*a, **k):
        raise RuntimeError
    monkeypatch.setattr(server.local_llm, "ask", lambda *a: dict(res))
    monkeypatch.setattr(usage, "tokens_add", boom)
    assert server.local_ask("摘要", text="內容")["text"] == "好"  # 記不進去照樣給結果


def test_agents_cannot_write_server_counter():
    assert "localask-mini" in server.usage_tokens_add("LocalAsk", 1)["error"]
    tok = server.current_agent.set("codex")
    try:
        assert server.usage_tokens_add("localask-mini", 1, requests=2)["ok"]
    finally:
        server.current_agent.reset(tok)
