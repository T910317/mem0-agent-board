"""放蟲測試（2026-12-22）抓不到的地方補上陷阱：在程式裡隨機改壞 100 處，舊測試漏掉的，這裡照「該有的行為」補測。"""
import base64
import datetime as dt
import hashlib
import json
import sqlite3
import sys
import threading
import time
import types
import uuid
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import curation
import lessons
import monitor
import secret_rules
import server
import skill_hub
import ssh_keys
import usage

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "relay"))
import routes_sync  # noqa: E402

AUTH = {"Authorization": "Bearer test-token-claude-0123456789abcdef0123456789"}


# ── 寫完讀回 ──

ROW = {"id": "m1", "memory": "內容", "user_id": "ops", "agent_id": "claude", "created_at": "2026-12-22T00:00:00+00:00",
       "metadata": {"type": "note", "project": "p"}}


@pytest.mark.parametrize("change,kw,reason", [
    ({}, {}, None), ({}, {"agent_id": "claude"}, None), ({}, {"agent_id": "codex"}, "mismatch"),
    ({"memory": "別的"}, {}, "mismatch"), ({"user_id": "nobody"}, {}, "mismatch"), ({"metadata": "壞"}, {}, "invalid_record"),
    (None, {}, "not_found")])
def test_write_readback(monkeypatch, change, kw, reason):
    row = None if change is None else {**ROW, "user_id": server._uid_for("note"), **change}
    monkeypatch.setattr(server, "STORE", types.SimpleNamespace(get=lambda mid: row))
    out = server._write_readback("m1", "內容", {"type": "note", "project": "p"}, **kw)
    assert out.get("reason") == reason and out["verified"] is (reason is None)
    if reason:
        assert out["retry_write"] is False


def test_write_readback_without_id_or_text(monkeypatch):
    monkeypatch.setattr(server, "STORE", types.SimpleNamespace(get=lambda mid: ROW))
    assert server._write_readback("", "x", {"type": "note"})["reason"] == "missing_id"
    assert server._write_readback("m1", None, {"type": "note"})["reason"] == "original_unknown"

    def boom(mid):
        raise OSError
    monkeypatch.setattr(server, "STORE", types.SimpleNamespace(get=boom))
    assert server._write_readback("m1", "x", {"type": "note"})["reason"] == "lookup_failed"


# ── 舊快取只在寬限內、同一個儲存層才給 ──

def test_stale_rows_only_within_grace(monkeypatch):
    monkeypatch.setattr(server, "LIST_CACHE_S", 10)
    monkeypatch.setattr(server, "LIST_STALE_S", 10)
    rows = [{"id": "a"}]
    c = {**server._list_cache, "rows": rows, "store": server.STORE, "at": time.monotonic() - 15, "stale_hits": 0}
    monkeypatch.setattr(server, "_list_cache", c)
    assert server._list_stale_rows() is rows and c["stale_hits"] == 1
    c["at"] = time.monotonic() - 25
    assert server._list_stale_rows() is None
    c.update(at=time.monotonic(), store=object())
    assert server._list_stale_rows() is None
    c.update(store=server.STORE, rows=None)
    assert server._list_stale_rows() is None and c["stale_hits"] == 1


# ── 人格備份 ──

@pytest.fixture
def persona(monkeypatch):
    rows, fail = [], {"after": None}

    def add(uid, actor, text, md):
        if fail["after"] is not None and sum(r["new"] for r in rows) >= fail["after"]:
            raise OSError("寫到一半斷了")
        rows.append({"id": str(uuid.uuid4()), "memory": text, "metadata": dict(md), "created_at": f"2026-12-22T00:00:{len(rows):02d}", "new": True})
    monkeypatch.setattr(server, "PERSONA_OWNERS", {"claude": {"alpha"}})
    monkeypatch.setattr(server, "_list_uid", lambda uid: list(rows))
    monkeypatch.setattr(server, "_st_add", add)
    monkeypatch.setattr(server, "_st_delete", lambda mid: rows[:] == [] or rows.remove(next(r for r in rows if r["id"] == mid)))
    tok = server.current_agent.set("claude")
    yield rows, fail
    server.current_agent.reset(tok)


LONG = "\n\n".join(f"第 {i} 段：" + "字" * 900 for i in range(8))


def test_persona_half_written_is_rolled_back(persona):
    rows, fail = persona
    server.persona_put("alpha", "soul", "舊的")
    old = [r["id"] for r in rows]
    for r in rows:
        r["new"] = False
    fail["after"] = 1
    with pytest.raises(OSError):
        server.persona_put("alpha", "soul", LONG)
    assert [r["id"] for r in rows] == old, "寫一半的要撤掉、舊的要留著"
    fail["after"] = None
    assert server.persona_put("alpha", "soul", LONG)["parts"] > 1
    assert server.persona_get("alpha")["text"].strip() == LONG and not set(old) & {r["id"] for r in rows}


def test_persona_get_prefers_complete_version(persona):
    rows, _ = persona
    def part(sha, i, n, text, at):
        rows.append({"id": f"{sha}{i}", "memory": text, "created_at": at, "metadata": {
            "type": "persona", "persona": "alpha", "kind": "soul", "part": i, "parts": n, "sha256": sha}})
    part("full", 1, 2, "甲", "2026-01-01")
    part("full", 2, 2, "乙", "2026-01-01")
    part("half", 1, 2, "丙", "2026-02-01")
    text = server.persona_get("alpha")["text"]
    assert "甲" in text and "乙" in text and "丙" not in text


# ── 機密判斷 ──

@pytest.mark.parametrize("text,hit", [
    ("密碼是 Ab3", False), ("密碼：hunter2024x", True), ("密碼=「春天的花開了」", True), ("密碼：`Tr0ub4dor&3`", True),
    ("密碼放在保管箱", False), ("password: ${DB_PASSWORD}", False), ("password=os.environ['X']", False),
    ("api_key = 'sk_live_9f8e7d6c5b4a39281706'", True), ("password: 48213377", True)])
def test_secret_rules_examples(text, hit):
    if hit:
        with pytest.raises(ValueError) as e:
            secret_rules.check(text, "body")
        assert text.split("：")[-1].strip("「」`") not in str(e.value), "錯誤訊息不能帶出原文"
    else:
        secret_rules.check(text, "body")


# ── 技能待審區的鎖、技能搜尋、同步檔下載 ──

@pytest.mark.skipif(not skill_hub.fcntl, reason="沒有 flock")
def test_inbox_lock_waits_then_gives_up(tmp_path, monkeypatch):
    f = open(tmp_path / ".lock", "w")
    skill_hub.fcntl.flock(f, skill_hub.fcntl.LOCK_EX)
    monkeypatch.setattr(skill_hub, "LOCK_WAIT_S", 0.15)
    with pytest.raises(ValueError, match="忙碌中"):
        with skill_hub.inbox_lock(str(tmp_path)):
            pass
    monkeypatch.setattr(skill_hub, "LOCK_WAIT_S", 5)
    threading.Timer(0.25, f.close).start()
    got = []
    with skill_hub.inbox_lock(str(tmp_path)):
        got.append(1)
    assert got == [1], "上架程式放掉鎖之後要接得到"


def test_skill_list_ranks_by_meaning(monkeypatch):
    monkeypatch.setattr(server, "_manifest", lambda: [{"name": n, "description": n, "sha256": n, "x": 1} for n in ("a", "b", "zero")])
    vec = {"a: a": [1.0, 0.0], "b: b": [3.0, 4.0], "zero: zero": [0.0, 0.0], "找 b": [0.6, 0.8]}
    monkeypatch.setattr(server, "_embed", lambda ts: [vec[t] for t in ts])
    r = server.skill_list("找 b")
    assert [(x["name"], x["score"]) for x in r] == [("b", 1.0), ("a", 0.6), ("zero", 0.0)]
    assert server.skill_list(limit=2) == [{"name": n, "description": n, "sha256": n} for n in ("a", "b")]


def test_skills_download_needs_token(tmp_path, monkeypatch):
    (tmp_path / "manifest.json").write_text('{"ok":1}')
    monkeypatch.setattr(server, "SKILLS_ROOT", str(tmp_path))
    c = TestClient(server.app)
    assert c.get("/skills/manifest.json").status_code == 401
    r = c.get("/skills/manifest.json", headers=AUTH)
    assert r.json() == {"ok": 1} and r.headers["content-type"] == "application/json"


# ── 監控 ──

def probes(monkeypatch, pg_dsn="", **env):
    for k in ("MONITOR_PG_ADDR", "MONITOR_RERANK_URL", "MEM0_RERANK_URL", "MEM0_RERANK_ENABLED", "MONITOR_LAYA_URL", "LAYA_URL"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(monitor, "probe_tcp", lambda h, p: (h, p))
    col = types.SimpleNamespace(emb_servers=lambda: [], slow_ms={})
    return {p[0]: p[2] for p in monitor.default_probes(col, pg_dsn=pg_dsn)}, col


def test_monitor_probe_list(monkeypatch):
    assert probes(monkeypatch, "postgresql://u:p@db:5433/x")[0]["postgres"] == ("db", 5433)
    assert probes(monkeypatch, MONITOR_PG_ADDR="10.0.0.1:5432")[0]["postgres"] == ("10.0.0.1", 5432)
    assert "postgres" not in probes(monkeypatch, MONITOR_PG_ADDR="no-port")[0]
    on = dict(MEM0_RERANK_URL="http://r:1")
    assert "rerank" not in probes(monkeypatch, **on)[0], "重排序沒開就不要探"
    assert "rerank" in probes(monkeypatch, MEM0_RERANK_ENABLED="1", **on)[0]
    assert "rerank" not in probes(monkeypatch, MEM0_RERANK_ENABLED="1", MONITOR_RERANK_URL="off", **on)[0]
    p, col = probes(monkeypatch, LAYA_URL="http://l:2")
    assert "laya" in p and col.slow_ms == {"laya": 500.0}


@pytest.mark.parametrize("on,started", [("1", 1), ("0", 0)])
def test_monitor_switch(monkeypatch, on, started):
    calls = []
    monkeypatch.setattr(server, "_monitor", types.SimpleNamespace(start=lambda **k: calls.append(k)))
    monkeypatch.setenv("MONITOR_ON", on)
    server._mon_start()
    assert len(calls) == started


# ── 記憶整理：不同作者或不同專案的相似筆記不能當重複 ──

def note(agent, project, text, days):
    t = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat()
    return {"id": str(uuid.uuid4()), "user_id": "ops", "agent_id": agent, "memory": text, "created_at": t, "updated_at": t,
            "metadata": {"type": "note", "project": project}}


def test_near_duplicates_stay_within_author_and_project():
    text = "正式機搬到新主機之後，資料庫的備份改成每天晚上兩點自動跑，備份檔放在公用磁碟，保留最近十四天"
    pairs = [("claude", "p"), ("claude", "p"), ("codex", "p"), ("claude", "q"), ("", "p"), ("claude", "")]
    rows = [note(a, p, text + "。" * i, 3 + i * 0.1) for i, (a, p) in enumerate(pairs)]
    solo = [r["id"] for r in rows[2:]]
    out = curation.plan(rows)
    picked = {i["id"] for i in out["auto"] + out["human"]}
    assert not picked & set(solo), "不同作者或不同專案的相似筆記不能當成重複丟掉"
    assert picked & {rows[0]["id"], rows[1]["id"]}


# ── SSH 鑰匙 ──

def pub(algo="ssh-ed25519", inner=None, body=b"\0\0\0\x20" + b"k" * 32):
    name = (inner or algo).encode()
    return f"{algo} {base64.b64encode(len(name).to_bytes(4, 'big') + name + body).decode()} me@pc"


def test_public_key_to_fingerprint():
    line = pub()
    want = base64.b64encode(hashlib.sha256(base64.b64decode(line.split()[1])).digest()).decode().rstrip("=")
    assert ssh_keys.fp_from_public_key(line)[0] == "SHA256:" + want
    empty = "ssh-ed25519 " + base64.b64encode((11).to_bytes(4, "big") + b"ssh-ed25519").decode()
    ssh_keys.fp_from_public_key(empty)
    for bad in (pub(inner="ssh-rsa"), "ssh-ed25519 " + base64.b64encode(b"\0\0\0\x0bssh").decode(), "ssh-ed25519 !!!", "hello world", ""):
        with pytest.raises(ssh_keys.SshKeyError):
            ssh_keys.fp_from_public_key(bad)
    assert ssh_keys.short("SHA256:" + want) == "SHA256:" + want[:ssh_keys.FP_SHOW]
    assert ssh_keys.short(want) == want[:ssh_keys.FP_SHOW]


def test_random_looking_text_detection():
    assert ssh_keys._mixed_switchy("aB3dE5gH7jK9mN1p")
    assert not ssh_keys._mixed_switchy("aB1" * 8), "只有幾種字元重複，不像鑰匙"
    assert not ssh_keys._mixed_switchy("abcdefghijklmnop12345") and not ssh_keys._mixed_switchy("ABCDEFGHijklmnop1234")


@pytest.mark.parametrize("n,ok", [(5, False), (6, True)])
def test_ssh_key_remove_prefix_length(monkeypatch, n, ok):
    fp = "SHA256:" + "aB3dE5gH7jK9mN1pQ3rS5tU7vW9xY1zA3bC5dE7fG9h"
    rows = [{"id": "1", "metadata": {"agent": "claude", "fingerprint": fp}}]
    monkeypatch.setattr(server, "_sshkey_rows", lambda: rows)
    monkeypatch.setattr(server, "_sshkey_list", lambda **k: [])
    monkeypatch.setattr(server, "_st_delete", lambda mid: rows.clear())
    if ok:
        assert server._sshkey_remove("claude", fp[7:7 + n])["removed"] == fp[:7 + ssh_keys.FP_SHOW] and not rows
    else:
        with pytest.raises(ValueError, match="至少給 6 碼"):
            server._sshkey_remove("claude", fp[7:7 + n])
        assert rows


# ── 寄信自動挑人、逾期清單 ──

def test_auto_to_uses_project_and_subject(monkeypatch):
    seen = []
    monkeypatch.setattr(server, "_lookup_matches", lambda q, exclude: seen.append(q) or [])
    monkeypatch.setattr(server, "_lookup_fallback", lambda: "claude:nav")
    assert server._auto_to("codex", "", "nas", " 硬碟壞了 ")[0] == "claude:nav"
    server._auto_to("codex", "", "", "只有主旨")
    server._auto_to("codex", "", "只有專案", "")
    assert seen == ["nas 硬碟壞了", "只有主旨", "只有專案"]


def test_message_overdue_lists_only_messages_with_due(monkeypatch):
    now = dt.datetime.now(dt.timezone.utc)
    def m(i, frm="claude", hours=5, **md):
        due = (now - dt.timedelta(hours=hours)).isoformat()
        return {"id": i, "created_at": (now - dt.timedelta(days=1)).isoformat(), "memory": "x", "metadata": {
            "type": "message", "from": frm, "to": "codex", "subject": i, "body": "", "read_by": "", "needs_action": "yes",
            "project": "p", "due_at": due, **md}}
    items = [m("a"), m("b", hours=9), m("none", due_at=""), m("future", hours=-5), m("other", frm="hermes"), m("card", type="status")]
    monkeypatch.setattr(server, "_list_all", lambda *a, **k: items)
    tok = server.current_agent.set("claude")
    try:
        assert [x["id"] for x in server.message_overdue()] == ["b", "a"]
        assert {x["id"] for x in server.message_overdue(everyone=True)} == {"a", "b", "other"}
    finally:
        server.current_agent.reset(tok)


# ── 進度更新次數的背景小工：做完要能再被叫起來 ──

def test_status_hist_worker_can_restart(monkeypatch):
    monkeypatch.setattr(server, "STATUS_HIST_GAP_S", 0)
    monkeypatch.setattr(server, "_status_hist", {})
    want, busy = {"a": {"id": "a", "updated_at": "t"}}, [True]
    monkeypatch.setattr(server, "_status_hist_want", want)
    monkeypatch.setattr(server, "_status_hist_busy", busy)
    monkeypatch.setattr(server, "STORE", types.SimpleNamespace(history=lambda mid: [{"event": "UPDATE"}, {"event": "ADD"}, {"event": "UPDATE"}]))
    server._status_hist_worker()
    assert server._status_hist["a"] == ("t", 2) and busy == [False] and not want
    want["bad"] = None
    busy[0] = True
    with pytest.raises(AttributeError):
        server._status_hist_worker()
    assert busy == [False]


# ── 教訓、額度、對帳單 ──

def test_lessons_newest_first():
    rows = [{"id": str(i), "memory": "x", "metadata": {"status": "unverified", "tags": ["t"], "created_at": f"2026-12-{d:02d}",
                                                       "when": "w", "do": "d"}} for i, d in enumerate((3, 9, 5))]
    b = lessons.LessonBook.__new__(lessons.LessonBook)
    b._rows, b.view = (lambda: list(rows)), (lambda r, s=None: r["id"])
    out = b.list()
    assert out["lessons"] == ["1", "2", "0"] and out["tag_counts"] == {"t": 3}


@pytest.fixture
def udb(tmp_path, monkeypatch):
    con = sqlite3.connect(tmp_path / "u.db", check_same_thread=False)
    con.execute("CREATE TABLE receipt (day, machine, info, ts)")
    con.execute("CREATE TABLE meta (provider, info)")
    con.execute("CREATE TABLE quota (provider, wkey, ts, used, resets_at, minutes)")
    return con


def test_receipt_day_adds_machines_and_keeps_latest_time(udb):
    e = {"client": "cc", "model": "m", "input": 1, "output": 2, "cache_read": 0, "cache_write": 0, "messages": 1, "cost": 0.5}
    for mach, ts in (("a", 100), ("b", 300), ("c", None)):
        udb.execute("INSERT INTO receipt VALUES ('d', ?, ?, ?)", (mach, json.dumps({"entries": [e, "壞", {"model": ""}]}), ts))
    udb.execute("INSERT INTO receipt VALUES ('d', 'bad', '{', 999)")
    out = usage._rc_day(udb, "d")
    assert out["received"] == 300 and out["machines"] == ["a", "b", "c"], "壞掉的那台略過，不影響其他台"
    assert out["agg"][("cc", "m")]["input"] == 3


def test_claude_brief_returns_latest_reading(udb):
    udb.execute("INSERT INTO meta VALUES ('claude', ?)", (json.dumps({"labels": {"weekly": "每週", "gone": "沒讀數"}}),))
    for ts, used in ((1000, 10), (2000.4, 20)):
        udb.execute("INSERT INTO quota VALUES ('claude', 'weekly', ?, ?, 5000, 10080)", (ts, used))
    r, = usage._claude_brief(udb)
    assert (r["key"], r["used"], r["minutes"], r["as_of"], r["resets_at"]) == ("weekly", 20, 10080, 2000, usage._iso(5000))


def test_token_rate_defaults():
    assert usage._tok15_out({"tokens": 5, "ts": 0})["minutes"] == 15
    assert usage._tok15_out({"tokens": 5, "minutes": 7, "ts": 0})["minutes"] == 7
    assert usage._tok15_out({"tokens": None}) is None and usage._tok15_out([]) is None


# ── 路由表同步的目的地 ──

def test_routes_target():
    t = routes_sync.Target("u@h:/a/b:c.json", key="k", port="22")
    assert t.path == "/a/b:c.json" and t.dir == "/a" and t.ssh[-2:] == ["--", "u@h"] and "-i" in t.ssh and "-p" in t.ssh
    for bad in (":/x", "h:rel"):
        with pytest.raises(ValueError):
            routes_sync.Target(bad)


# ── 公告欄 ──

def test_versions_page_missing_is_404(monkeypatch):
    monkeypatch.setattr(server, "_ui_html", lambda which, name: None)
    c = TestClient(server.app)
    r = c.get("/board/versions", auth=("tester", "test-board-password-123"), follow_redirects=False)
    if r.status_code in (302, 303, 401):  # 沒登入就先登入
        c.post("/board/login", data={"username": "tester", "password": "test-board-password-123"}, headers={"origin": "http://testserver"})
        r = c.get("/board/versions", follow_redirects=False)
    assert r.status_code == 404 and "尚無版本更新紀錄" in r.text


def test_ui_state_flags_without_any_page(monkeypatch):
    monkeypatch.setattr(server, "_ui_snapshot", lambda which: {"board.html": None})
    monkeypatch.setattr(server, "_ui_stable_rev", lambda s: None)
    monkeypatch.setattr(server, "_ui_targets", lambda rev: {})
    s = server._ui_state()
    assert (s["has_stable"], s["current"], s["can_promote"], s["can_rollback"]) == (False, True, False, False)
    monkeypatch.setattr(server, "_ui_snapshot", lambda which: {"board.html": b"x"})
    assert server._ui_state()["has_stable"] is True
