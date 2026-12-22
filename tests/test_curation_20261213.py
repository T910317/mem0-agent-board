"""記憶自動整理＋成長報表（2026-12-13）：
- 指紋去掉時間戳、[筆記] 標籤、使用者註腳後才比
- 一字不差：同專案留最早那筆；近乎重複：同作者同專案 7 天內，留新的（多半是更正版）、舊的丟回收桶
- 鎖定（使用者註腳、user 寫的、還原過的）永遠不碰；自稱定案的改送人看
- 過期流水帳：同批 ≥10 筆、超過 30 天、專案 30 天沒動
- 每輪上限，超過的留到下一輪（不丟給人）
- 演練模式不刪任何東西；自動模式丟回收桶，記憶頁還原鈕救得回來，救回來的下一輪不再碰
- 復原率太高自動退回演練
"""
import datetime as dt
import json
import os
import uuid

import pytest
from starlette.testclient import TestClient

import curation as C
import server

NOW = dt.datetime(2026, 12, 13, 12, 0, tzinfo=dt.timezone.utc)
AUTH = ("tester", "test-board-password-123")


def mem(text, agent="codex", project="p", type_="note", days_ago=1, **md):
    t = (NOW - dt.timedelta(days=days_ago)).isoformat()
    return {"id": str(uuid.uuid4()), "agent_id": agent, "memory": text, "created_at": t, "updated_at": t,
            "metadata": {"type": type_, "project": project, **md}}


# ---------- 純函式 ----------
def test_fingerprint_ignores_stamp_tag_and_footnote():
    a = "[筆記] 2026-12-01 10:00 VM219 轉送站換 1.1.0"
    b = "[筆記] 2026-12-03T22:15:09 VM219   轉送站換 1.1.0\n2026-12-04 使用者補充：對"
    assert C.fingerprint(a) == C.fingerprint(b)
    assert C.fingerprint(a) != C.fingerprint("[筆記] 2026-12-01 10:00 VM219 轉送站換 1.2.0")


def test_exact_duplicate_keeps_earliest():
    old = mem("[筆記] 2026-12-01 10:00 同一句話", days_ago=10)
    new = mem("[筆記] 2026-12-11 10:00 同一句話", agent="claude", days_ago=2)
    p = C.plan([new, old], now=NOW)
    assert [x["id"] for x in p["auto"]] == [new["id"]]
    assert p["auto"][0]["keep"] == old["id"]


def test_exact_duplicate_other_project_not_touched():
    a = mem("同一句話", project="a")
    b = mem("同一句話", project="b")
    assert C.plan([a, b], now=NOW)["auto"] == []


def test_near_duplicate_same_author_within_window():
    base = "轉送站 1.1.0 已經在 VM219 上線，快照 pre-relay110-20261213，測試信通過，路由表同步成本機版"
    old = mem(base, days_ago=3)
    new = mem(base + "。", days_ago=1)
    far = mem(base + "！", days_ago=20)
    p = C.plan([old, new, far], now=NOW)
    ids = {x["id"] for x in p["auto"]}
    assert old["id"] in ids and new["id"] not in ids and far["id"] not in ids  # 留新的（多半是更正版），丟舊的
    assert p["auto"][0]["keep"] == new["id"]
    other = mem(base + "。", agent="claude", days_ago=1)
    assert C.plan([old, other], now=NOW)["auto"] == []  # 不同作者不算近乎重複


def test_locked_never_touched_even_as_duplicate():
    a = mem("同一句話", days_ago=5)
    b = mem("同一句話\n2026-12-12 使用者補充：保留", days_ago=1)
    c = mem("同一句話", agent="user", days_ago=2)
    d = mem("同一句話", days_ago=1, restored_from="t1", orig_created=(NOW - dt.timedelta(days=30)).isoformat())
    p = C.plan([a, b, c], now=NOW)
    touched = {x["id"] for x in p["auto"] + p["human"]}
    assert not touched & {b["id"], c["id"]}
    assert a["id"] in touched  # 鎖定那筆當保留的，普通那筆才是重複
    p = C.plan([a, d], now=NOW)  # 救回來過的那組整組不碰
    assert p["auto"] == [] and p["human"] == []


def test_claimed_goes_to_human():
    old = mem("12/13 使用者決定：放公開庫", days_ago=3)
    new = mem("12/13 使用者決定：放公開庫", days_ago=1)
    dec = [mem("決定 A", type_="decision", days_ago=3), mem("決定 A", type_="decision", days_ago=1)]
    p = C.plan([old, new] + dec, now=NOW)
    assert p["auto"] == []
    assert {x["id"] for x in p["human"]} == {new["id"], dec[1]["id"]}


def test_stale_log_batch():
    batch = [mem(f"【金魚結果 {chr(65 + i)}】 判定：PASS 第 {i} 塊", project="audit", days_ago=40) for i in range(12)]
    for i, m in enumerate(batch):
        m["created_at"] = m["updated_at"] = (NOW - dt.timedelta(days=40, minutes=i)).isoformat()
    p = C.plan(batch, now=NOW)
    assert len(p["auto"]) == 12 and all(x["rule"] == "stale_log" for x in p["auto"])
    alive = batch + [mem("專案還在動", project="audit", days_ago=2)]
    assert C.plan(alive, now=NOW)["auto"] == []  # 專案最近有動靜就不算過期
    few = batch[:5]
    assert C.plan(few, now=NOW)["auto"] == []  # 不到 10 筆不算流水帳


def test_cap_carries_to_next_round(monkeypatch):
    monkeypatch.setitem(C.RULES, "max_auto", 3)
    rows = [mem("同一句話", days_ago=10 - i) for i in range(6)]
    p = C.plan(rows, now=NOW)
    assert len(p["auto"]) == 3 and p["carry"] == 2 and p["human"] == []


def test_stats_curve_and_spike():
    rows = [mem(f"第 {i} 筆不一樣的內容", agent="codex-mini", days_ago=0) for i in range(15)]
    rows += [mem("舊的", agent="claude", days_ago=30), mem("舊的", agent="claude", days_ago=29)]
    rows.append(mem("進度", type_="status"))
    trash = [{"id": "t1", "metadata": {"type": "memory_trash", "at": NOW.isoformat(), "reason": "自動整理 x：重複",
                                       "restored_by": "user", "restored_id": "r1"}}]
    s = C.stats(rows, trash, now=NOW, weeks=8, archive_cap=10000)
    assert s["total"] == 17 and s["by_type"] == {"note": 17}
    assert len(s["curve"]) == 8 and s["curve"][-1]["note"] == 15 and s["curve"][-1]["auto_deleted"] == 1
    spike = {a["agent"]: a["spike"] for a in s["agents"]}
    assert spike["codex-mini"] is True and spike["claude"] is False
    assert s["dup_count"] == 1
    assert s["curation"] == {"auto_deleted": 1, "user_restored": 1, "undo_rate": None}  # 不到 20 筆不算復原率


# ---------- 接上伺服器 ----------
@pytest.fixture
def db(monkeypatch, tmp_path):
    rows = []

    def add(uid, agent_id, text, md):
        t = dt.datetime.now(dt.timezone.utc).isoformat()
        r = {"id": str(uuid.uuid4()), "user_id": uid, "agent_id": agent_id, "memory": text, "metadata": dict(md),
             "created_at": t, "updated_at": t}
        rows.append(r)
        return r

    def update(mid, text, md):
        for r in rows:
            if r["id"] == mid:
                r["memory"], r["metadata"] = text, dict(md)

    def delete(mid):
        rows[:] = [r for r in rows if r["id"] != mid]

    def lst(uid, *a, **k):
        return [{**r, "metadata": dict(r["metadata"])} for r in rows if r["user_id"] == uid]

    live = (server.USER_ID, server.OPS_UID)
    monkeypatch.setattr(server, "_list_all", lambda *a, **k: [{**r, "metadata": dict(r["metadata"])}
                                                               for r in rows if r["user_id"] in live])
    monkeypatch.setattr(server, "_list_uid", lst)
    monkeypatch.setattr(server, "_st_add", add)
    monkeypatch.setattr(server, "_st_update", update)
    monkeypatch.setattr(server, "_st_delete", delete)
    monkeypatch.setattr(server, "REVIEW_DIR", str(tmp_path))
    monkeypatch.setattr(server, "CURATE_MODE", "dry")
    return rows


def _seed(db, text, agent="codex", project="p", type_="note", days_ago=1, **md):
    m = mem(text, agent=agent, project=project, type_=type_, days_ago=days_ago, **md)
    m["user_id"] = server.USER_ID
    db.append(m)
    return m


def test_dry_run_deletes_nothing_and_uploads_list(db):
    a = _seed(db, "同一句話", days_ago=5)
    b = _seed(db, "同一句話", days_ago=1)
    r = server._curate_run()
    assert r["mode"] == "dry" and r["auto"] == 1
    assert {x["id"] for x in server._list_all()} == {a["id"], b["id"]}
    lst = server._review_list()
    assert lst[0]["id"] == r["review_id"] and lst[0]["dry_run"] is True
    data = server._review_get(r["review_id"])["data"]
    ro = data["tabs"][0]["groups"][1]
    assert ro["readonly"] and ro["items"][0]["memory_id"] == b["id"]


def test_auto_mode_trashes_and_restore_button_brings_back(db, monkeypatch):
    monkeypatch.setattr(server, "CURATE_MODE", "auto")
    monkeypatch.setattr(server, "BOARD_REV_CHECK", False)  # 舊版頁面守門另有測試
    a = _seed(db, "同一句話", days_ago=5)
    b = _seed(db, "同一句話", days_ago=1)
    h = _seed(db, "使用者決定：同一句", days_ago=5)
    _seed(db, "使用者決定：同一句", days_ago=1)
    r = server._curate_run()
    assert r["mode"] == "auto" and r["auto"] == 1 and r["human"] == 1
    alive = {x["id"] for x in server._list_all()}
    assert b["id"] not in alive and a["id"] in alive and h["id"] in alive
    trash = server.memory_trash()
    assert trash[0]["memory_id"] == b["id"] and trash[0]["reason"].startswith("自動整理 ")
    assert trash[0]["deleted_by"] == C.CURATOR
    data = server._review_get(r["review_id"])["data"]
    tid = data["tabs"][0]["groups"][1]["items"][0]["trash_id"]
    c = TestClient(server.app)  # 不用 with：不啟動 MCP 的 lifespan（只能跑一次，會害到別的測試）
    bad = c.post("/board/api/memory/restore", auth=AUTH, headers={"origin": "http://testserver"}, content="{壞")
    assert bad.status_code == 400
    nologin = c.post("/board/api/memory/restore", headers={"origin": "http://testserver"},
                     content=json.dumps({"trash_id": tid}))
    assert nologin.status_code in (401, 403)
    res = c.post("/board/api/memory/restore", auth=AUTH, headers={"origin": "http://testserver"},
                 content=json.dumps({"trash_id": tid}))
    assert res.status_code == 200, res.text
    st = c.get("/board/api/memory/stats", auth=AUTH).json()
    assert st["enabled"] and st["curation"]["user_restored"] == 1
    back = [x for x in server._list_all() if (x["metadata"] or {}).get("restored_from") == tid]
    assert len(back) == 1
    assert server._curate_run()["skipped"] is True  # 同一週不跑第二次
    r2 = server._curate_run(force=True)  # 救回來的那筆（和它的雙胞胎）下一輪不再碰
    assert r2["auto"] == 0
    kept = server._review_get(r2["review_id"])["data"]["tabs"][0]["groups"][1]["items"]
    assert [x["trash_id"] for x in kept] == [tid]  # 同週重跑：上一輪丟掉的卡片和還原鈕還在


def test_restore_endpoint_refuses_non_auto_trash(db):
    m = _seed(db, "手動刪的")
    tok = server.current_agent.set("claude")
    try:
        t = server.memory_delete(m["id"], "手動", server._version(m["memory"]))["trash_id"]
    finally:
        server.current_agent.reset(tok)
    with pytest.raises(ValueError):
        server._curate_restore(t)


def test_high_undo_rate_falls_back_to_dry(db, monkeypatch):
    monkeypatch.setattr(server, "CURATE_MODE", "auto")
    monkeypatch.setitem(C.RULES, "undo_min_sample", 2)
    for i in range(2):
        db.append({"id": f"t{i}", "user_id": server.ARCHIVE_UID, "agent_id": C.CURATOR, "memory": "{}",
                   "created_at": NOW.isoformat(), "metadata": {"type": "memory_trash", "reason": "自動整理 x：重複",
                                                               "at": NOW.isoformat(), "restored_by": "user", "restored_id": f"r{i}"}})
    a = _seed(db, "同一句話", days_ago=5)
    b = _seed(db, "同一句話", days_ago=1)
    r = server._curate_run()
    assert r["mode"] == "dry"
    assert {x["id"] for x in server._list_all()} >= {a["id"], b["id"]}
    assert server._curate_mode()["forced"] is True
    assert any((x["metadata"] or {}).get("to") == "user" for x in server._list_all())


def test_memory_stats_tool(db):
    _seed(db, "一筆")
    s = server.memory_stats(4)
    assert s["total"] == 1 and len(s["curve"]) >= 4 and s["mode"]["mode"] == "dry"


# ---------- 匯入工具 ----------
def _imp():
    import importlib.util
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = importlib.util.spec_from_file_location("memory_import", os.path.join(root, "tools", "memory_import.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_import_triage(tmp_path):
    M = _imp()
    f = tmp_path / "in.jsonl"
    f.write_text("\n".join([
        json.dumps({"text": "[筆記] 喜歡繁體中文", "date": "2026-01-02", "project": "My Prefs"}),
        json.dumps({"text": "喜歡繁體中文", "date": "2026-03-04", "project": "My Prefs"}),
        json.dumps({"text": "使用者決定：放公開庫"}),
        json.dumps({"text": "api_key = sk-abcdefghijklmnop"}),
        json.dumps({"text": "x" * 1200}),
        "純文字一行",
        "{壞掉的",
    ]), encoding="utf-8")
    existing = [{"id": "e1", "memory": "[筆記] 2025-01-01 10:00 純文字一行", "metadata": {"project": "imported"}}]
    rows = M.triage(M.read_rows(str(f)), existing)
    lanes = [r["lane"] for r in rows]
    assert lanes == ["add", "skip", "human", "blocked", "human", "skip", "bad"]
    assert rows[0]["text"].startswith("2026-01-02 喜歡") and rows[0]["project"] == "my-prefs"
    assert rows[0]["operation_id"] == M.triage(M.read_rows(str(f)), [])[0]["operation_id"]  # 重跑同一個 id
    assert "直接匯入：1 筆" in M.report(rows)


def test_decision_batch_never_auto():
    rows = [mem(f"【會議結論 {i}】使用者決定第 {i} 件事", project="m", type_="decision", days_ago=40) for i in range(12)]
    for i, m in enumerate(rows):
        m["created_at"] = m["updated_at"] = (NOW - dt.timedelta(days=40, minutes=i)).isoformat()
    p = C.plan(rows, now=NOW)
    assert p["auto"] == []


def test_near_duplicate_with_different_numbers_goes_to_human():
    base = "資料庫連線設定：主機 db，使用者 roundtable，資料庫 roundtable，逾時三十秒，重試三次，連接埠 {}"
    old = mem(base.format(5432), days_ago=3)
    new = mem(base.format(5433), days_ago=1)
    p = C.plan([old, new], now=NOW)
    assert p["auto"] == [] and [x["id"] for x in p["human"]] == [old["id"]]


def test_imported_batch_not_log_or_near():
    rows = [mem(f"【筆記】第 {i} 件往事（來源：ChatGPT，匯入）", project="imported", days_ago=60) for i in range(12)]
    for m in rows:
        m["created_at"] = m["updated_at"] = (NOW - dt.timedelta(days=60)).isoformat()
    assert C.plan(rows, now=NOW)["auto"] == []


def test_any_restored_is_locked_including_stale_log():
    assert C.locked(mem("x", restored_from="t", restored_by="codex"))
    batch = [mem(f"【金魚結果 {i}】PASS 第 {i} 塊", project="audit", days_ago=40) for i in range(12)]
    for i, m in enumerate(batch):
        m["created_at"] = m["updated_at"] = (NOW - dt.timedelta(days=40, minutes=i)).isoformat()
    batch[0]["metadata"].update(restored_from="t", restored_by="claude", orig_created=batch[0]["created_at"])
    ids = {x["id"] for x in C.plan(batch, now=NOW)["auto"]}
    assert batch[0]["id"] not in ids and len(ids) == 11


def test_near_chain_stops():
    base = "轉送站換版紀錄：快照、路由表、測試信、佇列、等信器、看門狗都檢查過了，第 {} 版"
    a, b, c = (mem(base.format("一") + x, days_ago=d) for x, d in (("", 3), ("。", 2), ("。。", 1)))
    ids = {x["id"] for x in C.plan([a, b, c], now=NOW)["auto"]}
    assert c["id"] not in ids and len(ids) <= 1


def test_plan_fast_enough():
    import time
    rows = [mem(f"第 {i} 筆：伺服器 VM{i % 97} 的狀態檢查結果 {i * 7}", days_ago=(i % 600) / 100) for i in range(5000)]
    t = time.time()
    C.plan(rows, now=NOW)
    assert time.time() - t < 15


def test_ops_stats():
    msg = lambda subj, agent="codex", project="p": mem("x", agent=agent, project=project, type_="message", subject=subj)
    rows = [msg("鯨鯨快照 12-14"), msg("測試信"), msg("轉送站已上線"), msg("想問一件事"), msg("想問", project="q")]
    old_claim = mem("做 A", type_="claim", days_ago=10)
    rows += [old_claim] + [mem(f"做 {i}", agent="hermes", type_="claim", days_ago=0) for i in range(3)]
    rows.append(mem("名稱：p 現在：做中", type_="status", days_ago=20))
    o = C.ops_stats(rows, now=NOW)
    assert o["share"]["message"] == 5 and o["messages"]["kinds"] == {"auto": 1, "ack": 1, "progress": 1, "other": 2}
    assert o["claims"]["open"] == 4 and o["claims"]["stale_7d"] == 1 and o["claims"]["piled"][0]["agent"] == "hermes"
    st = {x["project"]: x["card"] for x in o["status"]["examples"]}
    assert st == {"p": "超過 7 天沒更新", "q": "沒有"}


def test_edited_near_duplicate_goes_to_human():
    base = "轉送站 1.1.0 已經在 VM219 上線，快照 pre-relay110-20261213，測試信通過，路由表同步成本機版"
    old = mem(base, days_ago=3)
    old["updated_at"] = (NOW - dt.timedelta(hours=1)).isoformat()  # 舊的那筆後來被改過（可能才是更正版）
    new = mem(base + "。", days_ago=1)
    p = C.plan([old, new], now=NOW)
    assert p["auto"] == [] and p["human"][0]["rule"] == "near_diff"


def test_keep_of_duplicate_not_stale_log():
    batch = [mem(f"【金魚結果 {i}】PASS 第 {i} 塊", project="audit", days_ago=40) for i in range(12)]
    for i, m in enumerate(batch):
        m["created_at"] = m["updated_at"] = (NOW - dt.timedelta(days=40, minutes=i)).isoformat()
    later = (NOW - dt.timedelta(days=40) + dt.timedelta(minutes=5)).isoformat()
    twin = dict(batch[0], id=str(uuid.uuid4()), created_at=later, updated_at=later)
    p = C.plan(batch + [twin], now=NOW)
    ids = {x["id"] for x in p["auto"]}
    assert batch[0]["id"] not in ids and twin["id"] in ids  # 留下那筆不會又被當過期流水帳丟掉


def test_upload_failure_recovered_next_round(db, monkeypatch):
    monkeypatch.setattr(server, "CURATE_MODE", "auto")
    _seed(db, "同一句話", days_ago=5)
    b = _seed(db, "同一句話", days_ago=1)
    real = server._review_upload
    monkeypatch.setattr(server, "_review_upload", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    r = server._curate_run()
    assert r["upload_failed_trash_ids"] and b["id"] not in {x["id"] for x in server._list_all()}
    monkeypatch.setattr(server, "_review_upload", real)
    r2 = server._curate_run()  # 同一週：只補清單，不重挑
    assert r2["skipped"] and r2["recovered"] == r["run"]
    items = server._review_get(r["review_id"])["data"]["tabs"][0]["groups"][-1]["items"]
    assert [x["trash_id"] for x in items] == r["upload_failed_trash_ids"]
    assert server._curate_journal()["uploaded"] is True


def test_bookkeeping_files_not_in_review_list(db):
    _seed(db, "同一句話", days_ago=5)
    _seed(db, "同一句話", days_ago=1)
    server._curate_run()
    with open(os.path.join(server.REVIEW_DIR, "stray.json"), "w") as f:
        f.write("{}")
    assert [x["id"] for x in server._review_list()] == [f"curate-{server._curate_last()['run']}"]


def test_curve_counts_deleted_additions():
    import json as _j
    snap = {"id": "m1", "agent_id": "codex", "created_at": NOW.isoformat(), "memory": "x", "metadata": {}}
    trash = [{"id": "t1", "memory": _j.dumps(snap), "metadata": {"type": "memory_trash", "orig_type": "note",
                                                                 "at": NOW.isoformat(), "reason": "手動"}}]
    s = C.stats([], trash, now=NOW, weeks=2)
    assert s["curve"][-1]["note"] == 1 and s["curve"][-1]["deleted"] == 1 and s["total"] == 0


def test_restored_group_protected_from_near_rule():
    base = "轉送站 1.1.0 已經在 VM219 上線，快照 pre-relay110-20261213，測試信通過，路由表同步成本機版"
    orig = mem(base, days_ago=3)
    back = mem(base, days_ago=3, restored_from="t1", restored_by="codex")
    newer = mem(base + "。", days_ago=1)
    p = C.plan([orig, back, newer], now=NOW)
    assert orig["id"] not in {x["id"] for x in p["auto"] + p["human"]}


def test_declined_not_asked_again():
    a = mem("使用者決定：同一句", days_ago=5)
    b = mem("使用者決定：同一句", days_ago=1)
    assert [x["id"] for x in C.plan([a, b], now=NOW)["human"]] == [b["id"]]
    assert C.plan([a, b], now=NOW, declined={b["id"]})["human"] == []


def test_declined_from_previous_review(db, monkeypatch):
    monkeypatch.setattr(server, "CURATE_MODE", "auto")
    _seed(db, "使用者決定：同一句", days_ago=5)
    b = _seed(db, "使用者決定：同一句", days_ago=1)
    r = server._curate_run()
    data = server._review_get(r["review_id"])["data"]
    iid = data["tabs"][0]["groups"][0]["items"][0]["id"]
    server._review_write(r["review_id"], ".state.json", {iid: {"status": "skipped"}})
    versions = {x["id"]: server._version(x["memory"]) for x in server._list_all()}
    assert server._curate_declined(versions) == {b["id"]}


def test_planned_deletion_recovered_after_crash(db, monkeypatch):
    monkeypatch.setattr(server, "CURATE_MODE", "auto")
    _seed(db, "同一句話", days_ago=5)
    b = _seed(db, "同一句話", days_ago=1)
    real = server._curate_journal

    def crash(data=None):  # 第一筆刪成功後要追加帳本時掛掉
        if data is not None and data.get("items"):
            raise SystemExit("crash")
        return real(data)
    monkeypatch.setattr(server, "_curate_journal", crash)
    with pytest.raises(SystemExit):
        server._curate_run()
    monkeypatch.setattr(server, "_curate_journal", real)
    assert b["id"] not in {x["id"] for x in server._list_all()}
    r2 = server._curate_run()
    assert r2.get("recovered")
    items = server._review_get(f"curate-{r2['run']}")["data"]["tabs"][0]["groups"][-1]["items"]
    assert items and items[0]["memory_id"] == b["id"] and items[0]["trash_id"]


def test_case_only_difference_not_auto_deleted():
    """/srv/Data 跟 /srv/data 在 Linux 是兩個目錄：一字不差規則不合併，近乎重複規則改送人看。"""
    a = mem("[筆記] 備份目錄：/srv/Data", days_ago=3)
    b = mem("[筆記] 備份目錄：/srv/data", days_ago=2)
    assert C.fingerprint(a["memory"]) != C.fingerprint(b["memory"])
    p = C.plan([a, b], now=NOW)
    assert p["auto"] == [] and [x["rule"] for x in p["human"]] == ["near_diff"]
    assert "大小寫" in p["human"][0]["reason"]


def test_carried_log_finishes_next_round(monkeypatch):
    """一批 55 筆過期流水帳，上限 50：剩 5 筆下一輪要接著丟，不能因為湊不滿 10 筆就卡住。"""
    t0 = NOW - dt.timedelta(days=40)
    rows = []
    for i in range(55):
        m = mem(f"[筆記] 【快照】第 {i} 筆不同內容 x{i * 7919}", project="cold", days_ago=40)
        m["created_at"] = m["updated_at"] = (t0 + dt.timedelta(minutes=i)).isoformat()
        rows.append(m)
    p1 = C.plan(rows, now=NOW)
    assert len(p1["auto"]) == 50 and p1["carry"] == 5 and len(p1["carry_log"]) == 5
    gone = {x["id"] for x in p1["auto"]}
    left = [r for r in rows if r["id"] not in gone]
    assert C.plan(left, now=NOW + dt.timedelta(days=7))["auto"] == []  # 沒帶上一輪證據：卡住
    p2 = C.plan(left, now=NOW + dt.timedelta(days=7), carried_log=set(p1["carry_log"]))
    assert {x["id"] for x in p2["auto"]} == set(p1["carry_log"])


def test_archive_red_light_uses_single_author_not_total():
    """封存區總數過上限不會壞（會按作者分批撈），紅燈只在單一作者逼近上限時亮。"""
    def arc(n, agent):
        return [{"id": f"{agent}{i}", "agent_id": agent, "metadata": {"type": "memory_revision", "at": NOW.isoformat()}}
                for i in range(n)]
    s = C.stats([], arc(60, "a") + arc(60, "b"), now=NOW, archive_cap=100)
    assert s["archive"]["count"] == 120 and s["archive"]["top_count"] == 60
    assert not any("封存區" in r for r in s["red"])
    s = C.stats([], arc(85, "a") + arc(5, "b"), now=NOW, archive_cap=100)
    assert s["archive"]["top_agent"] == "a" and any("單一作者上限" in r for r in s["red"])


def test_stats_reports_effective_keep_days(monkeypatch):
    """網頁只在兩種期限都是 0 時才寫「全部永久保留」，所以報表要帶實際天數。"""
    monkeypatch.setattr(server, "_list_all", lambda: [])
    monkeypatch.setattr(server, "_archive_list", lambda: [])
    monkeypatch.setattr(server, "ARCHIVE_KEEP_DAYS", {"memory_revision": 0, "memory_trash": 365})
    s = server._curate_stats()
    assert s["archive"]["keep_days"] == {"memory_revision": 0, "memory_trash": 365}
