"""3.0 發版前的版號補強（V4.3 審查 E7、E9，2026-12-11）：
- 帶權杖的 /health 回公開發行號 release 和建置時的提交編號 commit；不帶權杖的看不到
- 公告欄頁面由伺服器補上 <meta name="rt-release">，版本紀錄的提示顯示「圓桌 vX.Y.Z · 公告欄網頁 v…」
- 登入頁、JSON 不會被加上這個標記
"""
import os
import re

import server
from starlette.testclient import TestClient

client = TestClient(server.app)
AUTH = ("tester", "test-board-password-123")
TOKEN = "test-token-claude-0123456789abcdef0123456789"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_release_matches_changelog_heading():
    text = open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8").read()
    top = re.search(r"^## (\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)", text, re.M)  # 預覽版帶 -beta.N 這類後綴
    assert top and top.group(1) == server.RT_RELEASE, "server.py 的 RT_RELEASE 要跟 CHANGELOG 最上面的版號一致"


def test_health_release_only_with_token(monkeypatch):
    monkeypatch.setattr(server.STORE, "ping", lambda: True)
    anon = client.get("/health").json()
    assert "release" not in anon and "commit" not in anon
    authed = client.get("/health", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    assert authed["release"] == server.RT_RELEASE and authed["commit"] == server.RT_COMMIT


def test_board_page_gets_release_meta():
    os.makedirs(os.path.join(server.UI_DIR, "stable"), exist_ok=True)
    with open(os.path.join(ROOT, "ui", "board.html"), encoding="utf-8") as f, \
            open(os.path.join(server.UI_DIR, "stable", "board.html"), "w", encoding="utf-8") as g:
        g.write(f.read())
    r = client.get("/board", auth=AUTH)
    assert r.status_code == 200
    assert r.text.count(f'<meta name="rt-release" content="{server.RT_RELEASE}">') == 1
    assert '<meta name="board-version"' in r.text  # 網頁自己的版號還在，預覽／採用照舊比對


def test_login_page_has_no_release_meta():
    r = TestClient(server.app).get("/board")
    assert 'name="rt-release"' not in r.text


def test_ui_pages_label_release_and_page_version():
    for name in ("board.html", "memory.html", "monitor.html", "usage.html"):
        text = open(os.path.join(ROOT, "ui", name), encoding="utf-8").read()
        assert "'這一頁的版本：'+v" not in text, name
        assert 'meta[name="rt-release"]' in text and "公告欄網頁 " in text, name
