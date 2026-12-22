"""議題 #6：寄給整個身分的信，收件人查信時帶了串名（沒給訂閱專案）也要看得到。

2.2.0 會把這種信靜默濾掉，AI 因此以為沒有信。只有 RT_SESSION_SUB_IDS 裡的身分（預設 claude）才依專案分信。"""
import pytest

import server


@pytest.fixture
def seen(monkeypatch):
    monkeypatch.delenv("RT_SESSION_SUB_IDS", raising=False)
    rows = [{"id": f"00000000-0000-4000-8000-00000000000{i}", "user_id": "ops", "agent_id": "codex",
             "memory": subject, "created_at": f"2026-12-22T00:00:0{i}+00:00", "updated_at": None,
             "metadata": {"type": "message", "from": "codex", "to": to, "read_by": "", "subject": subject,
                          "body": "", "project": "misc"}}
            for i, (to, subject) in enumerate([("atri,claude", "身分"), ("atri:daily,claude:daily", "本串"),
                                               ("atri:other,claude:other", "別串"), ("all", "廣播")])]
    monkeypatch.setattr(server, "_inbox_rows", lambda *a, **k: rows)

    def run(who, **kw):
        tok = server.current_agent.set(who)
        try:
            return {m["subject"] for m in server.inbox(**kw)}
        finally:
            server.current_agent.reset(tok)
    return run


def test_identity_mail_visible_with_session(seen):
    assert seen("atri", session="daily") == {"身分", "本串", "廣播"}


def test_without_session_sees_everything(seen):
    assert seen("atri") == {"身分", "本串", "別串", "廣播"}


def test_project_routed_identity_still_filters(seen):
    """依專案分信的身分照舊：沒訂閱 misc 就只看到指名給本串的，訂了才看到其餘的。"""
    assert "身分" not in seen("claude", session="daily")
    assert seen("claude", session="daily", projects="misc") == {"身分", "本串", "廣播"}
