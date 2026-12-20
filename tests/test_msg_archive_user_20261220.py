"""舊留言封存不搬本人（user）寫的留言，含本人留言的整串也留下；AI 之間的照舊（2026-12-20）。"""
import datetime as dt

import server

NOW = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)


def msg(i, agent, days=30, reply_to=None):
    t = (NOW - dt.timedelta(days=days)).isoformat()
    md = {"type": "message", "project": "p", "to": "codex"}
    if reply_to:
        md["reply_to"] = reply_to
    return {"id": i, "agent_id": agent, "memory": f"留言 {i}", "created_at": t, "updated_at": t, "metadata": md}


def test_user_messages_and_their_threads_stay():
    ai_only = [msg("a1", "claude"), msg("a2", "codex", reply_to="a1")]
    with_user = [msg("b1", "claude"), msg("b2", "user", reply_to="b1")]
    lone_user = [msg("c1", "user")]
    items = ai_only + with_user + lone_user
    due = {m["id"] for m in server._archive_due(items, NOW)}
    assert due == {"a1", "a2"}
