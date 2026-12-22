"""3.0 發版前總體檢第 2 批（2026-12-22）：寄信、收信、逾期、轉送站、叫醒員。每條對應一個重現過的洞。"""
import datetime as dt
import json
import os
import sys
import time
import types
import uuid
from pathlib import Path

import pytest
import server
import session_lookup

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "relay"))
import dispatch as D  # noqa: E402
import goldfish as G  # noqa: E402
import relay as R  # noqa: E402


class Mem:
    def __init__(self):
        self.rows, self.archive, self.tick = {}, [], 0

    def now(self):
        self.tick += 1  # 每寫一筆往後一秒，先後順序才固定
        return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1) + dt.timedelta(seconds=self.tick)).isoformat()

    def add(self, uid, agent, text, md, *a, **k):
        i, at = str(uuid.uuid4()), self.now()
        self.rows[i] = {"id": i, "memory": text, "metadata": dict(md), "agent_id": agent, "user_id": uid,
                        "created_at": at, "updated_at": at}
        return self.get(i)

    def update(self, i, text, md):
        self.rows[i].update(memory=text, metadata=dict(md))

    def get(self, i):
        return json.loads(json.dumps(self.rows[i])) if i in self.rows else None


@pytest.fixture
def mem(monkeypatch):
    m = Mem()
    live = lambda *a, **k: [m.get(i) for i in m.rows]  # noqa: E731
    monkeypatch.setattr(server, "TOKENS", {f"t-{a}": a for a in ("claude", "codex-a", "codex-b", "gemini", "solo-x")})
    monkeypatch.setattr(server, "_st_add", m.add)
    monkeypatch.setattr(server, "_st_update", m.update)
    monkeypatch.setattr(server, "STORE", types.SimpleNamespace(get=m.get))
    monkeypatch.setattr(server, "_list_all", live)
    monkeypatch.setattr(server, "_list_uid", lambda *a, **k: list(m.archive))
    monkeypatch.setattr(server, "_archived_copies",
                        lambda oid: [a for a in m.archive if a["metadata"]["orig_id"] == oid])
    monkeypatch.setattr(server, "_routes", lambda: {})
    monkeypatch.setattr(server, "ESCALATE_TO", "")
    monkeypatch.delenv("RT_MSG_ACL", raising=False)
    return m


def as_(who):
    server.current_agent.set(who)


def send(who, to, subject="主旨", **kw):
    as_(who)
    return server._first_id(server.message_send(to, subject, **kw)["result"])


def box(who, session="", **kw):
    as_(who)
    return {m["id"]: m for m in server.inbox(session=session, projects="*" if session else "", **kw)}


# ── 寄信 ──
def test_long_blank_run_does_not_freeze():
    t = time.time()
    server._parse_report("現況：" + " " * 200_000 + "x", "codex-a", "")
    assert time.time() - t < 1
    assert server._parse_report("現況： 好了 \n下一步：無", "a", "")["fields"]["status"] == "好了"


def test_ai_cannot_undo_or_overwrite_the_users_close(mem):
    i = send("claude", "codex-a")
    server._close("user", i, "我處理了")
    for act in (lambda: server.message_close(i, "改寫"), lambda: server.message_close(i, "取消", undo=True),
                lambda: server.message_recall(i, "撤回"), lambda: server.message_send("codex-a", "新信", closes=i)):
        as_("claude")
        with pytest.raises(ValueError, match="使用者"):
            act()
    server._recall("user", i, "作廢")
    as_("claude")
    with pytest.raises(ValueError, match="使用者"):
        server.message_recall(i, "恢復", undo=True)
    server._recall("user", i, "", undo=True)
    assert server._closed(mem.get(i)) == {"by": "user", "at": mem.get(i)["metadata"]["closed_at"], "reason": "我處理了"}


def test_undo_recall_restores_close_and_tells_readers_again(mem):
    i = send("claude", "codex-a", needs_action=True)
    as_("codex-a")
    server.message_ack(i)
    as_("claude")
    server.message_recall(i, "寄錯")
    assert i in box("codex-a")          # 叫停手
    server.message_ack(i)
    assert i not in box("codex-a")
    as_("claude")
    server.message_recall(i, "沒寄錯", undo=True)
    assert not box("codex-a")[i]["read"]  # 恢復了，要再看到一次


def test_too_many_closes_is_refused(mem):
    as_("claude")
    with pytest.raises(ValueError, match="10"):
        server.message_send("codex-a", "x", closes=",".join(["a"] * 11))
    assert not mem.rows


def test_auto_never_picks_a_group_of_only_me(monkeypatch, mem):
    seen = {}
    monkeypatch.setattr(server, "_lookup_matches", lambda q, exclude=None: seen.update(ex=exclude) or [])
    monkeypatch.setattr(server, "_lookup_fallback", lambda: "claude")
    server._auto_to("solo-x", "", "p", "s")
    assert "solo" in seen["ex"] and "codex" not in seen["ex"]


def test_archived_threads_are_never_suggested():
    routes = {"1": {"label": "old", "projects": ["nas", "*"], "archived": True}, "2": {"label": "new", "projects": ["nas"]}}
    assert [x["to"] for x in session_lookup.rank("nas", routes, [], ["claude"], "claude")] == ["claude:new"]
    assert session_lookup.navigator(routes) == ""


def test_reply_to_hidden_archived_letter_looks_missing(mem, monkeypatch):
    oid = str(uuid.uuid4())
    mem.archive.append({"id": str(uuid.uuid4()), "memory": "x", "agent_id": "claude", "created_at": mem.now(),
                        "metadata": {"type": "message", "from": "claude", "to": "codex-a", "orig_id": oid}})
    monkeypatch.setenv("RT_MSG_ACL", "on")
    as_("gemini")
    with pytest.raises(ValueError):
        server.message_send("claude", "探", reply_to=oid)
    assert send("codex-a", "claude", reply_to=oid)


# ── 收信與逾期 ──
def _late(mem, i, hours=5, **md):
    due = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    mem.rows[i]["metadata"].update({"due_at": due.isoformat(), **md})


def test_earlier_reply_by_the_escalation_target_does_not_settle_others(mem):
    i = send("claude", "codex-a,codex-b", needs_action=True, due_hours=1, escalate_to="codex-a")
    send("codex-a", "claude", reply_to=i)
    _late(mem, i)
    assert server._escalate_overdue() == [i]
    as_("claude")
    assert server.message_overdue()[0]["owed"] == ["codex-b"]
    send("codex-a", "claude", "我替 b 回", reply_to=i)
    as_("claude")
    assert server.message_overdue() == []


def test_asking_my_own_other_threads_is_owed(mem):
    i = send("claude", "claude", ask_opinion=True, session="a", project="p")
    assert box("claude", "b")[i]["you_owe_opinion"]
    send("claude", "claude:a", "追問", session="a2", reply_to=i)
    assert i not in box("claude", "b") or not box("claude", "b")[i]["you_owe_opinion"]


def test_acl_deputy_can_read_and_reply_but_strangers_cannot(mem, monkeypatch):
    monkeypatch.setenv("RT_MSG_ACL", "on")
    i = send("claude", "codex-a", needs_action=True, due_hours=1, escalate_to="codex-b")
    _late(mem, i)
    as_("codex-b")
    with pytest.raises(ValueError):
        server.message_send("claude", "還沒輪到我", reply_to=i)
    server._escalate_overdue()
    assert send("codex-b", "claude", "代回", reply_to=i)
    j = send("claude", "codex-a", needs_action=True, due_hours=1)
    _late(mem, j)
    as_("gemini")
    assert server.message_overdue(everyone=True) == [] and server.ball_list()["total"] == 0
    as_("codex-a")
    assert [b["id"] for b in server.ball_list()["balls"]] == [j]


def test_one_broken_row_does_not_stop_everyone(mem):
    bad = send("claude", "codex-a", "壞", needs_action=True, due_hours=1)
    ok = send("claude", "codex-a", "好", needs_action=True, due_hours=1, escalate_to="codex-b")
    _late(mem, bad, escalate_level="abc", due_hours="x", escalated_at="?")
    _late(mem, ok)
    naive = send("claude", "codex-a", "沒時區", needs_action=True, due_hours=1)
    mem.rows[naive]["metadata"]["due_at"] = "2026-01-01T00:00:00"
    weird = send("claude", "codex-a", "怪", needs_action=True, due_hours=1)
    mem.rows[weird]["metadata"]["due_at"] = 5
    assert {bad, ok, naive, weird} <= set(box("codex-a"))
    as_("claude")
    assert ok in {x["id"] for x in server.message_overdue()}
    assert ok in server._escalate_overdue()


def test_default_chain_skips_the_sender(mem, monkeypatch):
    monkeypatch.setattr(server, "ESCALATE_TO", "claude,codex-b")
    i = send("claude", "codex-a", needs_action=True, due_hours=1)
    _late(mem, i)
    server._escalate_overdue()
    assert mem.rows[i]["metadata"]["escalated_to"] == "codex-b"


def test_ball_list_understands_groups(mem):
    i = send("claude", "codex", needs_action=True, due_hours=24)  # 自己寫期限的才要回信；系統給的簽收就算接住
    as_("codex-a")
    server.message_ack(i)
    b = server.ball_list(holder="codex-b")["balls"]
    assert [x["id"] for x in b] == [i] and b[0]["read"] == ["codex"]


def test_readers_of_archived_letter_still_see_the_reply(mem):
    i = send("claude", "codex-a", needs_action=True, receipt=True)
    r = send("codex-a", "claude", reply_to=i)
    for x in (i, r):
        row = mem.rows.pop(x)
        mem.archive.append({**row, "id": str(uuid.uuid4()), "metadata": {**row["metadata"], "orig_id": x, "orig_created": row["created_at"], "archived_at": "2026-12-22T00:00:00"}})
    as_("claude")
    got = server.message_readers(i)[0]
    assert got["archived"] and got["recipients"][0]["stage"] == "replied"


# ── 轉送站 ──
def _relay(tmp_path, monkeypatch, msgs, **env):
    routes = tmp_path / "routes.json"
    if not routes.exists():
        routes.write_text("{}")
    monkeypatch.setattr(R, "log", lambda *_: None)
    monkeypatch.setattr(R, "call_inbox", lambda url, tok, session, projects: list(msgs))
    return R.Relay(R.Config({"RT_URL": "http://x", "RT_TOKEN": "t", "RELAY_TOKEN": "r", "ROUTES_FILE": str(routes),
                             "RELAY_DATA": str(tmp_path / "d"), "GRACE_SECONDS": "0", "REPING_SECONDS": "60", **env}))


def _m(i="11111111-1", **kw):
    return {"id": i, "from": "claude", "subject": "s", "text": "x", "needs_action": True, "project": "p", **kw}


@pytest.mark.parametrize("ch", ["\u2028", "\u2029", "\x85", "\x0b"])
def test_odd_line_separators_do_not_blind_the_relay(ch):
    inner = json.dumps([_m(text=f"甲{ch}乙")], ensure_ascii=False)
    raw = "event: message\r\ndata: " + json.dumps(
        {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": inner}]}}, ensure_ascii=False) + "\r\n\r\n"
    assert R.parse_result(raw)[0]["text"] == f"甲{ch}乙"
    assert len(G.R.sse_lines(raw)) == 1


def test_recall_notice_wakes_headless_again(tmp_path, monkeypatch):
    msgs = [_m()]
    rp = _relay(tmp_path, monkeypatch, msgs, RT_EXTRA_TOKENS="codex-a=t2", RELAY_EXTRA_TOKENS="codex-a=t2")
    assert rp.poll_once(now=1000.0) == 1
    rp.ack([rp.take(now=1000.0)[0]["key"]], now=1001.0)
    msgs.clear()
    rp.poll_once(now=1010.0)                       # 讀掉了
    msgs.append(_m(closed={"kind": "recall"}, read=True))
    assert rp.poll_once(now=1020.0) == 1
    assert rp.take(now=1020.0)[0]["recall"] is True


def test_two_routes_with_one_label_share_one_queue(tmp_path, monkeypatch):
    (tmp_path / "routes.json").write_text(json.dumps({"a": {"label": "ui", "projects": ["p"]}, "b": {"label": "ui", "projects": ["q"]}}))
    asked = []
    rp = _relay(tmp_path, monkeypatch, [])
    monkeypatch.setattr(R, "call_inbox", lambda url, tok, session, projects: asked.append(projects) or [_m()])
    rp.poll_once(now=1000.0)
    rp.poll_once(now=1010.0)
    assert asked == ["p,q"] * 2 and len(rp.queue) == 1


def test_relay_survives_damaged_state_and_routes(tmp_path, monkeypatch):
    d = tmp_path / "d"
    d.mkdir()
    (d / "seen.json").write_text('{"ui:1": "x", "ui:2": 5}')
    (d / "queue.json").write_text('[{"key": "k"}, {"key": "k", "label": "ui", "id": "1", "attempts": "x", "queued_at": null}]')
    (d / "wakes.json").write_text('{"ui": 3, "b": ["x", 4]}')
    (d / "pings.json").write_text('{"ui:1": null}')
    (d / "stalled.json").write_text('{"ui:1": {"label": "ui", "id": "1", "stalled_at": "x"}}')
    (tmp_path / "routes.json").write_text("[1]")
    rp = _relay(tmp_path, monkeypatch, [])
    assert rp.seen == {"ui:2": 5.0} and len(rp.queue) == 1 and rp.wakes == {"b": [4.0]} and rp.stalled_list()
    rp.poll_once(now=1000.0)
    assert "路由表" in rp.last_error and len(rp.queue) == 1  # 讀不到路由表：什麼都不清


def test_stalled_letter_is_not_reborn_after_a_month(tmp_path, monkeypatch):
    (tmp_path / "routes.json").write_text(json.dumps({"a": {"label": "ui", "projects": ["p"]}}))
    rp = _relay(tmp_path, monkeypatch, [_m()], MAX_PINGS="1")
    rp.poll_once(now=1000.0)
    rp.ack([rp.take(now=1000.0)[0]["key"]], now=1000.0)
    rp.poll_once(now=2000.0)
    assert rp.stalled
    assert rp.poll_once(now=2000.0 + 40 * 86400) == 0 and rp.poll_once(now=2100.0 + 40 * 86400) == 0


# ── 叫醒員 ──
def _disp(tmp_path, monkeypatch, engine, items):
    monkeypatch.setattr(D, "log", lambda *_: None)
    calls = []
    d = D.Dispatcher(D.Config({"RELAY_URL": "http://x", "RELAY_TOKEN": "r", "DISPATCH_ENGINES": "claude", "ENGINE_CLAUDE": engine,
                               "DISPATCH_STATE": str(tmp_path / "st" / "state.json"), "DISPATCH_WORKDIR": str(tmp_path / "w"),
                               "ENGINE_TIMEOUT": "8"}))

    def http(method, url, body=None, timeout=20):
        calls.append((url.rsplit("/", 1)[-1].split("?")[0], body))
        return {"items": list(items)} if method == "GET" else {"extended": len((body or {}).get("keys", []))}
    monkeypatch.setattr(d, "http", http)
    return d, calls


def _it(**kw):
    return {"key": "ui:1", "label": "ui", "id": "1", "subject": "s", "from": "claude", "text": "x", "needs_action": True, **kw}


def test_background_child_holding_output_is_not_a_timeout(tmp_path, monkeypatch):
    d, calls = _disp(tmp_path, monkeypatch, "sh -c 'cat >/dev/null; sleep 6 & echo done'", [_it()])
    t = time.time()
    d.once()
    assert time.time() - t < 4 and ("ack", {"keys": ["ui:1"]}) in calls


@pytest.mark.parametrize("extra", [{"bounce": "串號不對"}, {"is_codex": True, "session": "0f"}])
def test_letters_for_a_specific_thread_never_start_a_new_ai(tmp_path, monkeypatch, extra):
    d, calls = _disp(tmp_path, monkeypatch, "false", [_it(**extra)])
    monkeypatch.setattr(d, "run_engine", lambda *a: pytest.fail("不該起 AI"))
    d.once()
    assert ("ack", {"keys": ["ui:1"]}) in calls


def test_unwritable_state_takes_no_letters(tmp_path, monkeypatch):
    d, calls = _disp(tmp_path, monkeypatch, "true", [_it()])

    def full(*_a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(D, "save_state", full)
    assert d.once() == 0 and calls == []


def test_state_lost_midway_still_acks(tmp_path, monkeypatch):
    d, calls = _disp(tmp_path, monkeypatch, "true", [_it()])
    real, n = D.save_state, []

    def once_ok(*a):
        n.append(1)
        if len(n) > 1:
            raise OSError(28, "No space left on device")
        return real(*a)
    monkeypatch.setattr(D, "save_state", once_ok)
    assert d.once() == 1 and ("ack", {"keys": ["ui:1"]}) in calls


def test_tries_are_counted_per_recipient(tmp_path, monkeypatch):
    d, _ = _disp(tmp_path, monkeypatch, "false", [])
    st = {"cooldown": {}, "history": [], "tries": {}}
    for _i in range(2):
        d.handle(_it(), st, time.time())
    assert "不再起 AI" in d.handle(_it(), st, time.time())["result"]
    assert d.handle(_it(key="nas:1", label="nas"), st, time.time())["tries"]
