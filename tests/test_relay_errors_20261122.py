"""轉送站修補 2026-11-22：圓桌回錯誤不當成空收件匣（第 1 條）、停止訊號不搶鎖（第 7 條）、POST 長度檢查。
跑法：python -X utf8 tests/test_relay_errors_20261122.py"""
import json
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "relay"))
import relay as R  # noqa: E402

results = []


def check(name, ok):
    results.append((name, bool(ok)))


def raises(fn):
    try:
        fn()
    except RuntimeError:
        return True
    return False


good = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps([{"id": "a1"}])}]}})
empty = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "[]"}]}})
err = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "boom"}})
check("正常回應解出信", R.parse_result(good) == [{"id": "a1"}])
check("真的空收件匣回空清單", R.parse_result(empty) == [])
check("SSE 格式正常", R.parse_result("event: message\ndata: " + good + "\n") == [{"id": "a1"}])
check("error 欄位丟例外", raises(lambda: R.parse_result(err)))
check("SSE 裡的 error 也丟例外", raises(lambda: R.parse_result("data: " + err + "\n")))
check("亂碼回應丟例外", raises(lambda: R.parse_result("<html>502</html>")))
check("空字串丟例外", raises(lambda: R.parse_result("")))

# 第 7 條：主迴圈拿著鎖時，停止訊號處理不能卡住
cfg = R.Config.__new__(R.Config)
rel = R.Relay.__new__(R.Relay)
rel.stop = threading.Event()
rel.lock = threading.RLock() if hasattr(R, "threading") else threading.Lock()
rel.cond = threading.Condition(threading.Lock())
done = []
rel.cond.acquire()  # 模擬主迴圈／長輪詢正拿著鎖
t = threading.Thread(target=lambda: (rel.request_stop(), done.append(1)))
t.start()
t.join(2)
check("拿著鎖時 request_stop 不卡", bool(done) and rel.stop.is_set())
rel.cond.release()
check("MAX_BODY 有上限", 0 < R.MAX_BODY <= 16 << 20)

bad = [n for n, ok in results if not ok]
for n, ok in results:
    print(("通過 " if ok else "失敗 ") + n)
print(f"共 {len(results)} 項，失敗 {len(bad)} 項")
sys.exit(1 if bad else 0)
