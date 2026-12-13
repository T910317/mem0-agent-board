"""同版整合查驗。只用測試儲存、合成信和暫存索引。"""
import tempfile
import unittest
import uuid
import os
from pathlib import Path
from unittest.mock import patch

if not Path(__file__).with_name("test_message_once.py").is_file():
    raise SystemExit("整合驗收需要同版的帶號派工、批次讀取與撤回紀錄，請先準備好全部候選。")

# 測試只使用暫存資料庫。
os.environ.pop("RT_TEST_PG_DSN", None)
import test_message_once as model

S = model.S

def check_flow(case):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "refs.db"
        with patch.dict(os.environ, {"RT_REF_INDEX_PATH": str(path)}):
            Path(str(path)+".allow-init").touch()
            S._start_refs()
            case.assertIsNotNone(S._refs)
            try:
                save = S.STORE.add_once
                def lost(*args):
                    save(*args)
                    raise TimeoutError
                with patch.object(S.STORE, "add_once", lost), case.assertRaises(TimeoutError):
                    case.send(project="alpha")
                S.current_agent.set("bob")
                [delivered] = S.inbox()
                mid = delivered["id"]
                case.assertEqual(mid, S.message_ack(mid)["acked"])
                S.current_agent.set("alice")
                if hasattr(case,"restart"):
                    case.restart()
                replay = case.send(project="alpha", session="again")
                case.assertTrue(replay["replayed"] and replay["readback"]["verified"])
                case.assertEqual(model.mid(replay),mid)
                case.assertEqual(S.STORE.count(S.OPS_UID), 1)
                ref = replay["result"]["results"][0]["display_ref"]
                S._refs.close()
                S._start_refs()
                reread = case.send(project="alpha", session="again")
                case.assertEqual(reread["result"]["results"][0]["display_ref"],ref)
                missing = "deadbeef" if mid[:8] != "deadbeef" else "cafebabe"
                got = S.memory_get(f"{mid},{ref},{missing},{mid[:8]}")
                case.assertEqual([x["id"] for x in (got[0],got[1],got[3])],[mid]*3)
                case.assertTrue(got[2].get("error"))
                other = case.send(project="alpha", operation_id=str(uuid.uuid4()))
                case.assertNotEqual(model.mid(other),mid)
                case.assertNotEqual(other["result"]["results"][0]["display_ref"],ref)
                case.assertEqual(S.STORE.count(S.OPS_UID),2)
                S.message_recall(mid, "補說明", session="desk")
                S.message_recall(mid, "已確認", session="desk", undo=True)
                S.message_recall(mid, "另做處理", session="desk")
                history=S.memory_get(ref)[0]["recall_log"]
                case.assertEqual(len(history.splitlines()),3)
                S._archive_msg(S.STORE.get(mid))
                case.assertEqual(S.memory_get(ref)[0]["recall_log"],history)
                case.assertEqual(S.memory_get(mid)[0]["recall_log"],history)
            finally:
                if S._refs is not None:
                    S._refs.close()
                    S._refs = None

class TestMem(model.Mem0Cases):
    test_flow = check_flow

class TestPg(model.PgCases):
    test_flow = check_flow


if __name__ == "__main__":
    suite = unittest.TestSuite([TestMem('test_flow'), TestPg('test_flow')])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() and not result.skipped else 1)
