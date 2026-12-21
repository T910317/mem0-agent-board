"""NAS 檔案櫃：信裡只記 filebox:<AI>/<路徑>，入口擋怪路徑，圓桌不收檔、不讀 NAS。"""
import json

import pytest

import filebox
import server

GOOD = "filebox:codex/active/週報 v2, final.pdf"


@pytest.mark.parametrize("raw", [
    "filebox:codex",
    "filebox:claude-chat/archive/2026-12/結果.md",
    "filebox:gemini_pve/a b/c.txt",
    GOOD,
])
def test_good_names(raw):
    assert filebox.parse(raw) == [raw]


@pytest.mark.parametrize("raw, why", [
    ("/volume1/圓桌檔案櫃/codex/a", "filebox:"),
    ("FILEBOX:codex/a", "filebox:"),
    ("filebox:/etc/passwd", "AI 名稱"),
    ("filebox:Codex/a", "AI 名稱"),
    ("filebox:../codex/a", "AI 名稱"),
    ("filebox:codex/../claude/a", ".."),
    ("filebox:codex/./a", ".."),
    ("filebox:codex//a", "空的一層"),
    ("filebox:codex/a/", "空的一層"),
    ("filebox:codex/%2e%2e/a", "%"),
    ("filebox:codex/a\\..\\b", "\\\\"),
    ("filebox:codex/C:/x", ":"),
    ("filebox:codex/a\u202egpj.exe", "看不見"),   # 方向反轉字元
    ("filebox:codex/a\u200bb", "看不見"),         # 零寬空白
    ("filebox:codex/a\x00b", "看不見"),
    ("filebox:codex/ a", "空白"),
    ("filebox:codex/a.", "句點"),
    ("filebox:codex/~root", "~"),
    ("filebox:codex/" + "a" * 121, "每一層"),
    ("filebox:codex/\uff0e\uff0e/claude", ".."),        # 全形 ．．
    ("filebox:codex/a\uff0fb", "斜線"),                  # 全形 ／
    ("filebox:codex/a\u2215b", "斜線"),                  # 除號斜線
    ("filebox:codex/a\uff3cb", "\\\\"),              # 全形 ＼
    ("filebox:codex/a\ufe68b", "\\\\"),              # 小反斜線（折回半形＝\\）
    ("filebox:codex/CON", "保留"),
    ("filebox:codex/nul.txt", "保留"),
    ("filebox:codex/COM1.log", "保留"),
    ("filebox:codex/CON .txt", "保留"),
    ("filebox:codex/conin$", "保留"),
    ("filebox:nul/a", "AI 名稱"),
    ("filebox:codex/x\ufe52", "句點"),                   # 小句點折回半形＝結尾句點
    ("filebox:codex/a\u3164b", "看不見"),
    ("filebox:codex/a\u2800b", "看不見"),
    ("filebox:codex/a\u034fb", "看不見"),
    ("filebox:codex/" + "/".join(["a" * 100] * 3), "太長"),
])
def test_bad_names_rejected(raw, why):
    with pytest.raises(ValueError, match=why):
        filebox.parse(raw)


def test_html_chars_rejected():
    with pytest.raises(ValueError):
        filebox.parse("filebox:codex/<img src=x onerror=alert(1)>.txt")
    assert filebox.loads(json.dumps(["filebox:codex/<b>.txt"])) == []  # 存進去的舊資料也再檢查一次


def test_lines_dedupe_and_limit():
    assert filebox.parse("filebox:a/1\r\n\nfilebox:a/1\nfilebox:b/2") == ["filebox:a/1", "filebox:b/2"]
    with pytest.raises(ValueError, match="最多附 6"):
        filebox.parse("\n".join(f"filebox:a/{i}" for i in range(7)))
    with pytest.raises(ValueError, match="太長"):
        filebox.parse("x" * 5000)


def test_nfc_normalized():
    decomposed = "filebox:codex/cafe\u0301.txt"
    assert filebox.parse(decomposed) == ["filebox:codex/caf\u00e9.txt"]


def test_loads_skips_garbage():
    assert filebox.loads(json.dumps(["filebox:a/x", "../etc", 3])) == ["filebox:a/x"]
    assert filebox.loads("not json") == [] and filebox.loads("") == [] and filebox.loads('{"a":1}') == []


def test_link_needs_safe_template(monkeypatch):
    monkeypatch.delenv("RT_FILEBOX_LINK", raising=False)
    assert filebox.link("filebox:a/x") == ""
    for bad in ("javascript:alert(1)//{path}", "https://nas/no-placeholder", "https://nas/{path}{path}", 'https://nas/"{path}'):
        monkeypatch.setenv("RT_FILEBOX_LINK", bad)
        assert filebox.link("filebox:a/x") == ""
    monkeypatch.setenv("RT_FILEBOX_LINK", "https://nas.example/index.cgi?launchParam=openfile%3D{path}")
    monkeypatch.setenv("RT_FILEBOX_ROOT", "/shared/")
    assert filebox.link("filebox:a/b c.txt") == "https://nas.example/index.cgi?launchParam=openfile%3D%2Fshared%2Fa%2Fb%20c.txt"


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(server, "_list_all", lambda *a, **k: [])


def test_message_stores_files(quiet):
    text, md, _ = server._prepare_message("codex", "claude", "交報告", "", False, "", "", files=GOOD + "\nfilebox:codex/b.txt")
    assert json.loads(md["files"]) == [GOOD, "filebox:codex/b.txt"]
    assert "NAS 檔案：" in text and GOOD in text
    assert server._files({"metadata": md}) == [GOOD, "filebox:codex/b.txt"]


def test_message_without_files_unchanged(quiet):
    _, md, _ = server._prepare_message("codex", "claude", "沒附件", "", False, "", "")
    assert "files" not in md


def test_bad_path_rejects_whole_message(quiet):
    with pytest.raises(ValueError, match=r"\.\."):
        server._prepare_message("codex", "claude", "x", "", False, "", "", files="filebox:codex/../../etc/shadow")


def test_secret_in_path_rejected(quiet):
    with pytest.raises(ValueError, match="密碼或金鑰"):
        server._prepare_message("codex", "claude", "x", "", False, "", "",
                                files="filebox:codex/ghp_0123456789abcdefghijABCDEFGHIJ0123456789.txt")


def test_filebox_page_escapes_and_only_http_links(monkeypatch):
    evil = "filebox:codex/R&D's.txt"  # < > " 入口就擋了；剩下的 & ' 要靠跳脫
    msg = {"id": "m1", "created_at": "2026-12-22T00:00:00Z",
           "metadata": {"type": "message", "from": "codex", "to": "claude", "subject": "<b>hi</b>",
                        "files": json.dumps([evil, "filebox:claude/a.txt"])}}
    monkeypatch.setattr(server, "_list_all", lambda *a, **k: [msg])
    monkeypatch.delenv("RT_FILEBOX_LINK", raising=False)
    rows = server._filebox_rows()
    assert [r["name"] for r in rows] == [evil, "filebox:claude/a.txt"]
    page = server._filebox_page(rows)
    assert "R&amp;D&#x27;s.txt" in page and "R&D's" not in page and "<b>hi" not in page and "&lt;b&gt;hi" in page
    assert "開 NAS</a>" not in page  # 沒設網址就不給連結
    monkeypatch.setenv("RT_FILEBOX_LINK", "https://nas.example/?p={path}")
    page = server._filebox_page(server._filebox_rows())
    assert 'href="https://nas.example/?p=%2F' in page and 'rel="noopener noreferrer"' in page


def test_recalled_messages_hidden(monkeypatch):
    msg = {"id": "m1", "metadata": {"type": "message", "from": "codex", "files": json.dumps(["filebox:codex/a"]),
                                    "closed_kind": "recall", "closed_by": "codex", "closed_at": "x", "closed_reason": "錯"}}
    monkeypatch.setattr(server, "_list_all", lambda *a, **k: [msg])
    monkeypatch.setattr(server, "_closed", lambda m: {"by": "codex"})
    assert server._filebox_rows() == []


def test_operation_id_replay_with_files(monkeypatch):
    """同一個 operation_id 帶同樣的 files 重送只寄一封；files 不同就是改內容，要拒絕。"""
    seen = {}

    def replay(uid, me, key, fp):
        return seen.get(key, {}).get(fp) or (seen.get(key) and (_ for _ in ()).throw(ValueError("同號改內容")))
    calls = []
    monkeypatch.setattr(server.STORE, "message_replay", replay, raising=False)
    import uuid
    key = str(uuid.uuid4())
    fps = []
    real = server.hashlib.sha256

    def spy(b=b""):
        fps.append(b)
        return real(b)
    monkeypatch.setattr(server.hashlib, "sha256", spy)
    for files in ("filebox:codex/a.txt", "filebox:codex/a.txt", "filebox:codex/b.txt", ""):
        try:
            server.message_send("claude", "x", files=files, operation_id=key)
        except Exception:
            pass
    reqs = [json.loads(b) for b in fps if isinstance(b, bytes) and b.startswith(b"[")]
    assert reqs[0] == reqs[1] and reqs[0] != reqs[2] and reqs[3] == reqs[0][:-1]


def test_archived_messages_still_listed(monkeypatch):
    live = {"id": "m1", "created_at": "2026-12-22T00:00:00Z",
            "metadata": {"type": "message", "from": "codex", "files": json.dumps(["filebox:codex/new.txt"])}}
    old = {"id": "a1", "created_at": "2026-12-30T00:00:00Z",
           "metadata": {"type": "message", "from": "claude", "files": json.dumps(["filebox:claude/old.txt"]),
                        "orig_id": "m0", "orig_created": "2026-12-01T00:00:00Z"}}
    dup = dict(old, id="a2", created_at="2026-12-31T00:00:00Z")
    monkeypatch.setattr(server, "_list_all", lambda *a, **k: [live])
    monkeypatch.setattr(server, "_list_uid", lambda uid: [dup, old] if uid == server.MSG_ARCHIVE_UID else [])
    rows = server._filebox_rows()
    assert [(r["name"], r["created"]) for r in rows] == [("filebox:codex/new.txt", "2026-12-22T00:00:00Z"),
                                                         ("filebox:claude/old.txt", "2026-12-01T00:00:00Z")]


def test_archive_failure_does_not_break_page(monkeypatch):
    monkeypatch.setattr(server, "_list_all", lambda *a, **k: [])
    monkeypatch.setattr(server, "_list_uid", lambda uid: (_ for _ in ()).throw(RuntimeError("down")))
    assert server._filebox_rows() == []


def test_recalled_live_beats_stale_archive_copy(monkeypatch):
    """封存存了副本、還沒刪原信時原信被撤回：檔案櫃要照原信的撤回狀態，不能從副本冒回來。"""
    live = {"id": "m1", "metadata": {"type": "message", "from": "codex", "files": json.dumps(["filebox:codex/a"]),
                                     "closed_kind": "recall"}}
    copy = {"id": "a1", "metadata": {"type": "message", "from": "codex", "files": json.dumps(["filebox:codex/a"]),
                                     "orig_id": "m1"}}
    monkeypatch.setattr(server, "_list_all", lambda *a, **k: [live])
    monkeypatch.setattr(server, "_list_uid", lambda uid: [copy])
    monkeypatch.setattr(server, "_closed", lambda m: {"by": "codex"} if m is live else None)
    assert server._filebox_rows() == []
