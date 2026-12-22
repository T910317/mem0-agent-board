"""本地模型盲審後端抓到、查證後修掉的（2026-12-22）。"""
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for d in ("server", "relay", "tools"):
    sys.path.insert(0, str(ROOT / d))
os.environ.setdefault("RT_STORE", "mem0")
os.environ.setdefault("MCP_TOKEN_CODEX", "t" * 32)

import dispatch  # noqa: E402
import goldfish  # noqa: E402
import migrate_store  # noqa: E402
import monitor  # noqa: E402
import server  # noqa: E402
import skill_hub  # noqa: E402
import store  # noqa: E402
import usage  # noqa: E402


def _dispatcher(tmp_path, monkeypatch, ack_fails):
    d = dispatch.Dispatcher.__new__(dispatch.Dispatcher)
    d.cfg = type("C", (), dict(state=tmp_path / "s.json", max_items=5, timeout=10, order=["x"], relay_url="http://r",
                               retry=60, max_tries=3))()
    item = {"key": "k", "id": "a" * 36, "label": "codex", "subject": "s"}

    def http(method, url, body=None, timeout=0):
        if url.endswith("/ack"):
            if ack_fails[0]:
                raise OSError("斷線")
            return {}
        return {"items": [dict(item)]}
    d.http, d.wait_url, d.extend = http, (lambda: "http://r/wait"), (lambda *a: True)
    ran = []
    d.run_engine = lambda e, p: ran.append(e) or (0, "好")
    d.classify = lambda c, o: "ok"
    monkeypatch.setattr(dispatch, "ready_engines", lambda *a: ["x"])
    return d, ran


def test_done_letter_is_not_redone_when_ack_failed(tmp_path, monkeypatch):
    fail = [True]
    d, ran = _dispatcher(tmp_path, monkeypatch, fail)
    d._once()
    assert ran == ["x"] and json.loads((tmp_path / "s.json").read_text())["done"]
    fail[0] = False
    d._once()  # 轉送站再交同一封：只補回報
    assert ran == ["x"] and not json.loads((tmp_path / "s.json").read_text())["done"]
    d._once()  # 回報成功之後又被重列的，照常做
    assert ran == ["x", "x"]


def test_goldfish_shutdown_replies_to_inflight(monkeypatch):
    r = goldfish.Runner(goldfish.Config({"RELAY_URL": "http://r", "RELAY_TOKEN": "t", "RT_URL": "http://f",
                                         "GOLDFISH_TOKENS": "codex=tok-abcdef"}))
    sent = []
    monkeypatch.setattr(r, "reply", lambda it, a, ok: sent.append((it["id"], ok)))
    monkeypatch.setattr(goldfish, "materials", lambda *a: [])
    it = {"id": "1", "label": "codex", "key": "k"}
    r.inflight[id(it)] = it

    def engine(*a):
        r.abandon()  # 審到一半被要求關掉
        return 0, "判定：PASS"
    monkeypatch.setattr(r, "run_goldfish", engine)
    r.slots.acquire()
    r.handle(it)
    assert sent == [("1", False)]  # 只回一次，而且說的是沒審完


def test_goldfish_shutdown_waits_for_reply_and_takes_no_more(monkeypatch):
    r = goldfish.Runner(goldfish.Config({"RELAY_URL": "http://r", "RELAY_TOKEN": "t", "RT_URL": "http://f",
                                         "GOLDFISH_TOKENS": "codex=tok-abcdef"}))
    sent, started, calls = [], threading.Event(), []

    def slow(it, a, ok):
        started.set()
        time.sleep(0.4)
        sent.append((it["id"], ok))
    monkeypatch.setattr(r, "reply", slow)
    monkeypatch.setattr(goldfish, "materials", lambda *a: [])
    monkeypatch.setattr(r, "run_goldfish", lambda *a: (0, "判定：PASS"))
    it = {"id": "1", "label": "codex", "key": "k"}
    r.inflight[id(it)] = it
    r.slots.acquire()
    threading.Thread(target=r.handle, args=(it,), daemon=True).start()
    started.wait(3)
    r.abandon()
    assert sent == [("1", True)]  # 正在寄的等它寄完，不另外回「沒審完」
    monkeypatch.setattr(r, "http", lambda m, u, *a, **k: calls.append(u) or {"items": [{"id": "2", "label": "codex", "key": "k2"}]})
    r.once()
    assert not r.inflight and not any(u.endswith("/ack") for u in calls)  # 關機中領到的不收


def test_recall_after_done_still_runs(tmp_path, monkeypatch):
    d, ran = _dispatcher(tmp_path, monkeypatch, [True])
    d._once()
    old = d.http
    d.http = lambda m, u, *a, **k: ({"items": [{"key": "k!recall", "id": "a" * 36, "label": "codex", "subject": "s"}]}
                                    if "/wait" in u else old(m, u, *a, **k))
    d._once()
    assert ran == ["x", "x"]


def test_aggregate_retries_after_failure(tmp_path):
    now = [1_800_000_000.0]
    col = monitor.Collector(db_path=str(tmp_path / "m.db"), now=lambda: now[0])
    col.started_at = now[0]
    col._step("建", lambda: col.aggregate(now[0]))
    now[0] += 960
    real, n = col._agg_bucket, [0]

    def bad(b):
        n[0] += 1
        if n[0] == 2:
            raise sqlite3.OperationalError("disk")
        return real(b)
    col._agg_bucket = bad
    col._step("彙總", lambda: col.aggregate(now[0]))
    assert col.db().execute("SELECT count(*) FROM agg_5m").fetchone()[0] == 0
    col._agg_bucket = real
    col._step("彙總", lambda: col.aggregate(now[0]))
    ts = [r[0] for r in col.db().execute("SELECT ts FROM agg_5m ORDER BY ts")]
    assert len(ts) >= 2 and all(b - a == 300 for a, b in zip(ts, ts[1:])) and ts[0] <= 1_800_000_000


def test_price_date_before_mode():
    names = [c for c, _ in usage._price_candidates("foo-2026-12-01-high")]
    assert names.index("foo-2026-12-01") < names.index("foo")  # 中間的名字也要試，而且先試
    assert "deepseek-v3" in [c for c, _ in usage._price_candidates("deepseek-v3-thinking")]
    assert "glm-5-latest" in [c for c, _ in usage._price_candidates("glm-5-latest-high")]


def test_window_points_keep_latest():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE quota (ts REAL, provider TEXT, wkey TEXT, used REAL, resets_at REAL, minutes INTEGER)")
    now = 1_800_000_000.0
    c.executemany("INSERT INTO quota VALUES (?, 'claude', 'weekly', ?, NULL, 10080)", [(now - 400 + i, i / 10) for i in range(400)])
    out = usage._window(c, "claude", "weekly", "每週", now)
    assert out["points"][-1][1] == out["used"] == 39.9


def test_skill_file_named_like_skill_md_and_bad_manifest(tmp_path):
    ok = {"SKILL.md": "---\nname: a\ndescription: b\n---\nx", "docs/notskill.md": "x"}
    try:
        skill_hub.check_files('a', ok)
    except ValueError as e:
        assert "最上層" not in str(e)
    with pytest.raises(ValueError, match="最上層"):
        skill_hub.check_files('a', {**ok, "docs/SKILL.md": "x"})
    hub = skill_hub.SkillHub.__new__(skill_hub.SkillHub) if hasattr(skill_hub, "SkillHub") else None
    if hub is not None:
        hub.root = str(tmp_path)
        (tmp_path / "manifest.json").write_text("[]")
        assert hub.manifest() == {}


def test_search_compare_rejects_swapped_scores():
    assert not migrate_store.compare_search([("a", .9), ("b", .8)], [("b", .9), ("a", .8)], "sql")[0]
    assert migrate_store.compare_search([("a", .9), ("b", .9)], [("b", .9), ("a", .9)], "sql")[0]


def test_unreadable_2xx_is_ambiguous():
    try:
        json.loads("<html>")
    except ValueError as e:
        assert store.Mem0Store._ambiguous(e)
    assert not store.Mem0Store._ambiguous(ValueError("別的"))


def test_persona_incomplete_versions_are_not_mixed(monkeypatch):
    def row(sha, part, day):
        return {"id": f"{sha}{part}", "memory": f"{sha}-{part}", "created_at": day,
                "metadata": {"persona": "sora", "kind": "soul", "sha256": sha, "part": part, "parts": 3}}
    rows = [row("old", 1, "2026-01-01"), row("old", 2, "2026-01-01"), row("new", 1, "2026-02-01")]
    monkeypatch.setattr(server, "_list_uid", lambda *a, **k: rows)
    monkeypatch.setattr(server, "_persona_name", lambda n: n)
    out = json.dumps(server.persona_get("sora", "soul"), ensure_ascii=False)
    assert "new-1" in out and "old-2" not in out


def test_status_count_not_reused_after_change(monkeypatch):
    monkeypatch.setitem(server._status_hist, "m1", ("t1", 5))
    monkeypatch.setattr(server, "STORE", type("S", (), {"history": lambda self, i: (_ for _ in ()).throw(OSError())})())
    assert server._status_hist_count({"id": "m1", "updated_at": "t1"}) == 5
    assert server._status_hist_count({"id": "m1", "updated_at": "t2"}) is None


def test_goldfish_process_replies_before_exit_on_sigterm(tmp_path):
    """真的起一支程序：收了信、轉送站接著壞掉（主線閒著）時收到 SIGTERM，要先回完信才走。"""
    got, handed = [], []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _out(self, code, obj):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            if handed:
                return self._out(503, {})
            handed.append(1)
            self._out(200, {"items": [{"id": "a" * 36, "key": "k", "label": "codex", "from": "claude", "subject": "審"}]})

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
            if "message_send" in body:
                time.sleep(1)
                got.append(body)
            self._out(200, {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "{}"}]}})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"
    eng = tmp_path / "eng.sh"
    eng.write_text("#!/bin/sh\nsleep 60\n")
    eng.chmod(0o755)
    env = {**os.environ, "RELAY_URL": url, "RELAY_TOKEN": "relay-token", "RT_URL": url, "GOLDFISH_TOKENS": "codex=tok-abcdef",
           "ENGINE_CODEX": str(eng), "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
    p = subprocess.Popen([sys.executable, str(ROOT / "relay" / "goldfish.py")], env=env)
    try:
        end = time.time() + 10
        while not handed and time.time() < end:
            time.sleep(0.05)
        time.sleep(1.5)
        p.send_signal(signal.SIGTERM)
        p.wait(12)
    finally:
        p.kill()
        srv.shutdown()
    assert len(got) == 1 and "請再寄一次" in json.loads(got[0])["params"]["arguments"]["body"]


def test_probe_host_ipv6(tmp_path):
    fn = [x for x in (ROOT / "install.sh").read_text(encoding="utf-8").splitlines() if x.startswith("probe_host()")][0]
    for bind, want in (("::1", "[::1]"), ("[::1]", "[::1]"), ("::", "127.0.0.1"), ("192.0.2.5", "192.0.2.5"), ("", "127.0.0.1")):
        out = subprocess.run(["bash", "-c", f'envget() {{ printf %s "{bind}"; }}\n{fn}\nprobe_host'], capture_output=True, text=True).stdout
        assert out == want, bind


def test_door_rule_covers_moving_folders():
    assert "搬移" in server.DOOR_RULE and "機器:資料夾" in server.DOOR_RULE


def test_adopt_warns_without_release_notes():
    for n in ("board", "memory", "monitor", "usage"):
        t = (ROOT / "ui" / f"{n}.html").read_text(encoding="utf-8")
        assert "看不出這次改了什麼" in t.split("title:'採用 '", 1)[1][:900], n
