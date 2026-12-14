"""審核清單的換版保護。使用真實 HTTP 入口、臨時檔與測試清單，不連記憶庫。"""
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

import pytest
import server
from starlette.testclient import TestClient


API = "/board/api/review/"


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "REVIEW_DIR", str(tmp_path / "reviews"))
    monkeypatch.setattr(server, "UI_DIR", str(tmp_path / "ui"))
    monkeypatch.setattr(server, "_list_all", lambda: [])
    monkeypatch.setattr(server, "BOARD_REV_CHECK", True)
    monkeypatch.delenv("REVIEW_REV_STRICT", raising=False)
    page = Path(__file__).parents[1] / "ui" / "memory.html"
    ui = tmp_path / "ui" / "preview"
    ui.mkdir(parents=True)
    (ui / "memory.html").write_bytes(page.read_bytes())
    client = TestClient(server.app)
    client.headers.update({"Origin": "http://testserver", "Accept": "application/json",
                           "X-Board-Rev": server._page_token("preview", page.read_text(encoding="utf-8"))})
    client.auth = ("tester", "test-board-password-123")
    return client


def upload(title="初版", rid="demo", batch=False, **extra):
    items = [{"id": "one", "title": title, "ops": [{"op": "update", "id": "aaaabbbb", "content": "測試"}]},
             {"id": "two", "title": "保留這一項"}]
    tab = {"key": "memory", "label": "筆記", "groups": [{"items": items}]}
    if batch:
        tab["key"] = "chatgpt"
        for item in items:
            item["text"] = item.pop("title")
    body = {"review": {"id": rid, "title": title, "tabs": [tab]}, "dry_run": True, **extra}
    r = TestClient(server.app).post(API + "upload", json=body,
                                    headers={"Authorization": "Bearer test-token-claude-0123456789abcdef0123456789"})
    assert r.status_code == 200, r.text


def read(web):
    r = web.get(API + "demo")
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    return r.json()


def test_changed_review_is_not_applied_until_reread(web, monkeypatch):
    upload()
    old = read(web)["rev"]
    assert len(old) == 64
    upload("第二版")
    current = read(web)
    assert current["rev"] != old
    with monkeypatch.context() as m:
        m.setattr(server, "_review_decide", lambda *args: pytest.fail("換版後不應執行任何決定"))
        r = web.post(API + "demo/act", json={"item": "one", "choice": "do", "rev": old})
    assert r.status_code == 409 and r.json()["code"] == "review_revision_conflict"
    assert read(web) == current
    r = web.post(API + "demo/act", json={"item": "one", "choice": "do", "rev": current["rev"]})
    assert r.status_code == 200 and r.json()["status"] == "done"
    assert read(web)["rev"] == current["rev"]
    assert read(web)["state"]["one"]["status"] == "done"


def test_only_changed_items_lose_decisions(web):
    upload()
    rev = read(web)["rev"]
    for item in ("one", "two"):
        r = web.post(API + "demo/act", json={"item": item, "choice": "skip", "rev": rev})
        assert r.status_code == 200
    upload("新內容")
    assert set(read(web)["state"]) == {"two"}
    assert web.get(API + "list").json()[0]["open"] == 1
    undo = {"item": "two", "token": r.json()["undo_token"], "rev": rev}
    assert web.post(API + "demo/undo", json=undo).status_code == 409
    assert set(read(web)["state"]) == {"two"}
    undo["rev"] = read(web)["rev"]
    assert web.post(API + "demo/undo", json=undo).status_code == 200
    assert read(web)["state"] == {}


def test_done_item_is_not_reopened_by_reupload(web, monkeypatch):
    upload()
    rev = read(web)["rev"]
    assert web.post(API + "demo/act", json={"item": "one", "choice": "do", "rev": rev}).json()["status"] == "done"
    upload("改了標題")
    state = read(web)["state"]
    assert state["one"]["status"] == "done" and state["one"].get("changed_after")
    with monkeypatch.context() as m:
        m.setattr(server, "_review_decide", lambda *args: pytest.fail("已照做的項目不能再執行一次"))
        r = web.post(API + "demo/act", json={"item": "one", "choice": "do", "rev": read(web)["rev"]})
    assert r.status_code != 200


def test_reference_only_change_and_identical_reupload(web, monkeypatch):
    upload(refs={"refs": {"aaaabbbb": {"text": "原參考資料"}}})
    rev = read(web)["rev"]
    for item in ("one", "two"):
        r = web.post(API + "demo/act", json={"item": item, "choice": "skip", "rev": rev})
        assert r.status_code == 200
    monkeypatch.setattr(server, "_now_tw", lambda: "2031-01-01T00:00:00+00:00")
    upload()
    assert read(web)["rev"] == rev
    assert set(read(web)["state"]) == {"one", "two"}
    upload(refs={"refs": {"aaaabbbb": {"text": "修訂版"}}})
    assert read(web)["rev"] != rev
    assert web.post(API + "demo/act", json={"item": "one", "choice": "skip", "rev": rev}).status_code == 409
    assert set(read(web)["state"]) == {"two"}


def test_read_during_replacement_returns_one_consistent_version(web, monkeypatch):
    upload(refs={"refs": {"aaaabbbb": {"text": "甲"}}})
    initial = read(web)
    reading_notes, resume = Event(), Event()

    def wait_for_new_upload():
        reading_notes.set()
        assert resume.wait(5)
        return []

    # 讀完審核檔，正在合併註腳時，另一個使用者已經上傳新版。
    with monkeypatch.context() as m, ThreadPoolExecutor(max_workers=1) as executor:
        m.setattr(server, "_list_all", wait_for_new_upload)
        reading = executor.submit(read, web)
        try:
            assert reading_notes.wait(5)
            upload("第二版", refs={"refs": {"aaaabbbb": {"text": "乙"}}})
        finally:
            resume.set()
        assert reading.result(timeout=5) == initial
    assert read(web)["rev"] != initial["rev"]
    assert read(web)["refs"]["refs"]["aaaabbbb"]["text"] == "乙"


def test_replaced_question_must_be_asked_again(web):
    def question(text):
        item = {"id": "one", "needs_to": "claude", "suggestion": text}
        upload(review={"id": "demo", "tabs": [{"key": "memory", "groups": [{"items": [item]}]}]})

    question("舊提議")
    act = {"item": "one", "choice": "do", "rev": read(web)["rev"]}
    assert web.post(API + "demo/act", json=act).json()["status"] == "waiting"
    question("舊提議")
    assert read(web)["state"]["one"]["status"] == "waiting"
    question("新提議")
    assert read(web)["state"] == {}
    assert web.post(API + "demo/act", json=act).status_code == 409
    act["rev"] = read(web)["rev"]
    assert web.post(API + "demo/act", json=act).json()["status"] == "waiting"
    assert not read(web)["state"]["one"].get("forwarded")


@pytest.mark.parametrize("mode", ["0", "1", "typo"])
def test_legacy_client_and_strict_mode(web, monkeypatch, mode):
    monkeypatch.setenv("REVIEW_REV_STRICT", mode)
    upload()
    act = {"item": "two", "choice": "skip"}
    for bad in ("stale", None, 0):
        assert web.post(API + "demo/act", json={**act, "rev": bad}).status_code == 409
    assert read(web)["state"] == {}
    r = web.post(API + "demo/act", json=act)
    assert r.status_code == (200 if mode == "0" else 409)
    if mode != "0":
        assert read(web)["state"] == {}
        assert web.post(API + "demo/act", json={**act, "rev": read(web)["rev"]}).status_code == 200


@pytest.mark.skipif(not os.environ.get("RT_REVIEW_BROWSER"), reason="設定 RT_REVIEW_BROWSER=chrome 執行離線瀏覽器回歸")
def test_review_page_reread_and_interrupted_batch(web, monkeypatch):
    """瀏覽器送到記憶頁和審核 API 的請求都導到 TestClient，其他路徑一律不外送。"""
    from playwright.sync_api import expect, sync_playwright

    monkeypatch.setenv("REVIEW_REV_STRICT", "1")
    upload()
    upload("整批初版", rid="batch", batch=True)
    first = read(web)["rev"]
    batch = web.get(API + "batch").json()["rev"]
    posts = []
    errors = []

    def serve(route):
        request = route.request
        url = urlsplit(request.url)
        if url.netloc != "testserver" or not (
            url.path.startswith(API) or url.path in ("/board/preview/memory", "/board/api/ui-runtime",
                                                       "/board/api/experience-notes.js")
        ):
            return route.fulfill(status=404, body="")
        headers = {k: v for k, v in request.headers.items() if k in ("origin", "content-type", "x-board-rev")}
        if request.method == "POST":
            assert "x-board-rev" in headers
            posts.append((url.path, request.post_data_json["rev"]))
        response = web.request(request.method, request.url, headers=headers, content=request.post_data)
        if url.path == API + "batch/act" and response.status_code == 200:
            upload("整批新版", rid="batch", batch=True)
        return route.fulfill(status=response.status_code, body=response.content,
                             headers=dict(response.headers))

    with sync_playwright() as p:
        browser = p.chromium.launch(**({"executable_path": os.environ["RT_REVIEW_BROWSER"]} if os.path.sep in os.environ["RT_REVIEW_BROWSER"] else {"channel": os.environ["RT_REVIEW_BROWSER"]}), headless=True)
        page = browser.new_page(service_workers="block")
        page.set_default_timeout(5000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", serve)
        page.goto("http://testserver/board/preview/memory?rv=demo#review")
        expect(page.locator("#rvBanner")).to_contain_text(first[:10])
        page.locator('#card-one [data-act="chg"]').click()
        draft = page.locator("#card-one textarea")
        draft.fill("尚未送出的字")
        upload("第二版")
        page.locator('#card-one [data-act="change"]').click()
        reload_button = page.get_by_role("button", name="重新讀取清單")
        expect(reload_button).to_be_visible()
        expect(draft).to_have_value("尚未送出的字")
        expect(page.locator('#card-two [data-act="skip"]')).to_be_disabled()
        assert read(web)["state"] == {}
        reload_button.click()
        expect(page.locator("#card-one")).to_contain_text("第二版")
        expect(draft).to_have_count(0)
        assert posts == [(API + "demo/act", first)]
        current = read(web)["rev"]
        page.locator('#card-one [data-act="skip"]').click()
        expect(page.locator("#rvDone")).to_contain_text("第二版")
        page.locator("#rvUndo").click()
        expect(page.locator('#card-one [data-act="skip"]')).to_be_enabled()
        assert read(web)["state"] == {}
        assert posts[1:] == [(API + "demo/act", current), (API + "demo/undo", current)]
        page.locator("#rvPick").select_option("batch")
        page.locator('[data-bulk="skip"]').click()
        expect(reload_button).to_be_visible()
        expect(page.locator("#rvBanner")).to_contain_text("已完成 1 條")
        assert posts[3:] == [(API + "batch/act", batch)] * 2
        assert web.get(API + "batch").json()["state"] == {}
        assert not errors
        browser.close()
