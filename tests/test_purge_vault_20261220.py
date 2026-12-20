"""回收桶清理前先存金庫（2026-12-20）：寫成功才刪、寫不進去一筆都不刪、只往裡加。"""
import datetime as dt
import json
import os

import server

NOW = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)


def _row(i, typ="memory_trash", days=400):
    at = (NOW - dt.timedelta(days=days)).astimezone(server.LOCAL_TZ).isoformat(timespec="seconds")
    return {"id": f"a{i}", "user_id": server.ARCHIVE_UID, "agent_id": "codex", "memory": json.dumps({"memory": f"原文{i}"}),
            "metadata": {"type": typ, "at": at, "project": "p", "reason": "測試"}}


def _setup(monkeypatch, rows, vault):
    state = {"rows": list(rows), "deleted": []}
    monkeypatch.setattr(server, "_archive_list", lambda: list(state["rows"]))

    def delete(mid):
        state["deleted"].append(mid)
        state["rows"] = [r for r in state["rows"] if r["id"] != mid]
    monkeypatch.setattr(server, "_st_delete", delete)
    monkeypatch.setattr(server, "PURGE_VAULT_DIR", vault)
    return state


def test_vault_written_before_delete_and_appends(monkeypatch, tmp_path):
    vault = str(tmp_path / "vault")
    st = _setup(monkeypatch, [_row(1), _row(2), _row(3, days=10)], vault)
    res = server._archive_purge(now=NOW)
    assert res["purged"] == 2 and not res["error"] and res["vault"] == vault
    assert st["deleted"] == ["a1", "a2"]
    files = sorted(os.listdir(vault))
    assert "README.txt" in files
    day = [f for f in files if f.startswith("purged-")]
    assert day == ["purged-2026-12-20.jsonl"]
    lines = [json.loads(x) for x in open(os.path.join(vault, day[0]), encoding="utf-8")]
    assert [x["id"] for x in lines] == ["a1", "a2"]
    assert json.loads(lines[0]["memory"])["memory"] == "原文1" and lines[0]["metadata"]["reason"] == "測試"
    # 再清一輪：附加，不覆蓋
    st["rows"].append(_row(4))
    server._archive_purge(now=NOW)
    ids = [json.loads(x)["id"] for x in open(os.path.join(vault, day[0]), encoding="utf-8")]
    assert ids == ["a1", "a2", "a4"]


def test_vault_failure_deletes_nothing(monkeypatch, tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    st = _setup(monkeypatch, [_row(1), _row(2)], str(blocker / "vault"))
    res = server._archive_purge(now=NOW)
    assert res["purged"] == 0 and "金庫" in res["error"]
    assert st["deleted"] == []


def test_vault_disabled_keeps_old_behavior(monkeypatch, tmp_path):
    st = _setup(monkeypatch, [_row(1)], "")
    res = server._archive_purge(now=NOW)
    assert res["purged"] == 1 and res["vault"] is None
    assert st["deleted"] == ["a1"]
