"""登入憑證（cookie）伺服器端可撤銷：登出後舊 cookie 立刻失效、改密碼全部作廢、舊格式不收（12/13 資安審查第 4 項）。"""
import datetime as dt
import json
import os

import pytest
import server
from starlette.testclient import TestClient

ORIGIN = {"Origin": "http://testserver"}
LOGIN = {"u": "tester", "p": "test-board-password-123"}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(server, "_login_fails", [])
    server._board_sessions.live = {}


def _login(path="/board/login"):
    c = TestClient(server.app)
    r = c.post(path, data=LOGIN, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303
    return c, r.cookies[server.COOKIE]


def _get(cookie):
    return TestClient(server.app, cookies={server.COOKIE: cookie}).get("/board/api/ui-version")


def test_login_cookie_works_and_carries_a_session_id():
    _, cookie = _login()
    assert len(cookie.split(".")) == 3 and _get(cookie).status_code == 200
    _, other = _login()
    assert other != cookie  # 每次登入一張不同的，才能單獨收回


def test_logout_kills_the_cookie_on_the_server():
    c, cookie = _login("/board/preview/login")
    _, other = _login()
    r = c.post("/board/preview/logout", headers=ORIGIN)
    assert r.status_code == 200
    assert _get(cookie).status_code == 401   # 被抄走的那張也不能用了
    assert _get(other).status_code == 200    # 別台裝置的登入不受影響


def test_validly_signed_cookie_not_on_the_list_is_refused():
    """簽章是對的、也沒到期，但名單上沒有（例如伺服器重啟、沒有地方存名單）：不收。"""
    exp = str(int(dt.datetime.now().timestamp()) + 3600)
    assert _get(f"{exp}.someid.{server._sign(exp + '.someid')}").status_code == 401


def test_old_format_cookie_is_refused():
    exp = str(int(dt.datetime.now().timestamp()) + 3600)
    assert _get(f"{exp}.{server._sign(exp)}").status_code == 401


def test_tampered_or_expired_cookie_is_refused():
    _, cookie = _login()
    exp, sid, sig = cookie.split(".")
    assert _get(f"{int(exp) + 1}.{sid}.{sig}").status_code == 401
    assert _get(f"{exp}.{sid}x.{sig}").status_code == 401
    past = str(int(dt.datetime.now().timestamp()) - 5)
    server._board_sessions.live[server.BoardSessions._key("old")] = int(past)
    assert _get(f"{past}.old.{server._sign(past + '.old')}").status_code == 401


def test_logout_with_forged_cookie_revokes_nothing():
    _, cookie = _login()
    exp, sid, _ = cookie.split(".")
    c = TestClient(server.app, cookies={server.COOKIE: f"{exp}.{sid}.{'0' * 64}"})
    c.post("/board/preview/logout", headers=ORIGIN)
    assert _get(cookie).status_code == 200


def test_basic_auth_still_works():
    assert TestClient(server.app).get("/board/api/ui-version", auth=("tester", "test-board-password-123")).status_code == 200


class _Auth:
    """假的密碼庫：只提供名單要用的三樣（資料夾、可不可用、簽章）。"""
    def __init__(self, folder, usable=True):
        self.path, self.usable = folder / "credential.json", usable

    def available(self):
        return self.usable

    def sign(self, text):
        return server.hmac.new(b"k", text.encode(), "sha256").hexdigest()


def test_list_survives_restart_when_there_is_a_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(server.os, "geteuid", lambda: os.stat(tmp_path).st_uid, raising=False)
    auth = _Auth(tmp_path)
    a = server.BoardSessions(auth)
    keep, gone = a.issue(), a.issue()
    assert a.revoke(gone)
    saved = json.loads((tmp_path / "sessions.json").read_text(encoding="utf-8"))
    assert len(saved) == 1 and keep.split(".")[1] not in json.dumps(saved)  # 檔案裡只有雜湊，沒有編號本身
    b = server.BoardSessions(auth)  # 重啟
    if os.name == "nt":  # Windows 的檔案權限位元不是 0600，名單讀不回來＝當成空的（偏安全）；真的讀回只在 Linux 驗
        assert not b.ok(gone)
        return
    assert b.ok(keep) and not b.ok(gone)  # 劃掉的不會因為重啟活過來


def test_without_a_folder_restart_logs_everyone_out(tmp_path):
    auth = _Auth(tmp_path, usable=False)
    a = server.BoardSessions(auth)
    cookie = a.issue()
    assert a.ok(cookie) and not (tmp_path / "sessions.json").exists()
    assert not server.BoardSessions(auth).ok(cookie)


def test_clear_and_cap(tmp_path):
    s = server.BoardSessions(_Auth(tmp_path, usable=False))
    s.MAX = 3
    cookies = [s.issue() for _ in range(5)]
    assert len(s.live) == 3 and s.ok(cookies[-1])
    s.clear()
    assert not any(s.ok(c) for c in cookies)
