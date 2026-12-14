"""寫入紀錄（「誰寫了多少」）：write_log.py 單元測試＋公告欄端點。只記中繼資料，不記內文。"""
import datetime as dt
import json

import pytest
from starlette.testclient import TestClient

import server
import write_log as W

TZ = W.TPE
NOW = dt.datetime(2026, 12, 16, 10, 0, tzinfo=TZ)   # 週三
MON = dt.datetime(2026, 12, 14, 0, 5, tzinfo=TZ)    # 本週一
SUN = dt.datetime(2026, 12, 13, 23, 0, tzinfo=TZ)   # 上週日


def test_person_groups_endpoints():
    assert W.person("claude") == W.person("claude-laptop") == "claude"
    assert W.person("hermes-a") == "hermes"
    assert W.person("codex-pc") == "codex-pc" and W.person("codex") == "codex"
    assert W.person("") == "unknown"


def test_record_week_count_and_summary(tmp_path):
    log = W.WriteLog(str(tmp_path / "w" / "writes.jsonl"))
    assert log.record("claude-laptop", "add", "decision", "demo", "1a2b3c4d5e6f", 120, session="board-ui", now=NOW) == 1
    assert log.record("claude-pc", "update", "note", "demo", "abcdef0123", 30, now=NOW) == 2
    assert log.record("claude-laptop", "delete", "status", "x", "deadbeef00", 10, guess="tidy", now=MON) == 3
    log.record("claude-laptop", "add", "note", "old", "00000000", 5, now=SUN)  # 上週：不算本週
    assert log.week_count("claude-pc", now=NOW) == 3 and log.week_count("codex-pc", now=NOW) == 0
    rows = [json.loads(x) for x in (tmp_path / "w" / "writes.jsonl").read_text(encoding="utf-8").splitlines()]
    assert all(set(r) == {"ts", "agent", "session", "guess", "action", "type", "project", "id8", "chars"} for r in rows)
    assert rows[0]["id8"] == "1a2b3c4d"  # 只記前 8 碼與字數，不記內文
    s = log.summary(7, now=NOW, titles={"board-ui": "公告欄"})
    assert s["week_total"] == 3 and s["total"] == 4
    claude = s["people"][0]
    assert claude["who"] == "claude" and claude["week"] == 3
    sess = {x["session"]: x for x in claude["sessions"]}
    assert sess["board-ui"]["title"] == "公告欄" and sess["tidy"]["guessed"] == 1
    assert s["by_action"] == {"add": 2, "update": 1, "delete": 1}


def test_broken_line_and_unwritable_path_do_not_raise(tmp_path):
    p = tmp_path / "writes.jsonl"
    p.write_text('{"ts": "2026-12-16T09:00:00+08:00", "agent": "claude", "action": "add"}\n{"ts": "半行', encoding="utf-8")
    log = W.WriteLog(str(p))
    assert log.week_count("claude", now=NOW) == 1  # 斷電寫一半的半行跳過
    blocked = W.WriteLog(str(tmp_path / "file-not-dir"))
    (tmp_path / "file-not-dir").mkdir()  # 路徑是資料夾，寫不進去
    assert blocked.record("claude", "add", "note", "p", "1", 1, now=NOW) is None


def test_board_endpoint_reports_summary(tmp_path, monkeypatch):
    log = W.WriteLog(str(tmp_path / "writes.jsonl"))
    monkeypatch.setattr(server, "WRITES", log)
    monkeypatch.setattr(server, "_session_names", lambda: {})
    monkeypatch.setattr(server, "BOARD_REV_CHECK", False)
    log.record("claude-laptop", "add", "note", "demo", "1234567890", 3)
    c = TestClient(server.app)
    r = c.get("/board/api/memory-writes?days=7", auth=("tester", "test-board-password-123"))
    assert r.status_code == 200
    data = r.json()
    assert data["enabled"] is True and data["week_total"] == 1 and "claude" in data["known"]


def test_module_is_loaded_by_server():
    assert server.WRITES is not None and server._write_log is W
