"""離線測試：memory_search 的排序（rerank）。假的 Mem0 client＋假的 /v1/rerank，不連任何真實服務。
用法：python test_rerank.py <server.py 目錄>
涵蓋：正常重排、逾時退回、回錯退回、開關關掉時完全不呼叫。千題考試（題庫自備）的命中率見自己的記錄。"""
import contextlib
import importlib.util
import io
import os
import sys
import time
import types
import httpx

NEW_DIR = sys.argv[1]


class _Any:
    def __init__(self, *a, **k): pass
    def __call__(self, *a, **k):
        if len(a) == 1 and callable(a[0]) and not k:
            return a[0]
        return _Any()
    def __getattr__(self, name): return _Any()


def _stubmod(name, **attrs):
    m = types.ModuleType(name)
    m.__getattr__ = lambda n: _Any()
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m


class FastMCP:
    def __init__(self, *a, **k): pass
    def tool(self, *a, **k): return lambda f: f
    def __getattr__(self, n): return _Any()


for n in ["starlette", "starlette.concurrency", "starlette.requests", "starlette.responses",
          "mcp", "mcp.server", "mcp.server.transport_security"]:
    _stubmod(n)
_stubmod("mcp.server.mcpserver", MCPServer=FastMCP, Image=_Any)
_stubmod("mcp.server.mcpserver.exceptions", ToolError=type("ToolError", (Exception,), {}))
_stubmod("mcp.shared.exceptions", MCPError=type("MCPError", (Exception,), {}))
_stubmod("experience_store", register=lambda *a, **k: None)
for k in [k for k in os.environ if k.startswith("MCP_TOKEN_") or k.startswith("MEM0_RERANK_")]:
    del os.environ[k]
os.environ.update({"RT_STORE": "mem0", "MEM0_API_KEY": "fake", "MEM0_URL": "http://fake", "MCP_ALIASES": "claude,claude-laptop", "PERSONA_OWNERS": "hermes-gamma:gamma;claude:alpha", "PERSONA_NAMES": "alpha,beta,gamma", "MCP_TOKEN_CLAUDE_LAPTOP": "t1"})


def mem(i, text, type="note", project="mem0", agent="claude-laptop"):
    return {"id": i, "memory": text, "agent_id": agent, "metadata": {"type": type, "project": project},
            "created_at": "2026-10-18T00:00:00+00:00", "updated_at": "2026-10-18T00:00:00+00:00"}


STORE = {}       # id → 記憶（整區）
VEC = {}         # 問句 → [(id, 相似度)]，照 Mem0 的順序


class Resp:
    def __init__(self, d, status=200): self.d, self.status = d, status
    def raise_for_status(self):
        if self.status >= 400:
            request = httpx.Request("POST", "http://rerank.test/v1/rerank")
            raise httpx.HTTPStatusError(f"HTTP {self.status}", request=request,
                                        response=httpx.Response(self.status, request=request))
    def json(self): return self.d


class Client:
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def get(self, path, params=None):
        return Resp({"results": list(STORE.values())})
    def post(self, path, json=None):
        return Resp({"results": [{**STORE[i], "score": s} for i, s in VEC.get(json["query"], [])][: json.get("top_k") or 20]})


class FakeRerank:
    """假的 llama-server /v1/rerank：mode 決定這次怎麼回。"""
    def __init__(self):
        self.calls, self.mode, self.scores = [], "ok", {}

    def post(self, url, json=None, timeout=None):
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        if self.mode == "timeout":
            raise httpx.ReadTimeout("read timed out")
        if self.mode == "conn":
            raise httpx.ConnectError("connection refused")
        if self.mode == "http500":
            return Resp({"error": "boom"}, 500)
        if self.mode == "noresults":
            return Resp({"data": []})
        if self.mode == "badindex":
            return Resp({"results": [{"index": 99, "relevance_score": 1.0}]})
        if self.mode == "badscore":
            return Resp({"results": [{"index": 0, "relevance_score": "高"}]})
        docs = json["documents"]  # ok：照 self.scores（文件內文 → 分數）給分，跟 llama-server 一樣按分數高到低回
        res = [{"index": k, "relevance_score": self.scores.get(d, 0.0)} for k, d in enumerate(docs)]
        if self.mode == "partial":
            res = [x for x in res if x["index"] in (5, 12)]
        if self.mode == "reverse_ties":
            res.reverse()  # 先倒序再穩定按分數排：不同分仍由高到低，同分刻意反過來。
        res.sort(key=lambda x: -x["relevance_score"])
        if self.mode in ("unsorted", "partial"):
            res.sort(key=lambda x: x["relevance_score"])  # 低分在前，讓程式自己排高到低。
        return Resp({"model": json["model"], "object": "list", "results": res[: json["top_n"]]})


def load(d):
    sys.path.insert(0, d)
    spec = importlib.util.spec_from_file_location("srv_rerank", os.path.join(d, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.STORE.http = lambda: Client()
    return mod


NEW = load(NEW_DIR)


class Clock:
    now = 100.0

    def monotonic(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


CLOCK = Clock()
NEW.time = CLOCK
NEW.LIST_CACHE_S = 5.0
NEW.LIST_STALE_S = 0.0
FAKE = FakeRerank()
# 程式把排序服務的連線改成 server.py 的 _rerank_http（ClientPool，http_pool.py）取得，
# 不再直接用模組的 httpx.post；所以測試改換掉 _rerank_http，讓 client() 交出假的排序服務。
class FakePool:
    def __init__(self):
        self.calls = []

    def client(self, **options):
        self.calls.append(dict(options))
        return contextlib.nullcontext(FAKE)


POOL = FakePool()
NEW._rerank_http = POOL
FALLBACK_ERRORS = []
fails = []


def check(name, cond):
    print(("通過 " if cond else "失敗 ") + name)
    if not cond:
        fails.append(name)


def reset(enabled=True, mode="ok", advance_clock=True):
    if advance_clock:
        CLOCK.now += NEW.KW_TTL + 1
    STORE.clear(); VEC.clear()
    NEW._list_invalidate()
    POOL.calls.clear(); FALLBACK_ERRORS.clear()
    FAKE.calls.clear(); FAKE.mode = mode; FAKE.scores = {}
    NEW.RERANK_ENABLED = enabled
    NEW.RERANK_TOPN = 20
    NEW.RERANK_SLOW_MS = 2500.0
    NEW._rk.update(strikes=0, open_until=0.0, probe_until=0.0)  # 每個案例從保險絲沒跳的狀態開始


def ids(res):
    return [r["id"] for r in res]


def warm_before_replace(label, expected):
    check(f"{label}：換資料前關鍵字快照含完整舊 ID",
          {m["id"] for m, _ in NEW._kw_corpus()} == expected)
    # 快照靠時間自然到期；再預熱列表，換資料與查詢都在列表的 5 秒期限內。
    CLOCK.now += NEW.KW_TTL + 1
    old = NEW._list_all()
    check(f"{label}：換資料前列表快取含完整舊 ID 且尚未過期",
          set(ids(old)) == expected and NEW._list_cache["rows"] is not None
          and 0 <= CLOCK.now - NEW._list_cache["at"] < NEW.LIST_CACHE_S)


def search(*a, **k):
    buf = io.StringIO()
    original = NEW._diag.error_code

    def observe(exc):
        FALLBACK_ERRORS.append(exc)
        return original(exc)

    NEW._diag.error_code = observe
    try:
        with contextlib.redirect_stdout(buf):
            r = NEW.memory_search(*a, **k)
    finally:
        NEW._diag.error_code = original
    return r, buf.getvalue()


def check_fallback(mode, log):
    expected = {
        "timeout": (httpx.ReadTimeout, "read timed out", "UPSTREAM_TIMEOUT"),
        "conn": (httpx.ConnectError, "connection refused", "UPSTREAM_CONNECT"),
        "http500": (httpx.HTTPStatusError, "HTTP 500", "UPSTREAM_HTTP"),
        "noresults": (KeyError, "results", "INTERNAL_EXCEPTION"),
        "badindex": (ValueError, "回傳格式不對", "VALUE_ERROR"),
        "badscore": (ValueError, "回傳格式不對", "VALUE_ERROR"),
    }
    kind, reason, code = expected[mode]
    check(f"退回（{mode}）：確實呼叫連線池和排序服務", len(POOL.calls) == 1 and len(FAKE.calls) == 1)
    check(f"退回（{mode}）：原因是預期錯誤，不是 AttributeError",
          bool(FALLBACK_ERRORS) and all(type(e) is kind and reason in str(e) for e in FALLBACK_ERRORS))
    check(f"退回（{mode}）：記錄正確錯誤代碼", log.strip() == f"[搜尋排序] 退回混合排序：{code}")


def setup_30():
    """30 則筆記，向量順序 n00 > n01 > … > n29；排序服務認為 n05 最相關、n12 第二。"""
    for n in range(30):
        STORE["n%02d" % n] = mem("n%02d" % n, "筆記 %d" % n)
    VEC["筆記"] = [("n%02d" % n, 0.9 - n * 0.01) for n in range(30)]
    FAKE.scores = {"筆記 5": 0.9, "筆記 12": 0.8}


BASE = ["n%02d" % n for n in range(10)]  # 沒重排時的前 10 名

# 0. 預設關：沒設 MEM0_RERANK_ENABLED 就是關的，網址、筆數、逾時是規格的預設值
check("預設關", NEW.RERANK_ENABLED is False)
check("預設網址", NEW.RERANK_URL == "http://rerank:8300")
# 預設前 N 則：2026-11-30 由 20 改 15（server.py 註解：200 題實測第 1 名、前 5 名命中沒掉，排序耗時變短；cd9f164 收進）。
# 先實跑保留預設值的案例；其餘案例才用 reset() 設回 20。
check("預設前 15 則", NEW.RERANK_TOPN == 15)
check("預設逾時 4 秒", NEW.RERANK_TIMEOUT == 4.0)

# 不經 reset()，啟用排序並保留載入時的預設 15。公開搜尋最多回 20 筆，觀察原排序函式的完整 30 筆輸出。
NEW.RERANK_ENABLED = True
setup_30()
FAKE.scores["筆記 16"] = 5.0
ranked = []
original_rerank = NEW._rerank


def observe_rerank(*args, **kwargs):
    result = original_rerank(*args, **kwargs)
    ranked.append((list(args[1]), list(result)))
    return result


NEW._rerank = observe_rerank
try:
    r, _ = search("筆記", limit=20)
finally:
    NEW._rerank = original_rerank
check("預設 15：公開搜尋只呼叫一次排序服務", len(FAKE.calls) == 1)
default_body = FAKE.calls[0]["json"] if FAKE.calls else {}
check("預設 15：實際送出 top_n=15", default_body.get("top_n") == 15)
check("預設 15：實際送出恰好前 15 筆全文", default_body.get("documents") == ["筆記 %d" % n for n in range(15)])
default_head = ["n05", "n12"] + ["n%02d" % n for n in range(15) if n not in (5, 12)]
default_tail = ["n%02d" % n for n in range(15, 30)]
check("預設 15：30 筆候選齊全，第 16～30 名保留混合排序順序",
      ranked == [(["n%02d" % n for n in range(30)], default_head + default_tail)])
check("預設 15：公開搜尋回重排前 15 筆再接原本第 16～20 名", ids(r) == (default_head + default_tail)[:20])

# 1. server.py（528e94a）的 _rerank 用字典記下服務結果，再穩定按分數排；
# 同分照服務順序，並非混合排序名次。讓假服務倒著回同分結果，避免兩種規則剛好一致。
# 沒進前 20 的仍接在後面照混合排序原序；回傳欄位不變。
reset(mode="reverse_ties")
setup_30()
r, log = search("筆記", limit=20)
check("正常：只呼叫一次排序服務", len(FAKE.calls) == 1)
check("正常：連線池呼叫一次並保留 options", POOL.calls == [{}])
c = FAKE.calls[0]
check("正常：打 {RERANK_URL}/v1/rerank", c["url"] == "http://rerank:8300/v1/rerank")
check("正常：body 有 model／query／documents／top_n", set(c["json"]) == {"model", "query", "documents", "top_n"})
check("正常：只送前 20 則、top_n=20", len(c["json"]["documents"]) == 20 and c["json"]["top_n"] == 20)
check("正常：送的是混合排序前 20 名的全文", c["json"]["documents"] == ["筆記 %d" % n for n in range(20)])
check("正常：帶逾時 4 秒", c["timeout"] == 4.0)
want = ["n05", "n12"] + ["n%02d" % n for n in range(19, -1, -1) if n not in (5, 12)]
check("正常：前 20 名照排序分數重排，同分照服務順序（刻意反轉）", ids(r) == want)
check("正常：預設 10 則照樣截斷", ids(search("筆記")[0]) == want[:10])
check("正常：欄位跟沒排序時一樣", set(r[0]) == {"id", "type", "project", "agent", "date", "text", "chars", "score"})
check("正常：不印退回的 log", "退回" not in log)
NEW.RERANK_TOPN = 5
r, _ = search("筆記", limit=20)
check("前 N 之內同分照服務倒序，之外保留混合排序順序（N=5）",
      ids(r) == ["n04", "n03", "n02", "n01", "n00"] + ["n%02d" % n for n in range(5, 20)])
check("N=5 時只送 5 則", len(FAKE.calls[-1]["json"]["documents"]) == 5)
NEW.RERANK_TOPN = 20
FAKE.scores = {"筆記 5": 0.9, "筆記 25": 5.0}
check("第 21 名以後就算分數高也不會被拉上來（根本沒送）", "n25" not in ids(search("筆記")[0]))

# 服務刻意不排好，驗程式自己的分數排序，不能只靠假服務排完的順序。
reset(mode="unsorted")
setup_30()
r, _ = search("筆記", limit=20)
check("服務未排序：程式仍照分數由高到低排，同分保留服務順序",
      ids(r) == ["n05", "n12"] + ["n%02d" % n for n in range(20) if n not in (5, 12)])

# 部分評分刻意低分先回；有分數的排前面，其餘頭段與未送出的尾段都不能漏。
reset(mode="partial")
setup_30()
NEW.RERANK_TOPN = 15
ranked.clear()
NEW._rerank = observe_rerank
try:
    r, log = search("筆記", limit=20)
finally:
    NEW._rerank = original_rerank
partial_order = ["n05", "n12"] + ["n%02d" % n for n in range(15) if n not in (5, 12)]
partial_order += ["n%02d" % n for n in range(15, 30)]
check("部分評分：只送前 15 筆、呼叫一次且沒有退回",
      len(FAKE.calls) == 1 and FAKE.calls[0]["json"]["top_n"] == 15
      and FAKE.calls[0]["json"]["documents"] == ["筆記 %d" % n for n in range(15)] and "退回" not in log)
check("部分評分：完整 30 筆依分數、未評分原序、未送出原序排列且不重不漏",
      ranked == [(["n%02d" % n for n in range(30)], partial_order)])
check("部分評分：公開搜尋回重排後前 20 筆", ids(r) == partial_order[:20])

# 每則截在 RERANK_DOC_CHARS 字以內
old_ids = {"n%02d" % n for n in range(30)}
warm_before_replace("第一次", old_ids)
reset(advance_clock=False)
STORE["long"] = mem("long", "長" * 5000)
STORE["short"] = mem("short", "短")
VEC["長短"] = [("long", 0.6), ("short", 0.5)]
search("長短")
check("每則最多送 1500 字", [len(d) for d in FAKE.calls[0]["json"]["documents"]] == [1500, 1])
changed_ids = {m["id"] for m, _ in NEW._kw_corpus()}
check("第一次換資料後關鍵字語料只有完整新 ID，舊 ID 全消失",
      changed_ids == {"long", "short"} and not changed_ids.intersection(old_ids))

# 只有一個候選就不呼叫
old_ids = {"long", "short"}
warm_before_replace("第二次", old_ids)
reset(advance_clock=False)
STORE["a"] = mem("a", "只有一則")
VEC["只有"] = [("a", 0.6)]
r, _ = search("只有")
check("只有一個候選時不呼叫排序服務", FAKE.calls == [] and ids(r) == ["a"])
check("只有一個候選時不開連線池", POOL.calls == [])
changed_ids = {m["id"] for m, _ in NEW._kw_corpus()}
check("第二次換資料後關鍵字語料只有完整新 ID，舊 ID 全消失",
      changed_ids == {"a"} and not changed_ids.intersection(old_ids))

# 2. 逾時、連不上：退回原排序、記一行 log、搜尋不報錯
for mode, label in (("timeout", "逾時"), ("conn", "連不上")):
    reset(mode=mode)
    setup_30()
    try:
        r, log = search("筆記")
        check(f"{label}：退回原本的排序", ids(r) == BASE)
        check(f"{label}：記一行 log", log.count("[搜尋排序] 退回混合排序") == 1 and len(log.strip().splitlines()) == 1)
        check_fallback(mode, log)
    except Exception as e:
        check(f"{label}：搜尋不能失敗（丟出 {e!r}）", False)

# 3. 回錯：HTTP 500、少了 results、index 超出範圍、分數不是數字，都退回原排序
for mode in ("http500", "noresults", "badindex", "badscore"):
    reset(mode=mode)
    setup_30()
    try:
        r, log = search("筆記")
        check(f"回錯（{mode}）：退回原本的排序並記 log", ids(r) == BASE and "[搜尋排序] 退回混合排序" in log)
        check_fallback(mode, log)
    except Exception as e:
        check(f"回錯（{mode}）：搜尋不能失敗（丟出 {e!r}）", False)

# 4. 開關關掉：完全不呼叫，結果跟沒這功能時一樣
reset(enabled=False)
setup_30()
r, log = search("筆記")
check("開關關掉：完全不呼叫排序服務", FAKE.calls == [])
check("開關關掉：完全不開連線池", POOL.calls == [])
check("開關關掉：維持混合排序", ids(r) == BASE)
check("開關關掉：分數由高到低", [x["score"] for x in r] == sorted((x["score"] for x in r), reverse=True))
check("開關關掉：沒有 log", log == "")

# 5. 保險絲（2026-12-14）：連續 3 次失敗就跳脫，冷卻內直接用混合排序、完全不打；冷卻到期放一次試探
check("保險絲預設：3 次跳、冷卻 60 秒、慢於 2500 ms 算一次警告",
      NEW.RERANK_TRIP == 3 and NEW.RERANK_COOLDOWN == 60.0 and NEW.RERANK_SLOW_MS == 2500.0)
reset(mode="timeout")
setup_30()
trips0 = NEW._rk["trips"]
logs = [search("筆記")[1] for _ in range(3)]
check("保險絲：連續 3 次逾時都有真的打過去", len(FAKE.calls) == 3)
check("保險絲：第 3 次失敗時才跳脫、只記一行",
      "保險絲跳脫" in logs[2] and "保險絲跳脫" not in logs[0] + logs[1] and NEW._rk["trips"] == trips0 + 1)
check("保險絲：跳脫後狀態是 open", NEW.rerank_breaker()["state"] == "open")
FAKE.calls.clear(); POOL.calls.clear()
r, log = search("筆記")
check("保險絲：跳脫中不打排序服務、不開連線池", FAKE.calls == [] and POOL.calls == [])
check("保險絲：跳脫中照樣回混合排序", ids(r) == BASE)
check("保險絲：跳脫中不洗 log", log == "")
# 用假時鐘真的走過冷卻：59 秒還在跳脫，61 秒到期
CLOCK.now += 59
check("保險絲：冷卻 59 秒時還在跳脫", NEW._rk_allow() is False)
CLOCK.now += 2
check("保險絲：冷卻到期但還沒試探成功，狀態仍是 open（警報不會提早消失）", NEW.rerank_breaker()["state"] == "open")
check("保險絲：冷卻到期放第一個人去試探", NEW._rk_allow() is True)
check("保險絲：試探還沒回來，第二個人照樣跳過", NEW._rk_allow() is False)
NEW._rk["probe_until"] = 0.0  # 收掉上面手動放出去的試探
# 冷卻到期：放一次試探；試探成功就恢復
FAKE.mode = "ok"
r, log = search("筆記")
check("保險絲：冷卻到期放一次試探", len(FAKE.calls) == 1)
check("保險絲：試探成功就恢復（closed、警告歸零）", NEW.rerank_breaker()["state"] == "closed" and NEW._rk["strikes"] == 0)
check("保險絲：恢復後照重排序結果", ids(r)[:2] == ["n05", "n12"])
# 試探又失敗：馬上再跳、不必再等 3 次
FAKE.mode = "conn"
for _ in range(3):
    search("筆記")
CLOCK.now += 61
FAKE.calls.clear()
search("筆記")
check("保險絲：試探失敗只打 1 次就回到 open", len(FAKE.calls) == 1 and NEW.rerank_breaker()["state"] == "open")
FAKE.calls.clear()
search("筆記")
check("保險絲：試探失敗後的下一次搜尋不打", FAKE.calls == [])
# 成功但太慢：結果照用，但累積 3 次也會跳脫
reset(mode="ok")
setup_30()
NEW.RERANK_SLOW_MS = 0.0001
outs = [search("筆記")[0] for _ in range(3)]
check("保險絲：慢但成功的結果照用", all(ids(o)[:2] == ["n05", "n12"] for o in outs))
check("保險絲：連續 3 次太慢也跳脫", NEW.rerank_breaker()["state"] == "open" and NEW._rk["last_code"] == "SLOW")
# 失敗中間夾一次正常：警告歸零，不會跳
reset(mode="timeout")
setup_30()
search("筆記"); search("筆記")
FAKE.mode = "ok"; search("筆記")
FAKE.mode = "timeout"; search("筆記"); search("筆記")
check("保險絲：不連續的失敗不跳脫", NEW.rerank_breaker()["state"] == "closed" and NEW._rk["strikes"] == 2)
reset(enabled=False)
check("保險絲：沒開重排序時狀態是 off", NEW.rerank_breaker()["state"] == "off")

print("\n全部通過" if not fails else "\n有 %d 項失敗：%s" % (len(fails), "、".join(fails)))
sys.exit(1 if fails else 0)
