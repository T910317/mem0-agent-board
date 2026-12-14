"""公開版安全修補的補強（審查後修正，2026-11-27）：
- install.sh 的 /health 自我檢查要帶權杖（不帶權杖只回 ok、store_ok，檢查會誤判失敗）
- 錯誤原文：復原、經歷區補充、優先順序（乒乓開關已於 3.0 移除）、審核上傳，都不能把儲存層的原文回給網頁或寫進狀態
- 時間欄位解析失敗時放進網頁的備用字串要跳脫
"""
import os
import re

import pytest
import server
from starlette.testclient import TestClient

client = TestClient(server.app)
AUTH = ("tester", "test-board-password-123")
TOKEN = "test-token-claude-0123456789abcdef0123456789"
ORIGIN = {"Origin": "http://testserver"}
SECRET = "postgresql://rt:S3cretPw@10.9.8.7:5432/rt /srv/data/secret.db"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_install_check_health_sends_token():
    lines = open(os.path.join(ROOT, "install.sh"), encoding="utf-8").read().splitlines()
    check = [i for i, l in enumerate(lines) if l.startswith("check()")]
    assert check, "找不到 check()"
    body = lines[check[0]:check[0] + 20]
    tok_at = next(i for i, l in enumerate(body) if l.strip().startswith("tok=$(grep"))
    health = [i for i, l in enumerate(body) if "/health" in l and "curl" in l]
    assert health, "check() 裡找不到 /health 的 curl"
    assert tok_at < health[0]
    assert 'Authorization: Bearer $tok' in body[health[0]]


def _mk_review(rid, steps):
    os.makedirs(server.REVIEW_DIR, exist_ok=True)
    server._review_write(rid, ".json", {"id": rid, "tabs": []})
    server._review_write(rid, ".state.json", {"it1": {"status": "done", "undo": {"token": "tok", "until": 9e12, "steps": steps}}})


def test_review_undo_does_not_leak_or_store_secret(monkeypatch, capsys):
    monkeypatch.setattr(server, "BOARD_REV_CHECK", False)

    def boom(*a, **k):
        raise RuntimeError(SECRET)
    monkeypatch.setattr(server, "_find_memory", boom)
    _mk_review("r20261127f", [{"op": "update", "id": "a" * 36, "version": "v", "old": {"text": "t", "metadata": {}}}])
    r = client.post("/board/api/review/r20261127f/undo", auth=AUTH, headers=ORIGIN, json={"item": "it1", "token": "tok"})
    assert r.status_code == 400 and SECRET not in r.text and "S3cretPw" not in r.text
    assert "伺服器紀錄" in r.json()["error"]
    monkeypatch.setattr(server, "_list_all", lambda: [])
    g = client.get("/board/api/review/r20261127f", auth=AUTH)
    assert SECRET not in g.text and "S3cretPw" not in g.text
    assert "S3cretPw" in capsys.readouterr().out  # 細節進伺服器紀錄


def test_review_undo_still_shows_own_plain_messages(monkeypatch):
    monkeypatch.setattr(server, "BOARD_REV_CHECK", False)
    _mk_review("r20261127g", [{"op": "exp_add", "id": "abc"}])
    r = client.post("/board/api/review/r20261127g/undo", auth=AUTH, headers=ORIGIN, json={"item": "it1", "token": "tok"})
    assert "經歷區沒有刪除功能" in r.text


def test_review_do_then_revert_failure_does_not_leak(monkeypatch):
    monkeypatch.setattr(server, "BOARD_REV_CHECK", False)

    def boom(*a, **k):
        raise RuntimeError(SECRET)
    monkeypatch.setattr(server, "_find_memory", boom)
    left = server._review_revert([{"op": "update", "id": "a" * 36, "version": "v", "old": {"text": "t", "metadata": {}}}])
    assert left and SECRET not in "".join(left)


def test_experience_footnote_does_not_leak(monkeypatch, capsys):
    monkeypatch.setattr(server, "BOARD_REV_CHECK", False)
    monkeypatch.setattr(server, "_memory_busy", lambda: None)
    monkeypatch.setattr(server, "_exp_find", lambda rid: {"record_id": rid, "content": "old", "version": "v1", "record_revision": 1})

    class St:
        def update(self, *a, **k):
            raise RuntimeError(SECRET)
        edit_note = update
    monkeypatch.setattr(server, "_exp_store", lambda: St())
    rid = next(c for c in ("exp-20261127-abc", "exp_20261127_abc", "a" * 12, "0123456789abcdef", "abc") if server.EXP_ID_RE.match(c))
    r = client.post(f"/board/api/experience/{rid}/footnote", auth=AUTH, headers=ORIGIN, json={"text": "hi"})
    assert SECRET not in r.text and "S3cretPw" not in r.text
    assert "伺服器紀錄" in r.json()["error"]
    assert "S3cretPw" in capsys.readouterr().out


def test_exp_error_keeps_plain_messages():
    assert "密碼" in server._exp_error(RuntimeError("Prohibited input: x"))
    assert "重新整理" in server._exp_error(RuntimeError("Version conflict"))
    assert server._exp_error(ValueError("經歷區找不到這一條")) == "經歷區找不到這一條"


def test_keyerror_priority_does_not_leak(monkeypatch):
    monkeypatch.setattr(server, "BOARD_REV_CHECK", False)

    def boom(*a, **k):
        raise KeyError("internal_column_secret")
    monkeypatch.setattr(server, "_project_priority", boom)
    r = client.post("/board/api/project/priority", auth=AUTH, headers=ORIGIN, json={"project": "x", "priority": 1})
    assert "internal_column_secret" not in r.text
    assert r.status_code == 400


def test_plain_lookuperror_priority_still_shown(monkeypatch):
    monkeypatch.setattr(server, "BOARD_REV_CHECK", False)

    def nf(*a, **k):
        raise LookupError("找不到這個專案")
    monkeypatch.setattr(server, "_project_priority", nf)
    r = client.post("/board/api/project/priority", auth=AUTH, headers=ORIGIN, json={"project": "x", "priority": 1})
    assert r.status_code == 404 and "找不到這個專案" in r.text


def test_pingpong_endpoint_removed(monkeypatch):
    """乒乓開關已移除：舊頁面送來的切換請求不會寫到任何資料。"""
    monkeypatch.setattr(server, "BOARD_REV_CHECK", False)
    assert not hasattr(server, "_project_pingpong")
    r = client.post("/board/api/project/pingpong", auth=AUTH, headers=ORIGIN, json={"project": "x", "on": True})
    assert r.status_code >= 400


def test_review_upload_does_not_leak(monkeypatch, capsys):
    def boom(*a, **k):
        raise OSError(SECRET)
    monkeypatch.setattr(server, "_review_upload", boom)
    r = client.post("/board/api/review/upload", headers={"Authorization": "Bearer " + TOKEN}, json={"review": {}})
    assert r.status_code == 400 and SECRET not in r.text
    assert "S3cretPw" in capsys.readouterr().out


def test_review_upload_still_shows_input_errors():
    r = client.post("/board/api/review/upload", headers={"Authorization": "Bearer " + TOKEN}, json={"review": {}})
    assert r.status_code == 400 and "review 要是清單" in r.text


def test_timestamp_fallback_is_escaped_in_pages(monkeypatch):
    ts = '"><script src=a>'
    m = {"id": "00000000-0000-0000-0000-000000000000", "memory": "[進行中] x", "agent_id": "claude",
         "created_at": ts, "updated_at": ts, "metadata": {"type": "message", "from": "claude", "to": "codex", "subject": "s", "body": "b"}}
    monkeypatch.setattr(server, "_list_all", lambda: [dict(m)])
    for url in ("/board/legacy", "/board/memory"):
        r = client.get(url, auth=AUTH)
        nonce = re.search(r"'nonce-([^']+)'", r.headers["content-security-policy"])[1]
        assert f'<script nonce="{nonce}" src=a>' not in r.text, url
        assert "<script src=a>" not in r.text, url
