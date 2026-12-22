"""3.0 發版前總體檢第 1 批（2026-12-22）：登入、鑰匙、寫入紀錄、刪除還原、封存。每條對應一個重現過的洞。"""
import datetime as dt
import json
import threading
import types
import uuid

import pytest
import secret_rules
import server
import ssh_certs
import write_log
from starlette.testclient import TestClient

ORIGIN = {"Origin": "http://testserver"}
LOGIN = {"u": "tester", "p": "test-board-password-123"}
ROUTE = ("Iface\tDestination\tGateway\tFlags\n"
         "eth0\t0011A8C0\t00000000\t0001\n"
         "eth0\t00000000\t010012AC\t0003\n")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(server, "_login_fails", [])
    monkeypatch.setattr(server, "_change_fails", [])
    server._board_sessions.live = {}
    server._archive_failed.clear()


# ── 登入 ──
@pytest.mark.parametrize("bind,explicit,want", [
    ("127.0.0.1", "", "127.0.0.1,172.18.0.1"),
    ("::1", "", "127.0.0.1,172.18.0.1"),
    ("0.0.0.0", "", "127.0.0.1"),      # 開區網：外人也從閘道進來，不能信
    ("192.0.2.5", "", "127.0.0.1"),
    ("", "", "127.0.0.1"),
    ("0.0.0.0", "192.0.2.9", "192.0.2.9"),
])
def test_trusted_proxies(monkeypatch, tmp_path, bind, explicit, want):
    f = tmp_path / "route"
    f.write_text(ROUTE)
    monkeypatch.setenv("RT_BIND", bind)
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", explicit)
    assert server._trusted_proxies(str(f)) == want


def test_trusted_proxies_without_route_file(monkeypatch, tmp_path):
    monkeypatch.setenv("RT_BIND", "127.0.0.1")
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    assert server._trusted_proxies(str(tmp_path / "none")) == "127.0.0.1"


@pytest.mark.parametrize("path", ["/board/login", "/board/preview/login"])
def test_password_changed_while_logging_in_gives_no_cookie(monkeypatch, path):
    async def slow_ok(*_a):
        server._board_sessions.clear()  # 驗到一半，別的裝置把密碼改掉了
        return True
    monkeypatch.setattr(server, "_board_login_ok", slow_ok)
    r = TestClient(server.app).post(path, data=LOGIN, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 401 and server.COOKIE not in r.cookies
    assert server._board_sessions.live == {}


def test_broken_origin_is_403_not_500():
    c = TestClient(server.app, raise_server_exceptions=False)
    assert c.post("/board/login", data=LOGIN, headers={"Origin": "http://["}).status_code == 403


def test_change_password_guessing_is_throttled_apart_from_login(monkeypatch):
    c = TestClient(server.app)
    assert c.post("/board/login", data=LOGIN, headers=ORIGIN, follow_redirects=False).status_code == 303

    def wrong(*_a):
        raise ValueError("目前密碼不正確")
    monkeypatch.setattr(server._board_auth, "available", lambda: True)
    monkeypatch.setattr(server._board_auth, "change", wrong)
    form = {"current": "x", "new": "y", "confirm": "y"}
    codes = [c.post("/board/preview/password", data=form, headers=ORIGIN).status_code for _ in range(server.LOGIN_FAIL_MAX + 1)]
    assert codes == [400] * server.LOGIN_FAIL_MAX + [429]
    assert server._login_fails == []  # 登入不受牽連


def test_change_password_burst_is_also_capped(monkeypatch):
    """一次送一大把也只驗得到上限次數，不能趁排隊時全部溜進去。"""
    import asyncio

    import httpx
    tried = []

    def wrong(*_a):
        tried.append(1)
        raise ValueError("目前密碼不正確")
    monkeypatch.setattr(server._board_auth, "available", lambda: True)
    monkeypatch.setattr(server._board_auth, "change", wrong)
    monkeypatch.setattr(server, "_change_lock", asyncio.Lock())
    monkeypatch.setattr(server, "_auth_slots", asyncio.Semaphore(2))
    cookie = server._board_sessions.issue()

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://testserver",
                                     cookies={server.COOKIE: cookie}) as c:
            return await asyncio.gather(*[c.post("/board/preview/password", data={"current": "x", "new": "y", "confirm": "y"},
                                                 headers=ORIGIN) for _ in range(40)])
    codes = [r.status_code for r in asyncio.run(go())]
    assert len(tried) == server.LOGIN_FAIL_MAX and codes.count(429) == 40 - server.LOGIN_FAIL_MAX


def test_logout_survives_restart_when_list_cannot_be_saved(monkeypatch, tmp_path):
    auth = types.SimpleNamespace(path=tmp_path / "credential.json", available=lambda: True, sign=lambda s: "s")
    s = server.BoardSessions(auth)
    cookie = s.issue()
    assert (tmp_path / "sessions.json").exists()

    def full(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(server.tempfile, "mkstemp", full)
    s.revoke(cookie)
    assert not server.BoardSessions(auth).ok(cookie)  # 重啟後不會復活


def test_same_image_uploaded_twice_at_once(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "UPLOAD_DIR", str(tmp_path))
    errs = []

    def up():
        try:
            server._save_upload(b"x" * 200_000, "image/png")
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    ts = [threading.Thread(target=up) for _ in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs and len(list(tmp_path.iterdir())) == 1


# ── 審核清單 ──
def _review(rid, **kw):
    return {"review": {"id": rid, "title": "t", "tabs": [], **kw}}


def test_poisoned_review_is_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "REVIEW_DIR", str(tmp_path))
    server._review_upload("claude", _review("good-1", created="2026-12-22 09:00"))
    with pytest.raises(ValueError, match="created"):
        server._review_upload("claude", _review("bad-1", created=20261222))
    with pytest.raises(ValueError, match="NaN"):
        server._review_upload("claude", _review("bad-2", stats={"red": float("nan")}))
    (tmp_path / "old-1.json").write_text(json.dumps(_review("old-1", created=5)["review"]))  # 以前就混進來的也不能弄壞整頁
    assert {r["id"] for r in server._review_list()} == {"good-1", "old-1"}


# ── 祕密 ──
@pytest.mark.parametrize("text", [
    "glpat-" + "a1B2" * 6, "xapp-1-A0" + "B1c2" * 6, "GOCSPX-" + "a1B2" * 7, "ya29." + "a0Af" * 10,
    "SG." + "a1B2" * 5 + "." + "c3D4" * 10, "pypi-" + "AgEI" * 20, "dckr_pat_" + "a1B2" * 7,
    "tskey-auth-" + "k1B2" * 6, "dop_v1_" + "a1b2" * 16, "xai-" + "a1B2" * 15, "gsk_" + "a1B2" * 13,
    "whsec_" + "a1B2" * 8, "AGE-SECRET-KEY-1" + "QPZR" * 14,
    "https://discord.com/api/webhooks/123456789012345678/" + "a1B2" * 17, "PuTTY-User-Key-File-3: ssh-ed25519",
])
def test_more_secret_shapes(text):
    assert secret_rules.find("放在這裡 " + text)


@pytest.mark.parametrize("text", ["pypi-server 套件", "SG.50 型號", "glpat- 開頭的是 GitLab 權杖", "xai-grok 模型", "gsk_ 前綴"])
def test_ordinary_words_still_pass(text):
    assert not secret_rules.find(text)


def test_cert_reason_uses_shared_rules():
    with pytest.raises(ssh_certs.CertError):
        ssh_certs.clean_reason("password: Hunter2024x!")


def test_token_label_with_secret_is_refused(monkeypatch):
    monkeypatch.setattr(server, "_usage", types.SimpleNamespace(tokens_add=lambda *a: {"ok": True}))
    with pytest.raises(ValueError):
        server.usage_tokens_add("lab", 1, name="glpat-" + "a1B2" * 6)
    assert server.usage_tokens_add("lab", 1, name="實驗") == {"ok": True}


# ── 寫入紀錄 ──
def test_write_log_survives_damaged_lines(tmp_path):
    p = tmp_path / "w.jsonl"
    log = write_log.WriteLog(str(p))
    assert log.record("claude", "add", "note", "p", "a" * 8, 1) == 1
    with open(p, "ab") as f:
        f.write(b'[1, 2]\n"x"\n\xff\xfe\n{"ts": "2026-')  # 不是物件、壞字元、寫到一半斷電
    assert write_log.WriteLog(str(p)).record("claude", "add", "note", "p", "b" * 8, 1) == 2
    assert [r["id8"] for r in log.rows()] == ["a" * 8, "b" * 8]


# ── 刪除、還原 ──
class Mem:
    """記憶體裡的儲存層，只做這幾支工具用到的。"""
    def __init__(self):
        self.rows = {}

    def add(self, uid, agent, text, md):
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        r = {"id": str(uuid.uuid4()), "user_id": uid, "agent_id": agent, "memory": text, "metadata": dict(md),
             "created_at": now, "updated_at": now}
        self.rows[r["id"]] = r
        return r

    def update(self, i, text, md):
        self.rows[i].update(memory=text, metadata=dict(md))

    def delete(self, i):
        self.rows.pop(i, None)

    def get(self, i):
        return self.rows.get(i)

    def uid(self, uid):
        return [json.loads(json.dumps(r)) for r in self.rows.values() if r["user_id"] == uid]


@pytest.fixture
def mem(monkeypatch):
    m = Mem()
    monkeypatch.setattr(server, "_st_add", m.add)
    monkeypatch.setattr(server, "_st_update", m.update)
    monkeypatch.setattr(server, "_st_delete", m.delete)
    monkeypatch.setattr(server, "STORE", types.SimpleNamespace(get=m.get))
    live = lambda *a, **k: [r for r in m.uid(server._uid_for("note"))]  # noqa: E731
    monkeypatch.setattr(server, "_list_all", live)
    monkeypatch.setattr(server, "_archive_list", lambda *a, **k: m.uid(server.ARCHIVE_UID))
    monkeypatch.setattr(server, "_find_memory", lambda i: next(r for r in live() if r["id"] == i))
    monkeypatch.setattr(server, "_wlog", lambda *a, **k: 1)
    tok = server.current_agent.set("claude")
    yield m
    server.current_agent.reset(tok)


def _note(m, text="[筆記] 2026-12-22 內容"):
    return m.add(server._uid_for("note"), "claude", text, {"type": "note", "project": "p"})


def _del(r):
    return server.memory_delete(r["id"], "測試", server._version(r["memory"]))["trash_id"]


def test_half_failed_delete_then_restore_makes_no_copy(mem, monkeypatch):
    r = _note(mem)

    def boom(_i):
        raise RuntimeError("資料庫斷線")
    monkeypatch.setattr(server, "_st_delete", boom)
    with pytest.raises(RuntimeError):
        _del(r)
    first = mem.uid(server.ARCHIVE_UID)[0]["id"]
    with pytest.raises(ValueError, match="還在"):
        server.memory_restore(first)
    monkeypatch.setattr(server, "_st_delete", mem.delete)
    second = _del(r)
    server.memory_restore(second)
    with pytest.raises(ValueError, match="另一張"):
        server.memory_restore(first)
    assert len(mem.uid(server._uid_for("note"))) == 1


def test_history_follows_repeated_restores(mem):
    r = _note(mem)
    ids = [r["id"]]
    for _ in range(3):
        cur = mem.get(ids[-1])
        ids.append(server.memory_restore(_del(cur))["restored"])
    assert [h["memory_id"] for h in server.memory_history(ids[-1])] == ids[:-1]


# ── 舊留言封存 ──
NOW = dt.datetime(2026, 12, 22, tzinfo=dt.timezone.utc)


def _msg(i, days, reply_to="", **md):
    return {"id": i, "agent_id": "claude", "memory": "x", "created_at": (NOW - dt.timedelta(days=days)).isoformat(),
            "metadata": {"type": "message", "reply_to": reply_to, **md}}


@pytest.fixture
def zone(monkeypatch):
    rows, bad = [], set()

    def move(m):
        if m["id"] in bad:
            raise RuntimeError("副本對不上")
        rows.remove(m)
    monkeypatch.setattr(server, "_list_all", lambda *a, **k: list(rows))
    monkeypatch.setattr(server, "_archive_msg", move)
    return rows, bad


def test_archive_never_splits_a_thread(zone):
    rows, _ = zone
    rows += [_msg("a", 40), _msg("a1", 20, "a"), _msg("b", 39), _msg("b1", 21, "b"), _msg("b2", 20, "b")]
    server._archive_old_messages(NOW, limit=4)
    assert {m["id"] for m in rows} == {"b", "b1", "b2"}
    server._archive_old_messages(NOW, limit=2)  # 比整晚額度還長的一串：單獨搬，不會永遠卡著
    assert rows == []


def test_one_bad_message_does_not_block_the_rest(zone):
    rows, bad = zone
    rows += [_msg("a", 40), _msg("b", 30), _msg("c", 20)]
    bad.add("a")
    assert server._archive_old_messages(NOW)["moved"] == 0
    res = server._archive_old_messages(NOW)
    assert res["moved"] == 2 and "a" in res["error"] and [m["id"] for m in rows] == ["a"]


def test_undecidable_message_is_left_alone(zone, monkeypatch):
    rows, _ = zone
    rows += [_msg("a", 40), _msg("b", 30)]
    orig = server._archive_due_one
    monkeypatch.setattr(server, "_archive_due_one", lambda m, *a: 1 / 0 if m["id"] == "a" else orig(m, *a))
    assert server._archive_old_messages(NOW)["moved"] == 1 and [m["id"] for m in rows] == ["a"]


def test_store_404_after_delete_counts_as_gone(monkeypatch):
    def get(_i, code):
        e = RuntimeError("http")
        e.response = types.SimpleNamespace(status_code=code)
        raise e
    monkeypatch.setattr(server, "STORE", types.SimpleNamespace(get=lambda i: get(i, 404)))
    assert server._still_there("x") is False
    monkeypatch.setattr(server, "STORE", types.SimpleNamespace(get=lambda i: get(i, 500)))
    with pytest.raises(RuntimeError):
        server._still_there("x")


def test_huge_keep_days_does_not_stop_purge(monkeypatch):
    monkeypatch.setenv("RT_REVISION_KEEP_DAYS", "99999999999")
    days = server._keep_days("RT_REVISION_KEEP_DAYS", 180)
    monkeypatch.setitem(server.ARCHIVE_KEEP_DAYS, "memory_revision", days)
    assert server._archive_purge_due([{"id": "x", "metadata": {"type": "memory_revision", "at": "2020-01-01"}}], NOW) == []
