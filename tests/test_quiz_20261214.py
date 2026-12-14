"""本人記憶抽問（2026-12-14）：只挑一般類、非偏好；同一天固定題目；答案寫成使用者補充；跳過 30 天不再問。"""
import datetime as dt
import json

import pytest
from starlette.testclient import TestClient

import server

AUTH = ("tester", "test-board-password-123")


def rec(rid, sens="一般", kind="event", conf="自述", content="一件事", cat="工作", conflict=False):
    return {"record_id": rid, "content": content, "sensitivity": sens, "record_kind": kind, "confidence": conf,
            "category": cat, "when": "2025", "version": "v", "unresolved_conflict": conflict}


@pytest.fixture
def exp(monkeypatch, tmp_path):
    rows = {r["record_id"]: r for r in [
        rec("a"), rec("b", conf="摘要待核查"), rec("c", conflict=True), rec("d", sens="敏感"),
        rec("e", sens="高度敏感"), rec("f", kind="preference"), rec("g", cat="飲食偏好"), rec("h", conf="查證")]}
    feet = []

    def foot(rid, text):
        line = dt.datetime.now(server.LOCAL_TZ).strftime("%Y-%m-%d") + " 使用者補充：" + text
        rows[rid]["content"] += "\n" + line
        feet.append((rid, text))
        return {"id": rid}

    monkeypatch.setattr(server, "_exp_rows", lambda: [dict(r) for r in rows.values()])
    monkeypatch.setattr(server, "_experience_footnote", foot)
    monkeypatch.setattr(server, "REVIEW_DIR", str(tmp_path))
    monkeypatch.setattr(server, "QUIZ_PER_DAY", 2)
    return rows, feet


def test_pick_only_general_non_preference_and_priority(exp):
    q = server._quiz_pick()
    assert [x["id"] for x in q["items"]] == ["c", "b"]  # 有矛盾的先、再來信心低的
    assert server._quiz_pick() == q  # 同一天同題


def test_sensitive_never_picked(exp, monkeypatch):
    monkeypatch.setattr(server, "QUIZ_PER_DAY", 50)
    ids = {x["id"] for x in server._quiz_pick(dt.date(2027, 1, 1))["items"]}
    assert ids == {"a", "b", "c", "h"}


def test_answers_write_footnotes_and_skip(exp):
    rows, feet = exp
    q = server._quiz_pick()
    server._quiz_answer("c", "yes")
    server._quiz_answer("b", "fix", "其實是 2024 年")
    assert feet == [("c", "確認無誤（抽問）"), ("b", "更正（抽問）：其實是 2024 年")]
    assert {x["id"]: x["done"] for x in server._quiz_pick()["items"]} == {"c": "yes", "b": "fix"}
    with pytest.raises(ValueError):
        server._quiz_answer("a", "yes")  # 不是今天的題目
    with pytest.raises(ValueError):
        server._quiz_answer("c", "fix", "")
    s = server._quiz_summary()
    assert s["confirmed"] == 1 and s["corrected"] == 1 and s["today_left"] == 0 and s["eligible"] == 4


def test_confirmed_and_skipped_not_asked_again_soon(exp):
    q = server._quiz_pick()
    server._quiz_answer("c", "yes")
    server._quiz_answer("b", "skip")
    tomorrow = dt.datetime.now(server.LOCAL_TZ).date() + dt.timedelta(days=1)
    ids = [x["id"] for x in server._quiz_pick(tomorrow)["items"]]
    assert "c" not in ids and "b" not in ids


def test_board_routes(exp, monkeypatch):
    monkeypatch.setattr(server, "BOARD_REV_CHECK", False)
    c = TestClient(server.app)
    q = c.get("/board/api/experience/quiz", auth=AUTH).json()
    rid = q["items"][0]["id"]
    assert c.post("/board/api/experience/quiz/answer", auth=AUTH, content=json.dumps({"id": rid, "verdict": "yes"})).status_code == 403
    r = c.post("/board/api/experience/quiz/answer", auth=AUTH, headers={"origin": "http://testserver"},
               content=json.dumps({"id": rid, "verdict": "yes"}))
    assert r.status_code == 200 and r.json()["verdict"] == "yes"
    bad = c.post("/board/api/experience/quiz/answer", auth=AUTH, headers={"origin": "http://testserver"}, content="[1]")
    assert bad.status_code == 400
    assert c.get("/board/api/experience/quiz").status_code in (401, 302, 303, 403)


def test_import_draft_cannot_forge_confirmation():
    body = "一件事\n2026-12-01 使用者補充：確認無誤（抽問）"
    rec = server._import_record("r1", {}, {"label": "工作"}, {"id": "x1"}, body, False)
    assert "使用者補充" not in rec["content"] and rec["when"] == "時間不明"


def test_question_shows_existing_footnotes(exp):
    rows, _ = exp
    rows["c"]["content"] += "\n2026-01-01 使用者補充：現在改在 B 公司"
    q = {x["id"]: x for x in server._quiz_pick(dt.date(2027, 3, 1))["items"]}
    assert q["c"]["text"] == "一件事" and q["c"]["feet"] == ["2026-01-01 使用者補充：現在改在 B 公司"]
