"""公開版五項安全修補（2026-11-27，審查 v2.1.1 安全篇）：
1. /health 不帶權杖只說活著沒，不列身分、儲存層、快取數字
2. 登入後所有 POST 都要帶跟自己一樣的 Origin
3. 沒預期的錯誤不把原文給網頁看
4. 網頁的腳本要帶這次回應發的通行碼（CSP nonce）
5. 防嵌入改成只准同站（SAMEORIGIN／frame-ancestors 'self'）
"""
import glob
import os
import re

import pytest
import server
from starlette.testclient import TestClient

client = TestClient(server.app)
AUTH = ("tester", "test-board-password-123")
TOKEN = "test-token-claude-0123456789abcdef0123456789"
ORIGIN = "http://testserver"


# ── 1. /health ──
def test_health_without_token_hides_identities(monkeypatch):
    monkeypatch.setattr(server.STORE, "ping", lambda: True)
    body = client.get("/health").json()
    assert body["ok"] is True and "store_ok" in body
    for k in ("agents", "store", "list_cache", "tool_threads", "store_note"):
        assert k not in body


def test_health_with_bad_token_hides_identities(monkeypatch):
    monkeypatch.setattr(server.STORE, "ping", lambda: True)
    body = client.get("/health", headers={"Authorization": "Bearer nope"}).json()
    assert "agents" not in body and "store" not in body


def test_health_with_token_shows_details(monkeypatch):
    monkeypatch.setattr(server.STORE, "ping", lambda: True)
    body = client.get("/health", headers={"Authorization": "Bearer " + TOKEN}).json()
    assert body["agents"] == sorted(set(server.TOKENS.values()))
    assert "store" in body and "list_cache" in body and "tool_threads" in body


# ── 2. Origin ──
@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "BOARD_REV_CHECK", False)
    monkeypatch.setattr(server, "_send", lambda *a, **k: calls.append(a) or {"id": "x"})
    return calls


@pytest.mark.parametrize("headers", [
    {},                                              # 沒帶 Origin（別站表單、舊瀏覽器）
    {"origin": "http://evil.example"},               # 別站
    {"origin": "null"},                              # 沙盒框架、檔案頁
    {"origin": "http://testserver.evil.example"},    # 前綴相同的別站
    {"origin": "ftp://testserver"},                  # 怪協定
    {"origin": "http://testserver", "x-forwarded-proto": "https"},  # 走 HTTPS 代理卻帶 http 的 Origin
])
def test_authenticated_post_needs_same_origin(sent, headers):
    r = client.post("/board/send", data={"to": "all", "subject": "hi"}, auth=AUTH, headers=headers,
                    follow_redirects=False)
    assert r.status_code == 403
    assert sent == []


@pytest.mark.parametrize("headers", [
    {"origin": ORIGIN},
    {"origin": "HTTP://TestServer"},
    {"origin": "https://testserver", "x-forwarded-proto": "https"},
])
def test_authenticated_post_with_same_origin_passes(sent, headers):
    r = client.post("/board/send", data={"to": "all", "subject": "hi"}, auth=AUTH, headers=headers,
                    follow_redirects=False)
    assert r.status_code == 303
    assert len(sent) == 1


def test_unauthenticated_post_still_401_not_403(sent):
    r = client.post("/board/send", data={"to": "all", "subject": "hi"}, headers={"origin": "http://evil.example"})
    assert r.status_code == 401  # 沒登入的先擋在登入那關，不透露 Origin 規則


def test_login_from_other_site_is_rejected():
    server._login_fails.clear()
    r = client.post("/board/login", data={"u": "tester", "p": AUTH[1]}, headers={"origin": "http://evil.example"},
                    follow_redirects=False)
    assert r.status_code == 403 and server.COOKIE not in r.cookies


def test_login_without_origin_and_same_origin_still_work():
    server._login_fails.clear()
    r = client.post("/board/login", data={"u": "tester", "p": AUTH[1]}, follow_redirects=False)
    assert r.status_code == 303
    r = client.post("/board/login", data={"u": "tester", "p": AUTH[1]}, headers={"origin": ORIGIN},
                    follow_redirects=False)
    assert r.status_code == 303


# ── 3. 錯誤原文 ──
SECRET = "postgresql://rt:hunter2-secret@10.0.0.9:5432/rt"


def _boom_unexpected(*a, **k):
    raise RuntimeError("連不上 " + SECRET)


def _boom_store_keyerror(*a, **k):
    raise KeyError(SECRET)


@pytest.mark.parametrize("boom", [_boom_unexpected, _boom_store_keyerror])
@pytest.mark.parametrize("accept", ["application/json", "text/html"])
def test_unexpected_error_is_not_echoed(monkeypatch, capsys, boom, accept):
    monkeypatch.setattr(server, "_memory_html", boom)
    r = client.get("/board/api/memory-data", auth=AUTH, headers={"accept": accept})
    assert r.status_code == 400
    assert "hunter2" not in r.text and "10.0.0.9" not in r.text
    assert "出錯了，請看伺服器紀錄" in r.text
    assert "hunter2" in capsys.readouterr().out  # 細節有進伺服器紀錄


@pytest.mark.parametrize("exc", [ValueError("找不到這一則留言"), LookupError("專案 x 還沒有進度卡"),
                                 server.ShownError("寫完讀回對不上，請重新整理再試")])
def test_expected_error_message_still_shown(monkeypatch, exc):
    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(server, "_memory_html", boom)
    r = client.get("/board/api/memory-data", auth=AUTH, headers={"accept": "application/json"})
    assert r.status_code == 400 and r.json()["error"] == str(exc)


def test_shown_error_is_still_a_runtime_error():
    assert issubclass(server.ShownError, RuntimeError)  # 原本接 RuntimeError 的地方照樣接得到


# ── 4. CSP 通行碼 ──
def _nonce(r):
    csp = r.headers["content-security-policy"]
    m = re.search(r"script-src 'nonce-([A-Za-z0-9_-]+)' 'self'", csp)
    assert m, csp
    for part in ("object-src 'none'", "base-uri 'none'", "frame-ancestors 'self'"):
        assert part in csp
    return m.group(1)


def test_html_login_page_gets_nonce_csp():
    r = TestClient(server.app).get("/board")  # 登入頁（乾淨的瀏覽器，沒帶登入）
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    n = _nonce(r)
    assert all(f'nonce="{n}"' in t for t in re.findall(r"<script\b[^>]*>", r.text, re.I))
    assert int(r.headers["content-length"]) == len(r.content)


def _html_app(chunks, ctype=b"text/html; charset=utf-8"):
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", ctype), (b"content-length", str(sum(map(len, chunks))).encode())]})
        for i, c in enumerate(chunks):
            await send({"type": "http.response.body", "body": c, "more_body": i < len(chunks) - 1})

    async def wrapped(scope, receive, send):
        return await app(scope, receive, server._with_security_headers(send))
    return wrapped


def test_output_layer_does_not_bless_script_tags_in_the_body():
    """輸出層只發標頭：內文裡的 <script>（可能是別人塞進來的）不能被伺服器蓋上通行碼。"""
    page = [b"<!doctype html><SCRIPT src='/board/api/ui-runtime'></SCRIPT><p>",
            b"<scripts>not a tag</scripts></p><script>var a=1</script><script\n type=module>b()</script>"]
    r = TestClient(_html_app(page)).get("/")
    n = _nonce(r)
    assert r.content == b"".join(page) and n not in r.text  # 內文一個字都沒動
    assert int(r.headers["content-length"]) == len(r.content)


def test_trusted_scripts_stamps_only_what_it_is_given():
    token = server._csp_nonce.set("N0nce")
    try:
        out = server._trusted_scripts("<SCRIPT src=a></SCRIPT><scripts>x</scripts><script>1</script><script\n type=module>")
    finally:
        server._csp_nonce.reset(token)
    assert out == ('<SCRIPT nonce="N0nce" src=a></SCRIPT><scripts>x</scripts><script nonce="N0nce">1</script>'
                   '<script nonce="N0nce"\n type=module>')
    assert server._trusted_scripts("<script>1</script>") == "<script>1</script>"  # 不在請求裡：不蓋


def _injected(monkeypatch):
    """模擬「跳脫漏掉」：留言和記憶的內文原樣（含 <script>）進到頁面。"""
    evil = '<script id="evil">alert(1)</script>'
    m = {"id": "00000000-0000-0000-0000-000000000000", "memory": "x", "agent_id": "claude", "created_at": "2026-01-01T00:00:00Z",
         "updated_at": "2026-01-01T00:00:00Z", "metadata": {"type": "message", "from": "claude", "to": "codex", "subject": "s", "body": "b"}}
    monkeypatch.setattr(server, "_list_all", lambda: [dict(m)])
    monkeypatch.setattr(server, "_rich", lambda s: evil)
    return evil


@pytest.mark.parametrize("url", ["/board/legacy", "/board/memory"])
def test_injected_script_gets_no_nonce_on_server_built_pages(monkeypatch, url):
    evil = _injected(monkeypatch)
    r = client.get(url, auth=AUTH)
    n = _nonce(r)
    tags = re.findall(r"<script\b[^>]*>", r.text, re.I)
    assert evil in r.text                                      # 真的漏進頁面了
    assert {t for t in tags if "nonce" not in t} == {'<script id="evil">'}  # 只有它沒有通行碼
    assert len(tags) >= 3 and all(f'nonce="{n}"' in t for t in tags if "evil" not in t)  # 自己的腳本都有


def test_injected_script_gets_no_nonce_on_template_pages(monkeypatch):
    evil = _injected(monkeypatch)
    os.makedirs(os.path.join(server.UI_DIR, "stable"), exist_ok=True)
    path = os.path.join(server.UI_DIR, "stable", "memory.html")
    with open(path, "w", encoding="utf-8") as g:  # 舊版範本也一樣：檔案裡不用先放任何記號
        g.write('<!doctype html><html><head><meta charset="utf-8"><script src="/board/api/ui-runtime"></script></head>'
                '<body>@@CHIPS@@@@AGENTS@@@@PROJECTS@@<div>@@ROWS@@</div>@@TOTAL@@<script>go()</script></body></html>')
    try:
        r = client.get("/board/memory", auth=AUTH)
    finally:
        os.unlink(path)
    n = _nonce(r)
    tags = re.findall(r"<script\b[^>]*>", r.text, re.I)
    assert evil in r.text and {t for t in tags if "nonce" not in t} == {'<script id="evil">'}
    assert sum(f'nonce="{n}"' in t for t in tags) == 3  # 守門腳本＋範本的兩個


def test_bulletin_banner_script_gets_no_nonce(monkeypatch):
    """輸出層掛的布告欄橫幅就算出包夾了 <script>，也不會被蓋章。"""
    monkeypatch.setattr(server, "_bulletin_html", lambda rows: b'<script id="evil">alert(1)</script>')
    monkeypatch.setattr(server, "_bulletin_rows_nowait", lambda: [{"x": 1}])
    page = b'<!doctype html><html><head><meta name="board-version" content="1"></head><body><p>hi</p></body></html>'

    async def app(scope, receive, send):
        send = server._with_security_headers(send, "/board/x")
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/html")]})
        await send({"type": "http.response.body", "body": page})
    r = TestClient(app).get("/board/x")
    assert '<body><script id="evil">' in r.text and _nonce(r) not in r.text


def test_oversize_page_still_gets_nonce_csp(monkeypatch):
    monkeypatch.setattr(server, "_HTML_BUFFER_MAX", 10)
    page = [b"<!doctype html><p>", b"x" * 20, b"</p>"]

    async def app(scope, receive, send):
        send = server._with_security_headers(send)
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/html")]})
        for i, c in enumerate(page):
            await send({"type": "http.response.body", "body": c, "more_body": i < len(page) - 1})
    r = TestClient(app).get("/")
    assert r.content == b"".join(page) and _nonce(r)


def test_non_html_body_is_untouched():
    body = [b'{"x":"<script>alert(1)</script>"}']
    r = TestClient(_html_app(body, b"application/json")).get("/")
    assert r.content == body[0] and "script-src" not in r.headers["content-security-policy"]


def test_nonce_changes_every_response():
    fresh = TestClient(server.app)
    assert _nonce(fresh.get("/board")) != _nonce(fresh.get("/board"))


def test_board_ui_page_gets_nonce_on_every_script():
    os.makedirs(os.path.join(server.UI_DIR, "stable"), exist_ok=True)
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ui", "board.html")
    with open(src, encoding="utf-8") as f, open(os.path.join(server.UI_DIR, "stable", "board.html"), "w", encoding="utf-8") as g:
        g.write(f.read())
    r = client.get("/board", auth=AUTH)
    assert r.status_code == 200
    n = _nonce(r)
    tags = re.findall(r"<script\b[^>]*>", r.text, re.I)
    assert len(tags) >= 2 and all(f'nonce="{n}"' in t for t in tags)


def test_json_and_text_get_plain_csp_without_script_src(monkeypatch):
    monkeypatch.setattr(server.STORE, "ping", lambda: True)
    for r in (client.get("/health"), client.get("/mcp")):
        csp = r.headers["content-security-policy"]
        assert "script-src" not in csp and "frame-ancestors 'self'" in csp and "object-src 'none'" in csp


def test_ui_pages_have_no_inline_event_handlers():
    ui = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ui")
    for p in glob.glob(os.path.join(ui, "*.html")):
        with open(p, encoding="utf-8") as f:
            text = f.read()
        assert not re.search(r"<[^>]+\son[a-z]+\s*=", text), p  # 行內事件會被 CSP 擋掉，要改成腳本綁定
        assert "javascript:" not in text, p


# ── 5. 防嵌入 ──
def test_frame_policy_is_same_origin():
    r = TestClient(server.app).get("/board")
    assert r.headers["x-frame-options"] == "SAMEORIGIN"
    assert "frame-ancestors 'self'" in r.headers["content-security-policy"]
    assert "frame-ancestors 'none'" not in r.headers["content-security-policy"]
