"""公告欄、球帳本、逾期清單：逐封計算只看相關的那幾封（結果跟翻全部一樣），以及系統給的期限簽收就算還清。"""
import datetime as dt
import random
import uuid

import pytest

import server as S

NOW = dt.datetime.now(dt.timezone.utc)
WHO = ["claude", "codex", "claude:nav", "codex:x", "claude,codex", "all", "user", "user,codex"]


def msg(i, frm, to, hours, **md):
    at = (NOW - dt.timedelta(hours=hours)).isoformat()
    return {"id": i, "agent_id": frm, "memory": "內文", "created_at": at, "updated_at": at,
            "metadata": {"type": "message", "from": frm, "to": to, "subject": "主旨", "project": "general", **md}}


def late(hours=5):
    return {"due_at": (NOW - dt.timedelta(hours=hours)).isoformat(), "due_hours": "24"}


def pile(n, seed):
    """一堆亂數信：追問、回追問、別串回、升級信、撤回、結案、審查信都混在裡面。"""
    rnd = random.Random(seed)
    uid = lambda: str(uuid.UUID(int=rnd.getrandbits(128)))
    ticket = uid()
    rows = [{"id": ticket, "agent_id": "claude", "memory": "單", "created_at": NOW.isoformat(),
             "metadata": {"type": "ticket", "verdicts": '{"codex": {"verdict": "pass"}}'}}]
    ids = []
    for i in range(n):
        md = {}
        if rnd.random() < .5:
            md["from_session"] = rnd.choice(["nav", "x"])
        kind = rnd.random()
        if kind < .4:
            md["needs_action"] = "yes"
        elif kind < .6:
            md["ask_opinion"] = "yes"
        elif kind < .8:
            md["receipt"] = "yes"
        if rnd.random() < .6:
            md.update(late(rnd.choice([-3, 5, 90])))
            if rnd.random() < .3:
                md["due_default"] = "yes"
            if rnd.random() < .5:
                md.update(escalate_to="codex:x,claude:nav", escalate_level=rnd.choice(["1", "2"]), escalated_at=NOW.isoformat())
        if rnd.random() < .1:
            md["ref"] = "ticket:" + ticket
        if ids and rnd.random() < .6:
            md["reply_to"] = rnd.choice(ids[-8:])
            if rnd.random() < .2:
                md["escalation_of"] = md["reply_to"]
        if rnd.random() < .1:
            md["closed"] = "yes"
        if rnd.random() < .1:
            md["recalled"] = "yes"
        if rnd.random() < .4:
            md["read_by"] = rnd.choice(["claude", "codex", "codex:x", "claude:nav"])
        ids.append(uid())
        rows.append(msg(ids[-1], rnd.choice(["claude", "codex"]), rnd.choice(WHO), n - i, **md))
    return rows


@pytest.mark.parametrize("seed", range(6))
def test_related_rows_give_the_same_answer_as_all_rows(seed):
    rows = pile(250, seed)
    by_id, replies = S._reply_index(rows)
    active, seen = S._active(rows), set()
    for m in rows:
        few = S._rows_of(m, by_id, replies)
        for f in (lambda it: S._opinions(m, it, active), lambda it: S._owed(m, it, active), lambda it: S._chain_resolved(m, it),
                  lambda it: S._overdue(m, it, NOW, active), lambda it: S._receipt_rows(m, it)):
            assert f(few) == f(rows)
        seen |= {("resolved", S._chain_resolved(m, few)), ("late", bool(S._overdue(m, few, NOW, active)))}
    assert len(seen) == 4  # 每種結果都真的出現過，不是大家都空的


def test_big_board_never_rescans_everything(monkeypatch):
    rows = pile(400, 9)
    monkeypatch.setattr(S, "_list_all", lambda copy=True: rows)
    monkeypatch.setattr(S, "_archived_reply", lambda oid: {"id": oid})
    sizes = []
    for name in ("_repliers", "_opinions"):
        real = getattr(S, name)
        monkeypatch.setattr(S, name, lambda m, items, *a, _r=real: (sizes.append(len(items)), _r(m, items, *a))[1])
    who = S.current_agent.set("claude")
    try:
        S._feed(500)
        S.ball_list()
        S.message_overdue(everyone=True)
        S._receipt_mine()
        S._archive_due(rows, NOW + dt.timedelta(days=30))
    finally:
        S.current_agent.reset(who)
    assert len(sizes) > 400
    assert max(sizes) < 60  # 每封只看自己那一小撮回覆，不是 400 封全翻


def owed(**md):
    m = msg("a" * 8, "claude", "codex", 60, needs_action="yes", **late(), **md)
    return S._owed(m, [m], {"codex"}), S._overdue(m, [m], NOW, {"codex"})


def test_default_deadline_is_settled_by_a_signature():
    assert owed(due_default="yes")[0] == ["codex"]  # 沒人簽收：照樣抓出來
    assert owed(due_default="yes")[1]["owed"] == ["codex"]
    assert owed(due_default="yes", read_by="codex") == ([], None)
    assert owed(due_default="yes", read_by="claude")[0] == ["codex"]  # 寄件人自己簽的不算


def test_deadline_the_sender_wrote_still_needs_a_reply():
    assert owed(read_by="codex")[0] == ["codex"]
    assert owed(read_by="codex")[1]["owed"] == ["codex"]


def test_default_deadline_on_an_opinion_request_still_needs_a_reply():
    m = msg("a" * 8, "claude", "codex", 60, ask_opinion="yes", due_default="yes", read_by="codex", **late())
    assert S._owed(m, [m], {"codex"}) == ["codex"]
