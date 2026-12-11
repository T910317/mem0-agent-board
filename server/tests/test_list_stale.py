"""「過期先給舊的」回歸（2026-11-22 負載查核二）：python test_list_stale.py <mcp 來源目錄>。

載入真正 server.py；Store 換成記憶體假資料，撈資料可以用事件卡住，時鐘可以手動往前撥。
不開 socket、不寫檔。測：寬限內給舊的且背景只撈一次、寫入後一定拿新的、超過寬限照舊排隊、
背景撈失敗會放鎖、換 Store 不給舊的、關掉（0）時跟改前一樣。
"""
import sys
sys.dont_write_bytecode = True
import concurrent.futures
import importlib.util
import os
from pathlib import Path
import threading
import time as _real_time
import types


def guard_io(event, args):
    if event == "open":
        mode, flags = args[1], args[2]
        if (isinstance(mode, str) and any(x in mode for x in "wax+")) or (
            isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)
        ):
            raise RuntimeError("本測試禁止寫檔")
    if event in {"os.mkdir", "os.remove", "os.rename", "socket.bind", "socket.connect"}:
        raise RuntimeError("本測試禁止檔案變更及網路操作")


sys.addaudithook(guard_io)
SRC = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(SRC))
for name in list(os.environ):
    if name.startswith("MCP_TOKEN_"):
        del os.environ[name]
os.environ.update(MCP_TOKEN_TEST="synthetic-test-token", RT_STORE="mem0",
                  MEM0_API_KEY="fake", MEM0_URL="http://127.0.0.1:9",
                  BOARD_AUTH_FILE="", MONITOR_ON="0", MSG_ARCHIVE="0")


class Store:
    name = "fake-stale"

    def __init__(self):
        self.lock = threading.Lock()
        self.calls = 0
        self.gate = None      # 設成 Event 時，list 會卡到 set 為止
        self.entered = threading.Event()
        self.fail = False
        self.rows = {"v1": ("roundtable", {"id": "v1", "memory": "第一版", "metadata": {"type": "note"}})}

    def list(self, uid):
        with self.lock:
            self.calls += 1
            snap = [{**r, "metadata": dict(r["metadata"])} for u, r in self.rows.values() if u == uid]
            gate, fail = self.gate, self.fail
        self.entered.set()
        if gate is not None:
            gate.wait(5)
        if fail:
            raise RuntimeError("假的撈資料失敗")
        return snap

    def add(self, uid, agent, text, metadata):
        with self.lock:
            key = "new-" + str(len(self.rows))
            row = {"id": key, "memory": text, "metadata": dict(metadata), "agent_id": agent}
            self.rows[key] = uid, row
            return dict(row)


FAKE = Store()
import store
store.make_store = lambda **kwargs: FAKE
spec = importlib.util.spec_from_file_location("stale_server", SRC / "server.py")
S = importlib.util.module_from_spec(spec)
spec.loader.exec_module(S)
assert S.STORE is FAKE


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


CLOCK = Clock()
S.time = types.SimpleNamespace(**{k: getattr(_real_time, k) for k in dir(_real_time) if not k.startswith("_")})
S.time.monotonic = CLOCK.monotonic
S.LIST_CACHE_S = 30.0
S.LIST_STALE_S = 60.0
FAILS = []


def check(label, ok):
    print(("通過 " if ok else "失敗 ") + label, flush=True)
    if not ok:
        FAILS.append(label)


def ids(rows):
    return sorted(m["id"] for m in rows)


def wait_free(timeout=3.0):
    """等背景重撈放掉鎖。"""
    end = _real_time.time() + timeout
    while _real_time.time() < end:
        if S._list_fetch_lock.acquire(blocking=False):
            S._list_fetch_lock.release()
            return True
        _real_time.sleep(0.01)
    return False


def fresh_cache():
    wait_free()
    S._list_invalidate()
    FAKE.gate, FAKE.fail = None, False
    S._list_all()  # 先撈一次放進快取
    FAKE.calls = 0


# 1. 寬限內：八個人同時來，全部馬上拿到舊的，背景只撈一次；撈完之後快取換成新的
fresh_cache()
with FAKE.lock:
    FAKE.rows["v2"] = ("roundtable", {"id": "v2", "memory": "外部直接寫進來的", "metadata": {"type": "note"}})
CLOCK.now += 31  # 過期，但還在 30＋60 秒內
FAKE.gate, FAKE.entered = threading.Event(), threading.Event()
t0 = _real_time.perf_counter()
with concurrent.futures.ThreadPoolExecutor(8) as ex:
    got = list(ex.map(lambda _: S._list_all(), range(8)))
took = _real_time.perf_counter() - t0
check("寬限內八個人都拿到舊的（沒有 v2）", all(ids(g) == ["v1"] for g in got))
check("寬限內八個人都沒在等背景撈（0.5 秒內全部回來）", took < 0.5)
check("背景已經開始撈", FAKE.entered.wait(2))
FAKE.gate.set()
check("背景撈完放鎖", wait_free())
calls_bg = FAKE.calls
check("背景只撈一次（兩層＝2 次 list）", calls_bg == 2)
check("背景撈完後拿到新的（有 v2）", ids(S._list_all()) == ["v1", "v2"])
check("撈完後是一般命中，不再多撈", FAKE.calls == calls_bg)
st = S._list_cache_stats()
check("健康檢查看得到 stale_s、stale_hits、bg_refresh", st["stale_s"] == 60.0 and st["stale_hits"] >= 8 and st["bg_refresh"] >= 1)

# 2. 圓桌自己寫入之後：不吃舊的，下一次讀一定等新資料
fresh_cache()
CLOCK.now += 31
S._st_add("roundtable", "claude", "圓桌自己寫的", {"type": "note"})
rows = S._list_all()
check("自己寫入後馬上讀，看得到剛寫的那一則", any(m["memory"] == "圓桌自己寫的" for m in rows))

# 3. 超過寬限：照舊排隊等新資料
fresh_cache()
with FAKE.lock:
    FAKE.rows["v3"] = ("roundtable", {"id": "v3", "memory": "第三版", "metadata": {"type": "note"}})
CLOCK.now += 91
check("超過 30＋60 秒就不給舊的，等新資料", "v3" in ids(S._list_all()))

# 4. 背景撈失敗：記一次錯、放鎖，舊的照給；超過寬限後改回自己撈
fresh_cache()
CLOCK.now += 31
FAKE.fail = True
before = S._list_cache_stats()["bg_errors"]
S._list_all()
check("背景撈失敗會放鎖", wait_free())
check("背景撈失敗記在 bg_errors", S._list_cache_stats()["bg_errors"] == before + 1)
FAKE.fail = False
check("失敗後下一次照樣先給舊的", "v1" in ids(S._list_all()))
wait_free()

# 5. 換了 Store：不給上一個 Store 的舊資料
fresh_cache()
CLOCK.now += 31
OTHER = Store()
OTHER.rows = {"o1": ("roundtable", {"id": "o1", "memory": "別的 Store", "metadata": {"type": "note"}})}
real_store = S.STORE
S.STORE = OTHER
try:
    check("換 Store 後不給舊的", ids(S._list_all()) == ["o1"])
finally:
    S.STORE = real_store
    S._list_invalidate()

# 6. 關掉（RT_LIST_STALE_S=0）：過期就排隊等新的，跟改前一樣
S.LIST_STALE_S = 0.0
fresh_cache()
with FAKE.lock:
    FAKE.rows["v4"] = ("roundtable", {"id": "v4", "memory": "第四版", "metadata": {"type": "note"}})
CLOCK.now += 31
check("關掉時過期就等新資料", "v4" in ids(S._list_all()))
S.LIST_STALE_S = 60.0

print(f"\n{'全部通過' if not FAILS else '有失敗：' + '、'.join(FAILS)}")
sys.exit(1 if FAILS else 0)
