"""離線驗收帶號留言。假 Mem0 與暫存 SQLite 一定跑，有 pgserver 時另跑拋棄式 PostgreSQL。"""
import os
import sys
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else str(Path(__file__).resolve().parents[1]))
from test_store_contract import DIMS, FakeClient, FakeMem0, toy_embed
from test_server_pg_smoke import FastMCP, _Any, _stubmod
from _pgtest import start_pg
from op_ledger import OpLedger
from store import Mem0Store, PgStore

for name in list(os.environ):
    if name.startswith("MCP_TOKEN_") or name == "RT_TEST_PG_DSN":
        del os.environ[name]
os.environ.update(RT_STORE="mem0", MEM0_API_KEY="fake", MEM0_URL="http://invalid.test", MCP_ALIASES="",
                  MCP_TOKEN_ALICE="fake-one", MCP_TOKEN_BOB="fake-two", MCP_TOKEN_CAROL="fake-three",
                  RT_MSG_ACL="on", RT_OP_WAIT_S="2")
for name in ("mcp", "mcp.server", "mcp.server.transport_security"):
    _stubmod(name)
_stubmod("mcp.server.mcpserver", MCPServer=FastMCP, Image=_Any)
_stubmod("mcp.server.mcpserver.exceptions", ToolError=type("ToolError", (Exception,), {}))
_stubmod("mcp.shared.exceptions", MCPError=type("MCPError", (Exception,), {}))
_stubmod("experience_store", register=lambda *a, **k: None)
import server as S

S._routes = lambda: {}


def mid(res):
    return res["result"]["results"][0]["id"]


class SendCases:
    def setUp(self):
        S.OPS_UID = "messages-" + uuid.uuid4().hex
        S.MSG_ARCHIVE_UID = "archive-" + uuid.uuid4().hex
        S._list_invalidate()
        S.current_agent.set("alice")
        self.args = dict(to="bob", subject="校對圖例", body="任務：核對名稱", needs_action=True,
                         receipt=True, due_hours=2, escalate_to="carol", session="desk",
                         operation_id=str(uuid.uuid4()))

    def send(self, **changes):
        return S.message_send(**{**self.args, **changes})

    def test_lost_response_and_receipt(self):
        # 寫入已完成，呼叫端沒有拿到結果。收件人先簽收，換串補送不得改變原信。
        save = S.STORE.add_once

        def lost(*args):
            save(*args)
            raise TimeoutError

        with patch.object(S.STORE, "add_once", lost), self.assertRaises(TimeoutError):
            self.send()
        S.current_agent.set("bob")
        [mail] = S.inbox()
        original = mail["id"]
        self.assertEqual(S.message_ack(original)["acked"], original)
        before = S.STORE.get(original)
        S.current_agent.set("alice")
        again = self.send(session="backup", operation_id=self.args["operation_id"].upper(), due_hours=2.0)
        self.assertTrue(again["replayed"] and again["readback"]["verified"])
        self.assertEqual(mid(again), original)
        self.assertEqual(again["readback"]["record"]["id"], original)
        self.assertEqual(again["by"], "alice:desk")
        self.assertEqual(again["report"]["fields"]["who"], "alice:desk")
        self.assertIn("receipt", again)
        self.assertEqual(S.STORE.get(original), before)
        self.assertEqual(S.STORE.count(S.OPS_UID), 1)
        S.current_agent.set("bob")
        self.assertEqual(S.inbox(), [])

    def test_race(self):
        # 兩邊都查不到既有收據才同時寫，不能只靠事前查詢防重。
        barrier = threading.Barrier(2, timeout=6)

        def race(session):
            S.current_agent.set("alice")
            try:
                return self.send(session=session)
            finally:
                if isinstance(S.STORE, Mem0Store):
                    S.STORE._ledger()._conn().close()

        def not_yet_sent(*args):
            barrier.wait()
            return None

        with patch.object(S.STORE, "message_replay", not_yet_sent):
            with ThreadPoolExecutor(max_workers=2) as pool:
                a, b = pool.map(race, ["first", "second"])
        self.assertEqual(mid(a), mid(b))
        self.assertEqual(a["by"], b["by"])
        self.assertEqual([False, True], sorted([a["replayed"], b["replayed"]]))
        self.assertEqual(S.STORE.count(S.OPS_UID), 1)

    def test_same_id_different_intent(self):
        first = self.send()
        self.assertFalse(first["replayed"])
        self.assertTrue(first["readback"]["verified"])
        for name, value in dict(to="carol", subject="另一封", body="修正", needs_action=False, project="demo",
                                ref="docs", reply_to=mid(first), ask_opinion=True, due_hours=3,
                                escalate_to="", receipt=False).items():
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "operation_id"):
                self.send(**{name: value})
        self.assertEqual(S.STORE.count(S.OPS_UID), 1)

    def test_distinct_sender_and_new_intent(self):
        a = self.send(escalate_to="")
        b = self.send(escalate_to="", operation_id=str(uuid.uuid4()))
        S.current_agent.set("carol")
        c = self.send(escalate_to="")
        self.assertEqual(len({mid(a), mid(b), mid(c)}), 3)
        self.assertEqual(c["by"], "carol:desk")

    def test_unkeyed_and_validation(self):
        a = self.send(operation_id="")
        b = self.send(operation_id="", closes=mid(a))
        self.assertNotEqual(mid(a), mid(b))
        self.assertEqual(b["closed"], [mid(a)])
        self.assertNotIn("replayed", a)
        self.assertNotIn("operation_id", a)
        with self.assertRaisesRegex(ValueError, "closes"):
            self.send(closes=mid(b))
        with self.assertRaisesRegex(ValueError, "UUID"):
            self.send(operation_id="oops")
        self.assertEqual(S.STORE.count(S.OPS_UID), 2)

    def test_auto_replay_before_resolution(self):
        with patch.object(S, "_auto_to", return_value=("bob", {"to": "bob", "why": "測試"})):
            original = self.send(to="auto")
        with patch.object(S, "_auto_to", side_effect=AssertionError("不可重選路由")):
            again = self.send(to="auto", session="relay")
        self.assertEqual(mid(original), mid(again))
        self.assertEqual(again["auto"]["to"], "bob")

    def test_reply_to_and_current_sender(self):
        S.current_agent.set("bob")
        parent = mid(S.message_send("alice", "要改哪張圖？", ask_opinion=True))
        S.current_agent.set("alice")
        reply = mid(self.send(reply_to=parent))
        self.assertEqual(reply, mid(self.send(reply_to=parent, session="other")))
        self.assertEqual(S.STORE.get(reply)["metadata"]["reply_to"], parent)
        self.assertEqual(S.STORE.count(S.OPS_UID), 2)

    def test_readback_failed(self):
        with patch.object(S.STORE, "get", side_effect=TimeoutError):
            sent = self.send()
        self.assertTrue(sent["sent"])
        self.assertFalse(sent["readback"]["verified"])
        self.assertEqual(sent["readback"]["reason"], "lookup_failed")
        again = self.send()
        self.assertEqual(mid(again), mid(sent))
        self.assertTrue(again["readback"]["verified"])
        self.assertEqual(S.STORE.count(S.OPS_UID), 1)

    def test_recall_and_archive(self):
        original = mid(self.send())
        S.message_recall(original, "已取消", session="desk")
        self.assertEqual(mid(self.send(session="relay")), original)
        self.assertTrue(S._recalled(S.STORE.get(original)))
        S._archive_msg(S.STORE.get(original))
        with self.assertRaisesRegex(ValueError, original):
            self.send()
        self.assertEqual(S.STORE.list(S.OPS_UID), [])
        self.assertEqual(S.STORE.count(S.MSG_ARCHIVE_UID), 1)


class Mem0Cases(SendCases, unittest.TestCase):
    def setUp(self):
        super().setUp()
        db = FakeMem0()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "ops.db")
        S.STORE = Mem0Store(http=lambda: FakeClient(db))
        self.restart()

    def restart(self):
        S.STORE._ledger_obj = OpLedger(self.path)
        self.addCleanup(S.STORE._ledger()._conn().close)

    def test_connect_refused_can_retry_same_id(self):
        # 連不上 Mem0 時請求沒送出：放掉認領，同號重送能成功，只寄一封。
        import httpx
        with patch.object(S.STORE, "add", side_effect=httpx.ConnectError("refused")):
            with self.assertRaises(httpx.ConnectError):
                self.send()
        self.assertEqual(S.STORE.list(S.OPS_UID), [])
        first = mid(self.send())
        self.assertEqual(mid(self.send()), first)
        self.assertEqual(S.STORE.count(S.OPS_UID), 1)

    def test_restart(self):
        original = mid(self.send())
        self.restart()
        self.assertEqual(mid(self.send(session="other")), original)
        self.assertEqual(S.STORE.count(S.OPS_UID), 1)

    def test_uncertain_write_cannot_be_sent_again(self):
        # 寫入後無法解讀回應，讀取也暫時看不到，租期結束仍不可再寫。
        save = S.STORE.add

        def delayed(*args):
            save(*args)
            raise ValueError("回應格式錯誤")

        with patch.object(S.STORE, "_op_find", return_value=[]):
            with patch.object(S.STORE, "add", delayed), self.assertRaises(RuntimeError):
                self.send()
            S.STORE._ledger().lease_s = 0
            with self.assertRaises(RuntimeError):
                self.send()
        [row] = S.STORE.list(S.OPS_UID)
        self.assertEqual(mid(self.send()), row["id"])
        self.assertEqual(S.STORE.count(S.OPS_UID), 1)


    def test_recipient_order_and_case_is_same_intent(self):
        first = mid(self.send(to="bob,carol"))
        self.assertEqual(mid(self.send(to=" Carol , BOB")), first)
        self.assertEqual(S.STORE.count(S.OPS_UID), 1)


class PgCases(SendCases, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dsn, cleanup = start_pg()
        if not dsn:
            print(f"注意：帶號寄信的 PostgreSQL 測試略過（{cleanup}）")
            raise unittest.SkipTest("沒有拋棄式 PostgreSQL")
        cls.addClassCleanup(cleanup)
        S.STORE = PgStore(dsn=dsn, embed=toy_embed, dims=DIMS)
        S.STORE.start()


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=2)
