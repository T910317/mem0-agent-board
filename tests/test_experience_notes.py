"""經歷區的離線測試。以記憶體資料替代儲存層，公告欄走實際的 ASGI 入口。"""
import copy
import os
import shutil
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from starlette.testclient import TestClient

import server
from experience_store import ExperienceStore, HISTORY_UID, PROFILE_UID, fingerprint


ROOT = Path(__file__).resolve().parents[1]
RID = "aaaaaaaa-1111-2222-3333-bbbbbbbbbbbb"
LINE = "2025-01-02 使用者補充：學陶藝"
BASE = "/board/api/experience"
ADD = f"{BASE}/{RID}/footnote"
REMOVE = ADD + "/remove"
ORIGIN = "http://testserver"
HEADERS = {"Origin": ORIGIN, "Accept": "application/json",
           "X-Board-Rev": server._page_token("stable", (ROOT / "ui/memory.html").read_text(encoding="utf-8"))}


class Records:
    def __init__(self):
        self.rows = {}

    def list(self, uid):
        return copy.deepcopy([row for row in self.rows.values() if row["user_id"] == uid])

    def add(self, uid, actor, text, metadata):
        key = str(len(self.rows) + 1)
        self.rows[key] = {"id": key, "user_id": uid, "memory": text, "metadata": copy.deepcopy(metadata),
                          "agent_id": actor}

    def update(self, key, text, metadata):
        self.rows[key].update(memory=text, metadata=copy.deepcopy(metadata))


def record(text):
    return {"record_id": RID, "content": text, "category": "興趣", "record_kind": "event", "when": "去年",
            "source_refs": [{"demo": 7}], "source_text": ["假資料原句"], "confidence": "自述", "sensitivity": "一般"}


@pytest.fixture
def store(monkeypatch, tmp_path):
    db = Records()
    service = ExperienceStore(db, server.current_agent.get, server._write_lock)
    monkeypatch.setattr(server, "EXPERIENCE", service)
    monkeypatch.setattr(server, "_claims", lambda _: [])
    monkeypatch.setattr(server, "_list_all", lambda: [])
    monkeypatch.setattr(server, "_exp_undo", {})
    monkeypatch.setattr(server, "REVIEW_DIR", str(tmp_path))
    monkeypatch.setattr(server, "UI_DIR", str(tmp_path))
    (tmp_path / "stable").mkdir()
    shutil.copyfile(ROOT / "ui/memory.html", tmp_path / "stable/memory.html")
    token = server.current_agent.set("editor")
    try:
        yield service
    finally:
        server.current_agent.reset(token)


@pytest.fixture
def client(store):
    http = TestClient(server.app, base_url=ORIGIN)
    http.auth = ("tester", "test-board-password-123")
    return http


def seed(store, text):
    """模擬既存舊列，刻意保留原本各種行尾與空白。"""
    return server._as_user(store.add, record(text))


def displayed(client):
    r = client.get(BASE)
    assert r.status_code == 200 and "假資料原句" not in r.text and "source_refs" not in r.text
    return r.json()["items"][0]


@pytest.mark.parametrize("suffix", ["", "\n後記", "\r\n後記\r\n" + LINE + "\r\n"])
def test_update_preserves_tail_and_history(store, suffix):
    tail = "\r\n   " + LINE + "  " + suffix
    before = "原文" + tail
    initial = seed(store, before)
    assert initial["version"] == fingerprint(record(before))
    out = store.update(RID, {"content": "新文"}, initial["version"])
    assert out["content"] == "新文" + tail and out["updated_by"] == "editor"
    assert store.history(RID)[0]["snapshot"]["record"] == record(before)
    assert not store.update(RID, {"content": "新文"}, initial["version"])["changed"]
    with pytest.raises(ValueError, match="Version conflict"):
        store.update(RID, {"category": "美術"}, initial["version"])
    assert store.update(RID, {"content": "另一版" + tail}, out["version"])["content"] == "另一版" + tail


@pytest.mark.parametrize("bad", [LINE, "2025/1/2 本人補充：內容", "正文\n" + LINE + "\n追加",
                                 "正文\n" + LINE.replace("陶藝", "木工"), "正文\n" + LINE + "\n" + LINE, " "])
def test_regular_writes_do_not_create_or_edit_owner_notes(store, bad):
    with pytest.raises(ValueError):
        store.add(record(bad))
    initial = seed(store, "正文\n" + LINE)
    with pytest.raises(ValueError):
        store.update(RID, {"content": bad}, initial["version"])
    with pytest.raises(PermissionError):
        store.edit_note(RID, initial["version"], 1, LINE, 0)
    assert store.history(RID) == []


def test_identical_last_line(store):
    content = "正文\n後記\n" + LINE + "\n後記"
    seed(store, content)
    for incoming in ("正文\n後記", "正文\n後記\n後記", content):
        assert not store.update(RID, {"content": incoming}, "stale")["changed"]
    current = store.list()["items"][0]
    result = store.update(RID, {"category": "學習", "content": "正文\n後記"}, current["version"])
    assert result["content"] == content and result["category"] == "學習"
    assert len(store.history(RID)) == 1


def test_remove_one_matching_line_only(client, store):
    content = "正文\r\n" + LINE + "\r\n後記\n" + LINE + "\n"
    seed(store, content)
    row = displayed(client)
    assert row["text"] == "正文\r\n後記" and row["feet"] == [LINE, LINE]
    target = {"line": LINE, "index": 1, "revision": 1}
    for invalid in ({"line": "寫錯行"}, {"index": 0}, {"index": True}, {"index": -1}, {"revision": True},
                    {"revision": 0}, {"index": None}, {"line": []}):
        assert client.post(REMOVE, json={**target, **invalid}, headers=HEADERS).status_code == 400
    assert store.history(RID) == []
    result = client.post(REMOVE, json=target, headers=HEADERS)
    assert result.status_code == 200 and result.json()["revision"] == 2
    assert store.list()["items"][0]["content"] == "正文\r\n" + LINE + "\r\n後記\n"
    assert client.post(REMOVE, json=target, headers=HEADERS).status_code == 400
    assert store.history(RID)[0]["snapshot"]["record"]["content"] == content


@pytest.mark.parametrize("body", [" ", "", "正文  \n\n", "正文\r"])
def test_blank_body_and_repeated_cycles(client, store, body):
    initial = seed(store, body + ("\r\n" if body.endswith("\r") else "\n") + LINE)
    assert not store.update(RID, {"content": body}, initial["version"])["changed"]
    req = {"revision": 1, "index": 0, "line": LINE}
    response = client.post(REMOVE, headers=HEADERS, json=req)
    assert response.status_code == 200 and store.list()["items"][0]["content"] == body
    versions = {initial["version"], response.json()["version"]}
    for rev in (2, 4):
        result = client.post(ADD, headers=HEADERS, json={"text": "練習", "revision": rev}).json()
        assert result["revision"] == rev + 1 and result["notes"][0]["text"] == "練習"
        undo = client.post(BASE + "/footnote/undo", headers=HEADERS, json={"token": result["undo_token"]}).json()
        assert undo["revision"] == rev + 2 and undo["notes"] == []
        assert undo["version"] == fingerprint([rev + 2, record(body)])
        assert store.list()["items"][0]["content"] == body
        versions.update([result["version"], undo["version"]])
    assert len(versions) == 6 and len(store.history(RID)) == 5
    assert client.post(ADD, headers=HEADERS, json={"text": "舊畫面", "revision": 2}).status_code == 400
    with pytest.raises(ValueError):
        store.add(record("  "))


def test_conflicting_archive_stops_and_error_is_fixed(client, store, monkeypatch):
    initial = seed(store, "原文")
    store.store.add(HISTORY_UID, "editor", "其他內容", {"record_id": RID, "base_version": initial["version"]})
    assert client.post(ADD, headers=HEADERS, json={"text": "補充"}).status_code == 400
    assert store.store.list(PROFILE_UID)[0]["memory"] == "原文"

    def unavailable(*args):
        raise ValueError("測試用內部訊息")

    monkeypatch.setattr(store.store, "list", unavailable)
    for r in (client.get(BASE), client.post(ADD, headers=HEADERS, json={"text": "補充"})):
        assert r.status_code == 400 and "測試用內部訊息" not in r.text


def test_review_import_cannot_make_an_owner_note(store):
    # 草稿裡像「使用者補充」的行會被拿掉（或整筆拒絕），AI 草稿不能冒充本人補充
    for dry in (True, False):
        try:
            server._review_decide("demo", {"dry_run": dry}, {"key": "chatgpt"}, {"label": "手作"},
                                  {"id": "item", "text": "作品\n" + LINE}, "do", "", {})
        except ValueError:
            pass
    assert all("使用者補充" not in str(x) for x in store.list()["items"])


@pytest.mark.skipif(not os.getenv("RT_TEST_BROWSER"), reason="設定 RT_TEST_BROWSER=chrome 後用本機瀏覽器執行")
def test_memory_page(client, store, monkeypatch):
    """所有請求都在進程內交給測試端點或固定回應，不需要啟動網站。"""
    from playwright.sync_api import sync_playwright, expect

    fullwidth = "２０２５-０１-０２ 使用者補充：學陶藝"
    seed(store, " \n" + fullwidth)
    shared = {"id": RID, "memory": "同號共用筆記", "agent_id": "editor",
              "metadata": {"type": "note", "project": "user-profile"}}
    monkeypatch.setattr(server, "_list_all", lambda: [shared])
    posts, errors = [], []

    def handle(route):
        req = route.request
        path = urlsplit(req.url).path
        if req.method == "POST":
            posts.append(path)
        if path == f"/board/api/memory/{RID}/footnote":
            route.fulfill(json={"id": RID, "feet": ["2025-01-02 使用者補充：共用補充"], "undo_token": "demo"})
        elif path == "/board/memory" or path.startswith(BASE):
            response = client.request(req.method, path, content=req.post_data_buffer,
                                      headers={k: v for k, v in req.headers.items()
                                               if k in ("origin", "x-board-rev", "accept", "content-type")})
            route.fulfill(status=response.status_code, body=response.content, headers=dict(response.headers))
        else:
            route.fulfill(status=200, content_type="application/javascript", body="" if "runtime" in path else "{}")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(**({"executable_path": os.environ["RT_TEST_BROWSER"]} if os.path.sep in os.environ["RT_TEST_BROWSER"] else {"channel": os.environ["RT_TEST_BROWSER"]}), headless=True)
        page = browser.new_page(service_workers="block")
        page.set_default_timeout(5000)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("**/*", handle)
        page.goto(ORIGIN + "/board/memory#experience")
        exp = page.locator('#exList [data-fkind="exp"]')
        mem = page.locator('#exList article:not([data-fkind])')
        expect(exp.locator(".foot")).to_contain_text("學陶藝")
        expect(mem).to_contain_text("同號共用筆記")
        exp.locator(".fadd").click()
        exp.locator("textarea").fill("草稿")
        exp.locator(".fremove").click()
        search = page.locator("#exQ")
        search.fill("同號共用")
        expect(exp).to_have_count(0)
        page.wait_for_timeout(4200)
        search.fill("學陶藝")
        expect(exp.locator("textarea")).to_have_value("草稿")
        expect(exp.locator(".fremove")).to_have_text("拿掉")
        exp.locator(".fremove").click()
        assert posts == []
        exp.locator(".fremove").click()
        expect(exp.locator(".foot")).to_have_count(0)
        assert posts == [REMOVE] and store.list()["items"][0]["content"] == " "
        search.fill("")
        exp.locator(".go").click()
        expect(exp.locator(".foot")).to_contain_text("草稿")
        expect(mem.locator(".foot")).to_have_count(0)
        mem.locator(".fadd").click()
        mem.locator("textarea").fill("共用補充")
        # 送出後立刻篩掉該卡，收到回應時畫面上只有同號經歷卡。
        mem.locator(".go").evaluate("""btn => {
            btn.click();
            const search = document.querySelector('#exQ');
            search.value = '草稿';
            search.dispatchEvent(new Event('input'));
        }""")
        expect(mem).to_have_count(0)
        expect(page.locator('#list article .foot')).to_contain_text("共用補充")
        search.fill("共用補充")
        expect(mem.locator(".foot")).to_contain_text("共用補充")
        expect(exp).to_have_count(0)
        search.fill("")
        expect(exp.locator(".foot")).to_contain_text("草稿")
        assert posts == [REMOVE, ADD, f"/board/api/memory/{RID}/footnote"]
        assert not errors
        page.route("**/board/api/experience-notes.js", lambda route: route.fulfill(status=404, body=""))
        page.goto(ORIGIN + "/board/memory?missing=1#experience")
        expect(page.locator("#exList")).to_contain_text("經歷元件載入失敗")
        page.evaluate("location.hash = 'review'")
        expect(page.locator("#rv")).to_be_visible()
        assert not errors
        browser.close()
