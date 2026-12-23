"""各家信箱：每個 AI 積了幾封、欠幾件；一鍵催；寄給退役名字的死信整批結案（可還原）；左側名單的白話名字。"""
import datetime as dt
import json
import uuid
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import server

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = {"origin": "http://testserver", "accept": "application/json"}


@pytest.fixture
def db(monkeypatch):
    rows = []

    def add(uid, agent_id, text, md):
        r = {"id": str(uuid.uuid4()), "user_id": uid, "agent_id": agent_id, "memory": text, "metadata": dict(md),
             "created_at": dt.datetime.now(dt.timezone.utc).isoformat()}
        rows.append(r)
        return r

    def update(mid, text, md):
        for r in rows:
            if r["id"] == mid:
                r["memory"], r["metadata"] = text, dict(md)

    monkeypatch.setattr(server, "TOKENS", {"t1": "claude-chat", "t2": "claude-lab", "t3": "codex", "t4": "gemini"})
    monkeypatch.setattr(server, "ALIAS_SETS", [])
    monkeypatch.setattr(server, "_list_all", lambda *a, **k: [{**r, "metadata": dict(r["metadata"])} for r in rows])
    monkeypatch.setattr(server, "_st_add", add)
    monkeypatch.setattr(server, "_st_update", update)
    server._mailbox_reset()
    yield rows
    server._mailbox_reset()


def mail(db, frm, to, hours_ago=1, **md):
    t = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours_ago)).isoformat()
    m = {"id": str(uuid.uuid4()), "user_id": "ops", "agent_id": frm, "memory": "x", "created_at": t,
         "metadata": {"type": "message", "from": frm, "to": to, "subject": md.pop("subject", "主旨"), "body": "", "read_by": "",
                      "needs_action": "no", "project": "general", **md}}
    db.append(m)
    return m


def box():
    server._mailbox_reset()
    return server._mailbox(server._list_all())


def test_unread_and_owe(db):
    old = mail(db, "codex", "gemini", 50)
    ask = mail(db, "codex", "gemini", 5, needs_action="yes", read_by="gemini:web")
    b = box()["gemini"]
    assert (b["unread"], b["owe"], b["total"]) == (1, 1, 2) and b["oldest"] == old["created_at"]
    mail(db, "gemini", "codex", 1, reply_to=ask["id"], read_by="codex")  # 回了就不欠
    assert box()["gemini"]["owe"] == 0
    old["metadata"]["closed_by"] = "user"
    assert "gemini" not in box()


def test_same_unread_as_inbox(db):
    mail(db, "codex", "claude")          # 群組：兩個 claude 都算
    mail(db, "claude-chat", "all")       # 廣播：自己寄的不算自己的
    mail(db, "codex", "claude-chat:abc")
    mail(db, "gemini", "claude-chat,codex", read_by="claude-chat")
    got = box()
    for who in ("claude-chat", "claude-lab", "codex", "gemini"):
        tok = server.current_agent.set(who)
        try:
            want = len(server.inbox())
        finally:
            server.current_agent.reset(tok)
        assert (got.get(who) or {}).get("unread", 0) == want, who


def test_reviewer_who_gave_verdict_owes_nothing(db):
    t = mail(db, "codex", "gemini")
    t["metadata"] = {"type": "ticket", "verdicts": json.dumps({"gemini": {"verdict": "pass"}})}
    mail(db, "codex", "gemini,claude-lab", needs_action="yes", ref="ticket:" + t["id"])
    b = box()
    assert b["gemini"]["owe"] == 0 and b["claude-lab"]["owe"] == 1


def test_late_only_when_overdue(db):
    past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)).isoformat()
    mail(db, "codex", "gemini", 30, needs_action="yes", due_at=past, due_hours="24")
    mail(db, "codex", "gemini", 3, needs_action="yes")
    assert (box()["gemini"]["owe"], box()["gemini"]["late"]) == (2, 1)


def test_dead_mail_only_when_everyone_retired(db):
    mail(db, "codex", "claude-old:nav")
    mail(db, "codex", "claude-old,gemini")  # 還有活人收：算 gemini 的，不算死信
    b = box()
    assert b["claude-old"]["dead"] and b["claude-old"]["total"] == 1
    assert b["gemini"]["unread"] == 1 and "dead" not in b["gemini"]


def test_mail_from_retired_sender_is_dead_once_read(db):
    """退役名字寄來的：回不了、他也不會來結案。讀過的算死信；還有人沒讀的留給他讀。"""
    ask = mail(db, "old-pc", "gemini", 9, needs_action="yes", ask_opinion="yes", read_by="gemini:web")
    new = mail(db, "old-pc", "gemini", 8, needs_action="yes")
    half = mail(db, "old-pc", "gemini,codex", 7, read_by="gemini")  # 點名的還有一位沒讀
    mail(db, "codex", "gemini", 6, needs_action="yes", read_by="gemini")  # 寄件人還在：照樣欠
    mail(db, "old-pc", "user,gemini", 5, read_by="gemini")  # 也寫給使用者的：可能還在等他決定，不收
    b = box()
    assert b["old-pc"]["dead"] and b["old-pc"]["total"] == 1
    assert (b["gemini"]["unread"], b["gemini"]["owe"]) == (1, 2) and b["codex"]["unread"] == 1

    def inbox():
        tok = server.current_agent.set("gemini")
        try:
            return {m["id"] for m in server.inbox()}
        finally:
            server.current_agent.reset(tok)

    assert inbox() == {ask["id"], new["id"]}
    assert server._mailbox_close_dead("old-pc") == {"done": 1, "failed": 0, "left": 0}
    assert inbox() == {new["id"]} and not half["metadata"].get("closed_by")
    server.TOKENS["t9"] = "old-pc"  # 名字復職：還原得回來，而且變回一般的欠回覆
    assert server._mailbox_close_dead("old-pc", undo=True)["done"] == 1
    assert ask["id"] in inbox() and "old-pc" not in box()


def test_broadcast_from_retired_sender_ignores_offline_readers(db, monkeypatch):
    monkeypatch.setattr(server, "_active", lambda items: {"gemini", "codex"})  # 兩個 claude 沒連線
    m = mail(db, "old-pc", "all", 9, needs_action="yes", read_by="gemini")
    assert "old-pc" not in box()  # 有連線的 codex 還沒讀
    m["metadata"]["read_by"] = "gemini,codex"
    assert box()["old-pc"]["total"] == 1
    assert box()["claude-lab"]["unread"] == 1  # 沒連線的照樣算沒讀，跟他的 inbox 一致
    named = mail(db, "old-pc", "claude-lab,gemini", 9, read_by="gemini")  # 點名寄給沒連線的：等他讀
    assert box()["old-pc"]["total"] == 1 and box()["claude-lab"]["unread"] == 2
    named["metadata"]["read_by"] = ""
    m["metadata"]["read_by"] = ""
    monkeypatch.setattr(server, "_active", lambda items: set())
    assert "old-pc" not in box()  # 一個人都沒讀過的不算


def test_retired_sender_edge_cases(db):
    two = mail(db, "old-pc", "claude-lab:nav,claude-lab:web", 9, read_by="claude-lab:nav")  # 另一串還沒讀
    mail(db, server.CLAIM_WATCHER, "gemini", 8, read_by="gemini")  # 系統寄的提醒：本來就沒有權杖
    mail(db, "codex", "claude-old", 7, read_by="claude-old")  # 在職的人寄給退役名字、對方早讀過：不算
    assert not [k for k, v in box().items() if v.get("dead")]
    two["metadata"]["read_by"] = "claude-lab:nav,claude-lab:web"
    old = mail(db, "claude", "gemini", 6, read_by="gemini")  # 舊名字跟群組同名，一樣沒有權杖
    assert {k: v["total"] for k, v in box().items() if v.get("dead")} == {"old-pc": 1, "claude": 1}
    server._mailbox_close_dead("claude")
    assert old["metadata"]["closed_by"] == "user"


def test_close_dead_in_batches_and_undo(db, monkeypatch):
    monkeypatch.setattr(server, "DEAD_BATCH", 2)
    ids = {mail(db, "codex", "claude-old")["id"] for _ in range(5)}
    keep = mail(db, "codex", "gemini")
    mine = mail(db, "codex", "claude-old", closed_by="user", closed_reason="已完成")
    left = []
    while True:
        r = server._mailbox_close_dead("claude-old")
        left.append(r["left"])
        if not r["left"]:
            break
    assert left == [3, 1, 0] and "claude-old" not in box()
    assert not keep["metadata"].get("closed_by") and len(db) == 7  # 一封都沒刪
    while server._mailbox_close_dead("claude-old", undo=True)["left"]:
        pass
    assert {m["id"] for m in db if not m["metadata"].get("closed_by")} == ids | {keep["id"]}
    assert mine["metadata"]["closed_by"] == "user"  # 本來就結案的不會被一起還原


def test_close_dead_refuses_live(db):
    mail(db, "codex", "gemini")
    for who in ("gemini", "claude-chat", "all", "user", ""):
        with pytest.raises(ValueError):
            server._mailbox_close_dead(who)


def test_group_mail_is_not_dead_but_group_session_is(db):
    """「claude:nav」不會送到整組 claude（inbox 也收不到）；寄給整組的信則由組員處理，收死信不能動到。"""
    group, orphan = mail(db, "codex", "claude"), mail(db, "codex", "claude:nav")
    b = box()
    assert b["claude"]["dead"] and b["claude"]["total"] == 1 and b["claude-chat"]["unread"] == 1
    assert server._mailbox_close_dead("claude") == {"done": 1, "failed": 0, "left": 0}
    assert orphan["metadata"]["closed_by"] == "user" and not group["metadata"].get("closed_by")


def test_undo_still_works_after_name_comes_back(db):
    m = mail(db, "codex", "claude-old")
    server._mailbox_close_dead("claude-old")
    assert server._feed(10)["mailbox_undo"] == {"claude-old": 1}
    server.TOKENS["t9"] = "claude-old"
    assert server._mailbox_close_dead("claude-old", undo=True)["done"] == 1 and not m["metadata"]["closed_by"]
    assert server._feed(10)["mailbox_undo"] == {}


def test_mail_to_two_retired_names_counts_once_and_old_batches_stay_closed(db):
    mail(db, "codex", "claude-old,codex-old")
    old = mail(db, "codex", "claude-old", closed_by="user", closed_reason=server.DEAD_REASON, closed_at="2020-01-01 00:00")
    mail(db, "codex", "")  # 沒有收件人的壞信：不列成沒名字的信箱
    b = box()
    assert sum(x["total"] for x in b.values()) == 1 and "" not in b
    server._mailbox_close_dead("claude-old")
    assert server._feed(10)["mailbox_undo"] == {"claude-old": 1}
    server._mailbox_close_dead("claude-old", undo=True)
    assert old["metadata"]["closed_by"] == "user"


def test_closed_dead_mail_not_archived_until_undo_expires(db):
    m = mail(db, "codex", "claude-old", 24 * 40, needs_action="yes")
    server._mailbox_close_dead("claude-old")
    now = dt.datetime.now(dt.timezone.utc)
    assert not server._archive_due_one(m, now)
    assert server._archive_due_one(m, now + dt.timedelta(days=server.DEAD_UNDO_DAYS + 1))


def test_one_broken_mail_does_not_break_feed(db):
    for bad in ({"from": 5}, {"read_by": ["x"]}, {"mailbox_nudge": ["x"]}, {"closed_by": "user", "closed_reason": ["x"]}):
        mail(db, "codex", "gemini", 24 * 30).setdefault("metadata", {}).update(bad)
    for _ in range(12):
        mail(db, "codex", "gemini")
    server._mailbox_reset()
    assert server._feed(10)["mailbox"]["gemini"]["unread"] >= 12


def test_nudge_once_then_replaces_old(db):
    mail(db, "codex", "gemini", needs_action="yes")
    assert server._mailbox_nudge("gemini")["sent"]
    n = [m for m in db if m["metadata"].get("mailbox_nudge")]
    assert len(n) == 1 and n[0]["metadata"]["from"] == "user" and "1 封沒讀" in n[0]["metadata"]["subject"]
    assert not server._mailbox_nudge("gemini")["sent"]  # 冷卻中不重寄
    assert not server._is_todo(n[0]) and box()["gemini"]["nudged"]
    n[0]["created_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=7)).isoformat()
    assert server._mailbox_nudge("gemini")["sent"]
    n = [m for m in db if m["metadata"].get("mailbox_nudge")]
    assert len(n) == 2 and n[0]["metadata"]["closed_by"] == "user" and "1 封沒讀" in n[1]["metadata"]["subject"]  # 催信不算進數字
    for who in ("claude-old", "codex", "claude"):  # 退役、空信箱、群組
        with pytest.raises(ValueError):
            server._mailbox_nudge(who)


def test_seen_ignores_server_mail_in_old_name(db):
    mail(db, "claude-old", "gemini", 200)
    mail(db, "claude-old", "gemini", 0, escalation_of="x", from_session="overdue-escalate")
    seen = server._last_seen(server._list_all())["claude-old"]
    assert dt.datetime.fromisoformat(seen) < dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=100)


def test_roster_file(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "UI_DIR", str(tmp_path))
    monkeypatch.setattr(server, "_roster_cache", {"mtime": None, "val": {}})
    assert server._roster() == {}
    f = tmp_path / "roster.json"
    f.write_text(json.dumps({"Codex": {"name": "機房的 Codex", "role": "寫程式"}, "_說明": "略", "x": {"name": 3}}), encoding="utf-8")
    assert server._roster() == {"codex": {"name": "機房的 Codex", "role": "寫程式"}}


def test_program_that_never_reads_mail_owes_no_broadcast(db, tmp_path, monkeypatch):
    """名單寫 mail:false 的小程式：寄給全體的信不算它的；別人照欠，點名寄給它的照算。"""
    monkeypatch.setattr(server, "UI_DIR", str(tmp_path))
    monkeypatch.setattr(server, "_roster_cache", {"mtime": None, "val": {}})
    mail(db, "codex", "all", needs_action="yes")
    assert (box()["gemini"]["unread"], box()["gemini"]["owe"]) == (1, 1)
    (tmp_path / "roster.json").write_text(json.dumps({"gemini": {"name": "抄表員", "mail": False}}), encoding="utf-8")
    assert server._roster()["gemini"]["mail"] is False
    b = box()
    assert "gemini" not in b and b["claude-chat"]["owe"] == 1
    assert not server._for_me("all", "gemini") and server._for_me("all", "codex")  # 收件匣、新信提醒跟信箱數字同一套
    mail(db, "codex", "gemini", needs_action="yes")
    assert server._for_me("gemini", "gemini")
    assert box()["gemini"]["owe"] == 1


@pytest.fixture
def web(db, monkeypatch):
    monkeypatch.setattr(server, "BOARD_REV_CHECK", False)
    c = TestClient(server.app, raise_server_exceptions=False)
    anon = c.get("/board/api/mailbox?who=codex", headers={"accept": "application/json"}, follow_redirects=False)
    assert anon.status_code in (302, 303, 401)
    r = c.post("/board/login", data={"u": "tester", "p": "test-board-password-123"}, headers=ORIGIN, follow_redirects=False)
    assert r.status_code in (200, 302, 303), r.text
    return c


def test_http(web, db):
    mail(db, "codex", "claude-old", subject="<b>嗨</b>")
    d = web.get("/board/api/feed", headers={"accept": "application/json"}).json()
    assert d["mailbox"]["claude-old"]["dead"] and d["agents"] == ["claude-chat", "claude-lab", "codex", "gemini"]
    d = web.get("/board/api/mailbox?who=claude-old").json()
    assert d["dead"] and d["rows"][0]["subject"] == "<b>嗨</b>"
    body = {"who": "claude-old"}
    assert web.post("/board/api/mailbox/close-dead", data=body).status_code == 403  # 沒帶來源：跨站擋下
    assert web.post("/board/api/mailbox/close-dead", data=body, headers=ORIGIN).json() == {"done": 1, "failed": 0, "left": 0}
    assert web.post("/board/api/mailbox/nudge", data=body, headers=ORIGIN).status_code == 400


def test_old_pages_cannot_write():
    assert "/board/api/mailbox/nudge".startswith(server._REV_WRITE_PREFIXES)


def test_page_never_puts_mail_text_into_innerhtml():
    page = (ROOT / "ui" / "board.html").read_text(encoding="utf-8")
    seg = page[page.index("function sideRow("):page.index("function keyOf(")]
    assert "innerHTML" not in seg and "html(" not in seg
