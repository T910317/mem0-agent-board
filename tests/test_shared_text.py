"""用純合成文字測共享欄位。測試不送信、不接資料庫。"""
from unittest.mock import Mock
import pytest

import server as app


@pytest.fixture
def isolated(monkeypatch):
    token = app.current_agent.set("claude")
    write = Mock(side_effect=AssertionError("不應寫入測試儲存層"))
    for name in ("_add", "_st_add", "_st_update", "_archive", "_find_memory", "_list_all"):
        monkeypatch.setattr(app, name, write)
    monkeypatch.setattr(app.STORE, "add_once", write)
    monkeypatch.setattr(app, "_route_guard", lambda frm, fs, parts: (parts, []))
    try:
        yield write
    finally:
        app.current_agent.reset(token)


@pytest.mark.parametrize(("field", "call"), [
    ("記憶內文", lambda s: app.memory_add("note", "demo", s)),
    ("記憶內文", lambda s: app.memory_add("decision", "demo", s, operation_id="00000000-0000-4000-8000-000000000001")),
    ("記憶內文", lambda s: app.memory_update("demo-id", s, "v1")),
    ("修改理由", lambda s: app.memory_update("demo-id", "新內容", "v1", reason=s)),
    ("摘要", lambda s: app.project_set_status("demo", s)),
    ("主旨", lambda s: app.message_send("codex", s)),
    ("留言內文", lambda s: app.message_send("codex", "測試", s)),
    ("參考位置", lambda s: app.message_send("codex", "測試", ref=s)),
])
def test_refuses_before_write_and_reports_only_field_and_category(isolated, field, call, capsys):
    marker = "OnlyFixture" + "4126"
    with pytest.raises(ValueError, match=field) as caught:
        call("password=" + marker)
    assert marker not in str(caught.value)
    assert "密碼" in str(caught.value)
    captured = capsys.readouterr()
    assert marker not in captured.out + captured.err
    isolated.assert_not_called()


@pytest.mark.parametrize("text", [
    "文件提到了 token 和 password 欄位",
    "password=********",
    "token: <redacted>",
    'password = os.getenv("DEMO_NAME")',
    "程式碼例子 token = process.env.APP_TOKEN",
    "已交由密碼管理器保管",
    "token_count=123456",
    "commit " + "ab12" * 10,
])
def test_normal_notes_pass_unchanged(text):
    assert app._body(text, "content") == text


def test_normal_message_keeps_original_content(isolated, monkeypatch):
    stored = []
    def capture(uid, actor, text, md):
        stored.append(md)
        return {"id": "demo-message", "metadata": md, "memory": text}
    monkeypatch.setattr(app, "_st_add", capture)
    result = app.message_send("codex", "修改文件", "密碼在密碼管理器", ref="docs/guide.md")
    assert result["sent"] and len(stored) == 1
    assert stored[0]["body"] == "密碼在密碼管理器"
