"""離線驗 memory_add 重送。沿用 Mem0Store 與記憶體帳本，只替換資料來源。"""
import contextvars
import datetime as dt
from unittest.mock import Mock

import pytest

import server
from op_ledger import OpLedger
from store import Mem0Store


MID = "00000000-0000-4000-8000-000000000001"
OP = "00000000-0000-4000-8000-000000000002"


@pytest.fixture
def note(monkeypatch):
    class Clock(dt.datetime):
        now_minute = 1

        @classmethod
        def now(cls, tz=None):
            return cls(2026, 5, 6, 8, cls.now_minute, tzinfo=server.LOCAL_TZ).astimezone(tz)

    def save(uid, author, text, metadata):
        store.row = dict(id=MID, user_id=uid, agent_id=author, memory=text, metadata=metadata)
        store.history.return_value = [dict(id=1, memory_id=MID, event="ADD", new_memory=text)]
        return store.row.copy()

    store = Mem0Store(key="", http=Mock(side_effect=AssertionError("測試不得連線")))
    store._ledger_obj = OpLedger(":memory:")
    store._op_find = Mock(return_value=[])
    store.add = Mock(side_effect=save)
    store.get = Mock(side_effect=lambda mid: store.row.copy())
    store.history = Mock()
    monkeypatch.setattr(server, "STORE", store)
    monkeypatch.setattr(server, "LIST_PATCH", False)
    monkeypatch.setattr(server, "current_agent", contextvars.ContextVar("agent", default="author"))
    monkeypatch.setattr(server, "_wlog", Mock(return_value=9))
    monkeypatch.setattr(server.dt, "datetime", Clock)
    yield store, Clock
    store._ledger_obj._conn().close()


@pytest.mark.parametrize(("kind", "content", "text"), [
    ("note", "第一行\n第二行", "[筆記] 2026-05-06 08:01 第一行\n第二行"),
    ("decision", "2026-05-05 已排定", "[決策] 2026-05-05 已排定"),
])
def test_replay_after_lost_reply(note, kind, content, text):
    store, clock = note
    first = server.memory_add(kind, "example", content, operation_id=OP)
    assert first["week_count"] == 9 and first["readback"]["verified"]
    clock.now_minute = 5
    store.get.reset_mock()
    replay = server.memory_add(kind, "example", content, operation_id=OP)
    assert replay["replayed"] and replay["week_count"] is None
    assert replay["result"]["results"] == first["result"]["results"]
    assert replay["result"]["results"][0]["memory"] == text
    assert replay["readback"]["verified"] and replay["readback"]["record"] == first["readback"]["record"]
    assert replay["readback"]["checked_at"] != first["readback"]["checked_at"]
    # 帳本找到舊 ID 後讀一次，工具另按同一完整 ID 核對一次。
    assert [c.args for c in store.get.call_args_list] == [(MID,), (MID,)]
    store.add.assert_called_once()
    server._wlog.assert_called_once()


@pytest.mark.parametrize("case", [
    "missing", "timeout", "edited", "changed_time", "changed_during_read",
    "no_history", "history_error", "other_history", "edited_then_restored",
    "different_original", "invalid_stamp", "new_revision",
])
def test_unverified_replay_returns_id_only(note, case):
    store, clock = note
    server.memory_add("note", "example", "原筆記", operation_id=OP)
    clock.now_minute = 5
    after = "[筆記] 2026-05-06 08:03 後來的內容"
    if case in ("missing", "timeout", "changed_during_read"):
        last = {"missing": None, "timeout": TimeoutError(after),
                "changed_during_read": dict(store.row, memory=after)}[case]
        store.get.side_effect = [store.row.copy(), last]
    elif case == "edited":
        store.row.update(memory=after)
        store.row["metadata"].update(updated_by="editor", revision=2)
        store.history.return_value.append(dict(id=2, memory_id=MID, event="UPDATE",
                                               old_memory="原筆記", new_memory=after))
    elif case == "changed_time":
        store.row.update(memory="[筆記] 2026-05-06 08:03 原筆記")
    elif case == "no_history":
        store.history.return_value = []
    elif case == "history_error":
        store.history.side_effect = RuntimeError(after)
    elif case == "other_history":
        store.history.return_value[0]["memory_id"] = OP
    elif case in ("different_original", "invalid_stamp"):
        text = after if case == "different_original" else "[筆記] 2026-05-06 25:03 原筆記"
        store.history.return_value[0]["new_memory"] = store.row["memory"] = text
    elif case == "new_revision":
        store.row["metadata"].update(updated_by="editor", revision=2)
    elif case == "edited_then_restored":
        store.history.return_value.extend([
            dict(id=2, memory_id=MID, event="UPDATE", old_memory=store.row["memory"], new_memory=after),
            dict(id=3, memory_id=MID, event="UPDATE", old_memory=after, new_memory=store.row["memory"]),
        ])
    replay = server.memory_add("note", "example", "原筆記", operation_id=OP)
    assert replay["result"]["results"] == [dict(id=MID, event="ADD")]
    check = replay["readback"]
    assert check["id"] == MID and not check["verified"] and check["retry_write"] is False
    assert check["reason"] and "record" not in check and "後來的內容" not in str(replay)
    assert replay["replayed"] and replay["week_count"] is None
    store.add.assert_called_once()
    server._wlog.assert_called_once()


def test_unknown_original_keeps_only_matching_ref(note, monkeypatch):
    store, _ = note
    server.memory_add("note", "example", "原筆記", operation_id=OP)
    store.history.return_value = []
    monkeypatch.setattr(server, "_added", lambda row: {"results": [
        dict(id=OP, ref="other#123456"),
        dict(id=MID, ref="example#000000", memory="後來的內容", metadata={"revision": 2}),
    ]})
    replay = server.memory_add("note", "example", "原筆記", operation_id=OP)
    assert replay["result"] == {"results": [dict(id=MID, ref="example#000000", event="ADD")]}
    assert replay["readback"]["reason"] == "original_unknown"
    assert "後來的內容" not in str(replay)
