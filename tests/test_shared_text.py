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
    ("審查包", lambda s: app.review_open("codex", "審查", body="說明", packet=s)),
    ("審查說明", lambda s: app.review_open("codex", "審查", body=s, packet="內容")),
    ("標的", lambda s: app.review_open("codex", "審查", target=s, packet="內容")),
    ("判定理由", lambda s: app.review_verdict("t1", "pass", s)),
    ("待改項", lambda s: app.review_verdict("t1", "changes", "理由", items=s)),
    ("修改說明", lambda s: app.review_fixed("t1", note=s)),
    ("審查包", lambda s: app.review_fixed("t1", packet=s)),
    ("撤回理由", lambda s: app.review_withdraw("t1", s)),
    ("結案理由", lambda s: app.message_close("m1", s)),
    ("撤回理由", lambda s: app.message_recall("m1", s)),
    ("刪除理由", lambda s: app.memory_delete("m1", s, "v1")),
    ("還原理由", lambda s: app.memory_restore("t1", s)),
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


@pytest.mark.parametrize("text", [
    "s\u200bk-proj-" + "a8F3kL9pQ2xZ7mN4vB6cD1eR5tY0uI3o",          # 夾零寬字元
    "\uff53\uff4b\uff0dproj-" + "a8F3kL9pQ2xZ7mN4vB6cD1eR5tY0uI3o",  # 全形
    "-----BEGIN PGP PRIVATE KEY BLOCK-----",
    "Authorization: Basic " + "YWRtaW46aHVudGVyMjEyMw==",
    "hf_" + "AbCdEfGhIjKlMnOpQrStUvWxYz012345",
    "sk_live_" + "51Ha8F3kL9pQ2xZ7mN4vB6cD1eR5",
    "DB_PASS=" + "Zx9vQ2mN8kL4",
    '{"credentials":"' + "Tr0ub4dor3xx" + '"}',
    "redis://:" + "hunter2pass" + "@cache:6379",
    "mysql -u root -p" + "S3cretPw db",
    "sshpass -p '" + "hunter2" + "' ssh root@h",
    "aws secret " + "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
])
def test_more_formats_and_obfuscation_are_caught(text):
    assert app.secret_rules.find(text)


@pytest.mark.parametrize("text", [
    "token = getToken()",
    "password = req.body.password",
    "auth_token=request.headers.get('X')",
    "password=hashlib.sha256(pw)",
    "postgres://user:<password>@host/db",
    "postgres://u:${PGPASS}@h/db",
    "bypass = true",
    "mysql -u root -p db",
    "sk-learn 的分類器",
])
def test_code_and_placeholders_are_not_blocked(text):
    assert app.secret_rules.find(text) == []


@pytest.mark.parametrize("text", [
    "password=Kx9.mQ2zLpR",
    "token: ya29.a0AfH6SMBxx1234567890abcdef",
    "gh\x01p_" + "AbCdEfGhIjKlMnOpQrStUvWxYz012345",
    "pass️word=" + "Hunter2024x",
    "password=\x00" + "Hunter2024x",
])
def test_dotted_values_and_invisible_characters_are_caught(text):
    assert app.secret_rules.find(text)


def test_bulletin_refuses_secrets_before_storing(isolated):
    with pytest.raises(ValueError, match="密碼"):
        app._bulletin_text("db 掛了，密碼：" + "Hunter2024", "標題", 200)


def test_old_pattern_lists_use_shared_rules():
    hits = [label for label, rx in app.SECRET_PATTERNS if rx.search("postgres://a:" + "S3cretX" + "@db/x")]
    assert hits
    import experience_store
    with pytest.raises(ValueError):
        experience_store.check_text("hf_" + "AbCdEfGhIjKlMnOpQrStUvWxYz012345")


@pytest.mark.parametrize("text", [
    "token = config.v2.token", "password = settings.db_v2.password", "secret = cfg.s3.secret",
    "token = oauth2.credentials.token", "token = t5.tokenizer", "password: user.v2_password",
])
def test_attribute_paths_with_digits_are_code(text):
    assert app.secret_rules.find(text) == []


@pytest.mark.parametrize("text", [
    "password=" + "Hunter2024x()", "token=" + "abc123def456()",
    "client_secret=" + "GOCSPX.AbCdEf123456789xyz", "api_key=" + "abc123.def456ghiJKL",
])
def test_call_or_dotted_shape_does_not_hide_secrets(text):
    assert app.secret_rules.find(text)


def test_usage_report_non_string_fields_and_window_labels_are_checked(monkeypatch):
    monkeypatch.setattr(app._usage, "put", lambda *a, **k: pytest.fail("不應寫入"))
    tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    for pv in ({"id": "x", "note": ["token=" + tok]}, {"id": "x", "windows": [{"key": "w", "label": tok}]}):
        with pytest.raises(ValueError):
            app.usage_report({"source": "t", "providers": [pv]})


def test_ssh_hosts_with_tokens_are_refused():
    import ssh_keys
    with pytest.raises(ValueError):
        ssh_keys._guard_hosts(["xoxb-1234567890-" + "abcdefghijkl"])
