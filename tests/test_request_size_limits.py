"""公告欄 POST 與審核清單上傳：超過上限要回 413，而且不先整包讀進記憶體。"""
import server
from starlette.testclient import TestClient

client = TestClient(server.app)


def test_login_rejects_huge_body_by_content_length():
    r = client.post("/board/login", content=b"u=a&p=" + b"x" * (server.BOARD_BODY_MAX + 10),
                    headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 413


def test_login_rejects_huge_chunked_body():
    def gen():
        for _ in range(40):
            yield b"x" * 65536  # 共 2.5MB，沒有 Content-Length

    r = client.post("/board/login", content=gen(), headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 413


def test_login_still_works_after_body_is_pre_read():
    server._login_fails.clear()
    r = client.post("/board/login", data={"u": "tester", "p": "wrong-password"}, follow_redirects=False)
    assert r.status_code == 401
    server._login_fails.clear()
    r = client.post("/board/login", data={"u": "tester", "p": "test-board-password-123"}, follow_redirects=False)
    assert r.status_code == 303 and server.COOKIE in r.cookies


def test_review_upload_rejects_huge_body():
    tok = "test-token-claude-0123456789abcdef0123456789"

    def gen():
        for _ in range(140):
            yield b"x" * 65536  # 約 9MB

    r = client.post("/board/api/review/upload", content=gen(), headers={"authorization": "Bearer " + tok})
    assert r.status_code == 413


def test_embedding_cache_is_bounded(monkeypatch):
    calls = []

    class Resp:
        def __init__(self, n):
            self.n = n

        def raise_for_status(self):
            pass

        def json(self):
            return {"data": [{"embedding": [0.0]} for _ in range(self.n)]}

    def fake_post(url, json, timeout):
        calls.append(len(json["input"]))
        return Resp(len(json["input"]))

    monkeypatch.setattr(server.httpx, "post", fake_post)
    server._emb_cache.clear()
    for i in range(server.EMB_CACHE_MAX + 50):
        assert server._embed(["desc-a", "desc-b", f"query-{i}"]) == [[0.0]] * 3
    assert len(server._emb_cache) <= server.EMB_CACHE_MAX


def test_unauthenticated_big_post_is_refused_without_reading():
    """沒登入的大 POST：不先收進記憶體，直接回 401（大上限只給登入後）。"""
    r = TestClient(server.app).post("/board/send", content=b"x" * (server.BOARD_BODY_MAX - 10),
                    headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 401


def test_login_body_limit_is_small():
    r = client.post("/board/login", content=b"u=a&p=" + b"x" * (server.LOGIN_BODY_MAX + 10),
                    headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 413


def test_login_throttle_is_per_source():
    """一個來源亂試把自己鎖住，不會連帶鎖住別的來源。"""
    server._login_fails.clear()
    now = server.dt.datetime.now().timestamp()
    server._login_fails.extend((now, "203.0.113.9") for _ in range(server.LOGIN_FAIL_MAX))
    assert server._login_throttled("203.0.113.9")
    assert not server._login_throttled("testclient")
    r = client.post("/board/login", data={"u": "tester", "p": "test-board-password-123"}, follow_redirects=False)
    assert r.status_code == 303
    server._login_fails.clear()


def test_non_utf8_authorization_header_gets_401():
    r = client.get("/skills/manifest.json", headers={"authorization": "Bearer \xff\xfe".encode("latin-1")})
    assert r.status_code == 401
