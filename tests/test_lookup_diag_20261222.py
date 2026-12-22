"""找收件人（session_lookup）、診斷紀錄（diagnostics）、共用連線（http_pool）的行為測試（2026-12-22 補涵蓋）。"""
import asyncio
import json

import httpx
import pytest

import diagnostics as D
import http_pool
import session_lookup as L

ROUTES = {
    "1": {"label": "nav", "title": "總控", "projects": ["*"]},
    "2": {"label": "nas", "title": "NAS 備份（舊）", "projects": ["nas", "backup"], "topics": ["硬碟", "時光機", "快照", "第四個"]},
    "3": {"label": "voice", "title": "語音模型", "projects": ["voice-lab"]},
    "4": {"label": "gone", "title": "硬碟", "projects": ["nas"], "archived": True},
    "5": {"label": "inbox-test-1", "title": "硬碟", "projects": ["nas"]},
    "6": "壞資料",
}
AGENTS = ["claude-laptop", "codex-laptop", "codex-pc"]


def test_terms_and_card_fields():
    assert L.terms("NAS 的硬碟，NAS 壞了 vm219") == ["nas", "vm219", "的硬", "硬碟", "壞了"]
    assert L.terms("寄 給") == [] and L.terms("") == []
    assert L.card_fields("[進行中] 名稱：甲\n做事: Codex PC\n名稱：乙\n別的：x") == {"名稱": "甲", "做事": "Codex PC"}


def test_rank_routes():
    r = L.rank("nas 硬碟誰管", ROUTES, [], AGENTS)
    assert [x["to"] for x in r] == ["claude-laptop:nas"], "封存的、測試用的、壞的都不推薦"
    assert r[0]["score"] == 3.0 + 2.0 + 1.5 + 1.0 and r[0]["projects"] == ["nas", "backup"]
    assert r[0]["why"] == "NAS 備份；負責 nas, backup；管 硬碟、時光機、快照"
    assert L.rank("nas", ROUTES, [], AGENTS, exclude={"claude-laptop:nas"}) == []
    assert L.rank("", ROUTES, [], AGENTS) == [] and L.rank("完全無關", ROUTES, [], AGENTS) == []


@pytest.mark.parametrize("doer,to", [
    ("Codex PC 主做", "codex-pc"), ("Codex", "codex"), ("Claude", "claude-laptop:voice"), ("CC", "claude-laptop:voice"), ("", "claude-laptop:voice")])
def test_rank_cards_follow_doer(doer, to):
    card = {"project": "voice-lab", "text": f"[進行中] 名稱：聲音\n做事：{doer}"}
    r = L.rank("聲音", ROUTES, [card], AGENTS)
    assert r[0]["to"] == to and r[0]["projects"] == ["voice-lab"] and "專案卡「聲音」" in r[0]["why"]


def test_rank_card_two_workers_in_order_and_merge_projects():
    card = {"project": "nas", "text": "名稱：備份機\n做事：Claude 規劃，codex-laptop 動手"}
    r = L.rank("nas 備份機", ROUTES, [card], AGENTS)
    assert {x["to"] for x in r} == {"claude-laptop:nas", "codex-laptop"}
    many = {str(i): {"label": f"s{i}", "title": "同名", "projects": [f"p{i}"]} for i in range(6)}
    assert len(L.rank("同名", many, [], AGENTS, limit=99)) == 3 and len(L.rank("同名", many, [], AGENTS, limit=1)) == 1
    multi = {"a": {"label": "x", "projects": ["nas"]}, "b": {"label": "y", "projects": ["nas"]}}
    out = L.rank("備份機", multi, [card], AGENTS)
    assert "claude-laptop" in [x["to"] for x in out], "兩串都訂同一專案時寄給身分本身，不亂挑一串"


def test_navigator():
    assert L.navigator(ROUTES) == "nav"
    assert L.navigator({"1": {**ROUTES["1"], "archived": True}}) == "" and L.navigator(None) == ""


# ── 診斷紀錄 ──

@pytest.fixture
def rows(monkeypatch):
    out = []
    monkeypatch.setattr(D, "ENABLED", True)
    monkeypatch.setattr(D, "_dropped", 0)
    D.set_sink(out.append)
    yield out
    D.set_sink(None)


def chained(outer, inner):
    outer.__cause__ = inner
    return outer


REQ = httpx.Request("GET", "http://x")


@pytest.mark.parametrize("exc,code", [
    (None, "OK"),
    (chained(RuntimeError("x"), httpx.ReadTimeout("t")), "UPSTREAM_TIMEOUT"),
    (httpx.HTTPStatusError("s", request=REQ, response=httpx.Response(500, request=REQ)), "UPSTREAM_HTTP"),
    (httpx.ConnectError("c"), "UPSTREAM_CONNECT"),
    (type("ValidationError", (Exception,), {})(), "INVALID_ARGUMENT"),
    (ValueError("base_version 不對"), "VERSION_CONFLICT"),
    (ValueError("這不是寫給你的留言"), "SESSION_SCOPE"),
    (ValueError("別的"), "VALUE_ERROR"),
    (asyncio.CancelledError(), "CANCELLED"),
    (RuntimeError("x"), "INTERNAL_EXCEPTION"),
])
def test_error_code(exc, code):
    assert D.error_code(exc) == code


def test_error_code_survives_cycle():
    a, b = RuntimeError("a"), RuntimeError("b")
    a.__cause__, b.__cause__ = b, a
    assert D.error_code(a) == "INTERNAL_EXCEPTION" and D.exception_site(a) == "UNKNOWN"


def test_tool_event_has_timings_but_no_text(rows):
    h = D.begin("memory_search", "QUEUED")
    D.dispatch()
    D.worker_started()
    with D.stage("keyword_ms"):
        pass
    with D.TimedLock(__import__("threading").Lock(), "write_lock_wait_ms"):
        pass
    D.timed("recall_ms")(lambda: 1)()
    D.elapsed("自己編的", 0)
    D.flag("rerank_fallback", "UPSTREAM_TIMEOUT")
    D.flag("rerank_fallback", "祕密內容")
    D.finish(h, ValueError("祕密內容"))
    r, = rows
    assert (r["tool"], r["admission"], r["error_code"], r["rerank_fallback"]) == ("memory_search", "QUEUED", "VALUE_ERROR", "UPSTREAM_TIMEOUT")
    assert {"worker_queue_ms", "keyword_ms", "write_lock_wait_ms", "recall_ms", "total_ms"} <= set(r) and "自己編的" not in r
    assert "祕密內容" not in json.dumps(r, ensure_ascii=False)
    D.finish(D.begin("壞 名字", "X"))
    assert rows[1]["tool"] == "UNKNOWN" and rows[1]["error_code"] == "OK"


def test_exception_site_only_names_server_code():
    ns = {}
    exec(compile("def boom():\n    raise RuntimeError('祕密')", "/祕密路徑/server.py", "exec"), ns)
    with pytest.raises(RuntimeError) as e:
        ns["boom"]()
    assert D.exception_site(e.value) == "server.boom:2"


def test_direct_search_reports_once_when_nested(rows):
    inner = D.direct_search(lambda: 7)
    assert D.direct_search(inner)() == 7 and len(rows) == 1

    @D.direct_search
    def bad():
        raise ValueError("base_version")
    with pytest.raises(ValueError):
        bad()
    assert rows[1]["error_code"] == "VERSION_CONFLICT"


def test_broken_sink_never_breaks_the_tool(rows, monkeypatch):
    def broken(row):
        raise OSError("滿了")
    D.set_sink(broken)
    assert D.direct_search(lambda: 7)() == 7 and D._dropped == 1
    monkeypatch.setattr(D, "ENABLED", False)
    assert D.begin("x", "y") is None and D.finish(None) is None


def http_event(rows, status, body=b"", path="/mcp", ua=b"python-httpx/1", method="POST"):
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": status})
        await send({"type": "http.response.body", "body": body})
    sent = []

    async def send(m):
        sent.append(m)
    asyncio.run(D.wrap_http(app, "/mcp")({"type": "http", "path": path, "method": method, "headers": [(b"user-agent", ua)]}, None, send))
    assert sent[1]["body"] == body, "回應原樣送出"
    return rows.pop() if rows else None


@pytest.mark.parametrize("status,body,reason", [
    (401, b"", "AUTH_REQUIRED"), (403, b"", "AUTH_REJECTED"), (404, b"", "NOT_FOUND"), (406, b"", "ACCEPT_MISMATCH"), (500, b"", "UNKNOWN"),
    (400, b"Parse error", "JSON_PARSE"), (400, b"Missing session ID", "MISSING_SESSION"), (400, b"Unsupported protocol version", "PROTOCOL_VERSION"),
    (400, b"?", "UNKNOWN")])
def test_http_errors_are_classified(rows, status, body, reason):
    r = http_event(rows, status, body)
    assert (r["status"], r["reason"], r["client_family"], r["method"]) == (status, reason, "HTTPX", "POST")


def test_http_ok_and_other_paths_not_logged(rows):
    assert http_event(rows, 200) is None and http_event(rows, 500, path="/board") is None
    r = http_event(rows, 500, ua="祕密瀏覽器".encode(), method="祕密")
    assert (r["client_family"], r["method"]) == ("OTHER", "OTHER")


def test_background_writer(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "ENABLED", True)
    monkeypatch.setenv("MONITOR_DIR", str(tmp_path))
    monkeypatch.setattr(D, "_queue", __import__("queue").Queue(maxsize=512))
    monkeypatch.setattr(D, "_started", False)
    D.finish(D.begin("inbox", "DIRECT"))
    D._queue.join()
    assert json.loads((tmp_path / "search-diagnostics.jsonl").read_text())["tool"] == "inbox"


# ── 共用連線 ──

def test_pool_off_gives_fresh_client_and_on_reuses(monkeypatch):
    p = http_pool.ClientPool()
    monkeypatch.delenv("RT_HTTP_POOL", raising=False)
    with p.client(timeout=1) as a:
        pass
    assert a.is_closed
    monkeypatch.setenv("RT_HTTP_POOL", "1")
    with p.client(timeout=1) as b:
        pass
    with p.client(timeout=1) as c:
        assert c is b and not c.is_closed
        r = httpx.Response(200, headers={"set-cookie": "sid=1; Path=/"}, request=httpx.Request("GET", "http://x/"))
        c.cookies.extract_cookies(r)
        assert len(c.cookies.jar) == 0, "共用連線不能替別人留 cookie"
    p.close()
    assert b.is_closed
    p.close()
