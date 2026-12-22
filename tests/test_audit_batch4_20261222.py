"""3.0 發版前總體檢第 4 批（2026-12-22）：審查單、人格、網頁發布、監控、額度。每條對應一個重現過的洞。"""
import copy
import datetime as dt
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
import monitor
import server
import usage

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "client"))
import collect_grok_usage as grok  # noqa: E402


class Store:
    fail_delete, adds_left = False, None

    def __init__(self):
        self.rows = {}

    def list(self, uid, agent_id=None):
        return copy.deepcopy([r for r in self.rows.values() if r["user_id"] == uid])

    def add(self, uid, agent, text, md):
        if self.adds_left is not None:
            self.adds_left -= 1
            if self.adds_left < 0:
                raise RuntimeError("db down")
        i, now = str(uuid.uuid4()), dt.datetime.now(dt.timezone.utc).isoformat()
        self.rows[i] = {"id": i, "user_id": uid, "agent_id": agent, "memory": text, "metadata": copy.deepcopy(md),
                        "created_at": now, "updated_at": now}
        return copy.deepcopy(self.rows[i])

    def get(self, i):
        return copy.deepcopy(self.rows.get(i))

    def update(self, i, text, md):
        self.rows[i].update(memory=text, metadata=copy.deepcopy(md))

    def delete(self, i):
        if self.fail_delete:
            raise RuntimeError("刪不掉")
        self.rows.pop(i, None)


@pytest.fixture
def db(monkeypatch):
    s = Store()
    monkeypatch.setattr(server, "STORE", s)
    monkeypatch.setattr(server, "LIST_CACHE_S", 0)
    monkeypatch.setattr(server, "TOKENS", {f"t-{a}": a for a in ("claude", "codex", "gemini")})
    monkeypatch.setattr(server, "PERSONA_OWNERS", {"codex": {"alpha"}})
    server._list_invalidate()
    yield s
    server._list_invalidate()


def as_(who, f, *a, **k):
    tok = server.current_agent.set(who)
    try:
        return f(*a, **k)
    finally:
        server.current_agent.reset(tok)


def mails(db):
    return [r["metadata"] for r in db.rows.values() if r["metadata"]["type"] == "message"]


# ── 審查單 ──
def test_unknown_reviewer_leaves_no_ghost_ticket(db):
    with pytest.raises(ValueError):
        as_("claude", server.review_open, "codexx", "題目", mode="context")
    assert not db.rows


def test_long_note_is_kept_and_mail_has_deadline(db):
    t = as_("claude", server.review_open, "codex", "題目", body="甲" * 1500 + "結尾", mode="context")
    got = as_("codex", server.review_list, ticket_id=t["id"])[0]
    assert got["note"].endswith("結尾")
    mail = mails(db)[0]
    assert mail.get("due_at") and "review_verdict" in mail["body"]


def test_reviewers_do_not_overwrite_each_other(db):
    i = as_("claude", server.review_open, "codex,gemini", "題目", mode="context")["id"]
    as_("codex", server.review_verdict, i, "conditional", "長理由" * 100 + "結尾", items="3.5 版要補相容\n2. 加測試")
    with pytest.raises(ValueError):
        as_("gemini", server.review_verdict, i, "pass", "可以", checked="1,2")
    t = as_("gemini", server.review_verdict, i, "pass", "可以")
    assert t["state"] == "conditional" and t["open_items"] == 2
    assert [x["text"] for x in t["items"]] == ["3.5 版要補相容", "加測試"]
    got = as_("claude", server.review_list, ticket_id=i)[0]
    assert got["reasons"]["codex"].endswith("結尾") and got["reasons"]["gemini"] == "可以"
    as_("claude", server.review_fixed, i, "改好了")
    with pytest.raises(ValueError):  # 前一輪的項目，複驗時一定要勾
        as_("gemini", server.review_verdict, i, "pass", "可以")


def test_verdict_counts_as_answer(db):
    i = as_("claude", server.review_open, "codex,gemini", "題目", mode="context")["id"]
    ask = next(r["id"] for r in db.rows.values() if r["metadata"]["type"] == "message")
    owed = lambda: server._owed(db.rows[ask], list(db.rows.values()))  # noqa: E731
    assert owed() == ["codex", "gemini"]
    as_("codex", server.review_verdict, i, "pass", "可以")
    assert owed() == ["gemini"]
    as_("gemini", server.review_verdict, i, "pass", "可以")
    assert not mails(db)[-1].get("due_at")  # 「通過」的通知不用回


def test_author_cannot_fill_in_for_own_other_session(db):
    i = as_("claude", server.review_open, "claude:b,codex", "題目", mode="context", session="a")["id"]
    for s in ("", "a"):
        with pytest.raises(ValueError):
            as_("claude", server.review_verdict, i, "pass", "自己過", session=s)
    assert as_("claude", server.review_verdict, i, "pass", "另一串看過", session="b")["verdicts"] == {"claude:b": "pass"}


# ── 人格 ──
def test_persona_retry_after_failed_cleanup_keeps_current(db):
    put = lambda x: as_("codex", server.persona_put, "alpha", "soul", x)  # noqa: E731
    get = lambda: as_("codex", server.persona_get, "alpha")["text"]  # noqa: E731
    put("AAA")
    db.fail_delete = True
    put("BBB")
    db.fail_delete = False
    put("BBB")
    assert get() == "BBB" and len(db.rows) == 1
    put("CCC")
    db.adds_left = 0
    with pytest.raises(RuntimeError):
        put("DDD")
    assert get() == "CCC"


def test_persona_reads_new_version_while_deletes_keep_failing(db):
    put = lambda x: as_("codex", server.persona_put, "alpha", "soul", x)  # noqa: E731
    put("AAA")
    db.fail_delete = True
    put("BBB")
    put("BBB")
    assert as_("codex", server.persona_get, "alpha")["text"] == "BBB"


def test_persona_long_paragraph_round_trip(db):
    text = "短段\n\n" + "字" * 1700 + "\n\n結尾"
    as_("codex", server.persona_put, "alpha", "soul", text)
    assert as_("codex", server.persona_get, "alpha")["text"] == text
    assert as_("codex", server.persona_put, "alpha", "soul", text)["changed"] is False


# ── 網頁發布 ──
@pytest.fixture
def pub(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("publish_preview_b4", ROOT / "tools" / "publish_preview.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    ui = tmp_path / "ui"
    (ui / "preview").mkdir(parents=True)
    for n, _ in m.PAGES:
        shutil.copy(ROOT / "ui" / n, ui / "preview" / n)
    for k, v in {"ROOT": tmp_path, "PREVIEW": ui / "preview", "STABLE": ui / "stable", "HISTORY": tmp_path / "preview-history",
                 "RECORD": ui / "preview" / "publish-record.json"}.items():
        monkeypatch.setattr(m, k, str(v))
    monkeypatch.setattr(server, "UI_DIR", str(ui))

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["publish_preview.py", "--by", "claude", "--note", "測試", *args])
        m.main()
        return int(m.head_meta((ui / "stable" / "board.html").read_text(encoding="utf-8"), "board", "revision"))

    m.run = run
    return m


SHIPPED = [x for n in ("board", "memory", "versions", "monitor", "usage") for x in (f"--{n}", str(ROOT / "ui" / f"{n}.html"))]


def test_revision_keeps_going_up_after_installing_shipped_pages(pub):
    for _ in range(4):
        last = pub.run()
    assert pub.run(*SHIPPED) == last + 1
    page = (Path(pub.STABLE) / "versions.html").read_text(encoding="utf-8")
    revs = [int(x) for x in re.findall(r'<section class="rel[^"]*" data-rev="(\d+)"', page)]
    assert len(revs) == len(set(revs)) and set(range(last - 2, last + 2)) <= set(revs)
    assert last in [r["rev"] for r in server._ui_state()["rollback_to"]]


def test_opening_board_while_publishing_does_not_undo_it(pub, monkeypatch):
    first = pub.run()
    slow = pub.write_pages
    started = threading.Event()

    def write_pages(folder, snap):
        started.set()
        time.sleep(0.3)
        slow(folder, snap)

    monkeypatch.setattr(pub, "write_pages", write_pages)
    seen = []
    t = threading.Thread(target=lambda: (started.wait(5), seen.append(server._ui_snapshot("stable"))))
    t.start()
    assert pub.run() == first + 1
    t.join()
    assert f'content="{first + 1}"'.encode() in seen[0]["board.html"]


# ── 監控 ──
def collector(tmp_path, clock, **kw):
    base = {"emb_log_dir": "/no", "emb_conf": "/no", "history_db": "/no"}
    return monitor.Collector(db_path=str(tmp_path / "m.db"), now=lambda: clock[0], **{**base, **kw})


def test_old_log_ending_in_half_a_line_does_not_block_newer_files(tmp_path):
    clock = [1_798_000_000.0]
    line = json.dumps({"t": clock[0], "status": 200, "rt": 0.1, "ua": "a:1"})
    (tmp_path / "access-2026-12-20.log").write_text(line + "\n" + line[:20])
    c = collector(tmp_path, clock, emb_log_dir=str(tmp_path))
    assert c.ingest_emb_log() == 1
    (tmp_path / "access-2026-12-21.log").write_text((line + "\n") * 5 + line[:20])
    assert c.ingest_emb_log() == 5
    with open(tmp_path / "access-2026-12-21.log", "a") as f:  # 最新那份的半行會等它補完
        f.write(line[20:] + "\n")
    assert c.ingest_emb_log() == 1


def test_removed_probe_stops_alerting(tmp_path):
    clock = [1_798_000_000.0]
    up = lambda: (True, 1, "")  # noqa: E731
    c = collector(tmp_path, clock)
    c.probes = [("old", "舊服務", up), ("new", "新服務", up)]
    c.probe_nodes()
    clock[0] += 86400
    c = collector(tmp_path, clock)
    c.probes = [("new", "新服務", up)]
    c.probe_nodes()
    assert [n["key"] for n in c.series("24h")["nodes"]] == ["new"]


def test_locked_database_loses_nothing_and_exam_still_runs(tmp_path):
    clock = [dt.datetime(2026, 12, 22, 1, 0, tzinfo=monitor.TZ).timestamp()]
    c = collector(tmp_path, clock)
    q = tmp_path / "q.json"
    q.write_text('[{"q": "x", "a": "y"}]')
    c.questions, c.search_fn, c.eval_sleep = str(q), lambda *a: [], 0
    c.db().execute("PRAGMA busy_timeout=100")
    monitor._queue.clear()
    monitor.record_call("claude", "inbox", 1, True)
    other = sqlite3.connect(c.db_path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    c.tick()
    other.execute("ROLLBACK")
    assert c._eval_running is False
    clock[0] += 86400
    c.tick()
    assert c.db().execute("SELECT count(*) FROM calls_raw").fetchone() == (1,)
    assert c.db().execute("SELECT count(*) FROM eval_daily").fetchone() == (1,)


# ── 額度 ──
@pytest.fixture
def quota(tmp_path):
    old = usage._db if hasattr(usage, "_db") else None
    usage._conn(str(tmp_path / "u.db"))
    yield 1_798_000_000.0
    if old is not None:
        usage._db = old


def test_reset_window_no_longer_warns(quota):
    n = quota
    usage.put({"source": "pc", "providers": [{"id": "claude", "name": "Claude", "windows": [
        {"key": "five_hour", "label": "5 小時", "used": 96, "resets_at": n + 600, "minutes": 300}]}]}, "pc", now=n)
    assert usage.overview(n + 60)["alerts"]
    o = usage.overview(n + 3600)
    assert not o["alerts"] and o["providers"][0]["windows"][0]["remaining"] is None
    assert o["providers"][0]["windows"][0]["reset_passed"] is True


def test_absurd_daily_number_does_not_reject_the_report(quota):
    out = usage.put({"source": "pc", "providers": [{"id": "codex", "windows": [{"key": "w", "used": 5}],
                     "daily": [{"day": "2026-12-22", "total": 1e20}]}]}, now=quota)
    assert "error" not in out


def test_secret_in_receipt_and_hook_refused():
    key = "sk-ant-" + "api03-" + "Ab1" * 20
    with pytest.raises(ValueError):
        server.usage_receipt_report({"day": "2026-12-22", "machine": "pc", "entries": [{"client": "x", "model": key}]})
    with pytest.raises(ValueError):
        server.usage_report({"providers": [{"id": "claude", "hook": {"name": "x", "error": key}}]})


@pytest.mark.parametrize("data", [{"status": "error", "cached": {"usedPercent": 3, "period": "weekly"}},
                                  {"partialFailure": True, "billing": {"config": {"creditUsagePercent": 5, "currentPeriod": {"type": "WEEKLY"}}}}])
def test_grok_error_output_not_read_as_quota(tmp_path, data):
    p = tmp_path / "grok"
    p.write_text("#!/bin/sh\ncat <<'X'\n" + json.dumps(data) + "\nX\n")
    os.chmod(p, 0o755)
    with pytest.raises(ValueError):
        grok.cli_usage(str(p))
