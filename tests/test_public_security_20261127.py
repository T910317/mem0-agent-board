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


def test_nonce_added_to_every_script_tag_even_split_across_chunks():
    page = [b"<!doctype html><SCRIPT src='/board/api/ui-runtime'></SCRIPT><p>",
            b"<scripts>not a tag</scripts></p><script>var a=1</script><script\n type=module>b()</script>"]
    r = TestClient(_html_app(page)).get("/")
    n = _nonce(r)
    tags = re.findall(r"<script\b[^>]*>", r.text, re.I)
    assert len(tags) == 3 and all(f'nonce="{n}"' in t for t in tags)
    assert "<scripts>not a tag</scripts>" in r.text  # 不是腳本的不動
    assert int(r.headers["content-length"]) == len(r.content)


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
