"""rt_client 修補 2026-11-22：連線中斷（HTTPException）不讓 hook 報錯、背景等信不死；串名過濾。
跑法：python -X utf8 tests/test_rt_client_20261122.py"""
import http.client
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))
import rt_client as C  # noqa: E402

res = []
def check(n, ok): res.append((n, bool(ok)))

for good in ["mem0", "a.b_c-1", "x" * 64]:
    check(f"合法串名 {good[:8]}", C.SAFE_NAME.match(good))
for bad in ["../x", "a/b", "a b", "", "x" * 65, "a\b", "名字"]:
    check(f"非法串名被擋 {bad[:8]!r}", not C.SAFE_NAME.match(bad))

# hook：call 丟 IncompleteRead 不能往外丟
C.endpoint = lambda: ("http://x", "tok")
C.route = lambda sid: ("mem0", "")
def boom(*a, **k): raise http.client.IncompleteRead(b"")
C.call = boom
import io
sys.stdin = io.StringIO("{}")
try:
    check("hook 遇 IncompleteRead 回 0", C.hook() == 0)
except Exception as e:
    check(f"hook 遇 IncompleteRead 回 0（丟了 {type(e).__name__}）", False)

# wait：非法串名直接拒絕
class A: session = "../evil"; projects = None; max_hours = 0; interval = 1; mode = "all"
check("wait 拒絕非法串名", C.wait(A) == 2)

bad = [n for n, ok in res if not ok]
for n, ok in res: print(("通過 " if ok else "失敗 ") + n)
print(f"共 {len(res)} 項，失敗 {len(bad)} 項")
sys.exit(1 if bad else 0)
