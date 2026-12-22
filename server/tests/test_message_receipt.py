"""離線測試：要求查收（receipt）、簽收記時間、四格狀態、寄件端回顯、逾期沒查收升級。
用法：python test_message_receipt.py <新版 server.py 目錄>（不連任何真實服務）"""
import copy
import json
import datetime as dt
import importlib.util
import os
import sys
import types
import uuid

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
    return m


class FastMCP:
    def __init__(self, *a, **k): pass
    def tool(self, *a, **k): return lambda f: f
    def __getattr__(self, n): return _Any()


for n in ["httpx", "starlette", "starlette.concurrency", "starlette.requests", "starlette.responses",
          "mcp", "mcp.server", "mcp.server.transport_security"]:
    _stubmod(n)
_stubmod("mcp.server.mcpserver", MCPServer=FastMCP, Image=_Any)
_stubmod("mcp.server.mcpserver.exceptions", ToolError=type("ToolError", (Exception,), {}))
_stubmod("mcp.shared.exceptions", MCPError=type("MCPError", (Exception,), {}))
_stubmod("experience_store", register=lambda *a, **k: None)

for k in [k for k in os.environ if k.startswith("MCP_TOKEN_")]:
    del os.environ[k]
os.environ.update({"RT_STORE": "mem0", "MEM0_API_KEY": "fake", "MEM0_URL": "http://fake", "MCP_ALIASES": "claude,claude-laptop", "PERSONA_OWNERS": "hermes-gamma:gamma;claude:alpha", "PERSONA_NAMES": "alpha,beta,gamma", "MCP_TOKEN_CLAUDE_LAPTOP": "t1",
                   "MCP_TOKEN_CODEX_LAPTOP": "t2", "MCP_TOKEN_CODEX_PC": "t3", "MCP_TOKEN_CODEX_MAX": "t4",
                   "MCP_TOKEN_HERMES_GAMMA": "t5", "MCP_TOKEN_HERMES_BETA": "t6"})

NOW = dt.datetime.now(dt.timezone.utc)
STORE = []
TICK = [0]


def _ts(days_ago=0.0):
    return (NOW - dt.timedelta(days=days_ago)).isoformat()


class FakeResp:
    def __init__(self, data=None): self._d = data or {}
    def raise_for_status(self): pass
    def json(self): return self._d


class FakeClient:
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def get(self, path, **k):
        return FakeResp(copy.deepcopy(get(path.rsplit("/", 1)[1])))
    def post(self, path, json=None, **k):
        mid = str(uuid.uuid4())
        TICK[0] += 1  # 每封晚一秒，才驗得到「新的在前」
        t = (NOW + dt.timedelta(seconds=TICK[0])).isoformat()
        STORE.append({"id": mid, "memory": json["messages"][0]["content"], "metadata": dict(json["metadata"]),
                      "agent_id": json.get("agent_id"), "created_at": t, "updated_at": t})
        return FakeResp({"results": [{"id": mid, "event": "ADD"}]})
    def put(self, path, json=None, **k):
        mid = path.rsplit("/", 1)[1]
        for m in STORE:
            if m["id"] == mid:
                m["metadata"] = dict(json["metadata"])
        return FakeResp()


def load(d, name):
    sys.path.insert(0, d)
    spec = importlib.util.spec_from_file_location(name, os.path.join(d, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.path.pop(0)
    mod._list_all = lambda: copy.deepcopy(STORE)
    if hasattr(mod, "STORE"):  # 2.0.0 起走儲存層；舊版（1.0.0）還是 _http
        mod.STORE.http = lambda: FakeClient()
    else:
        mod._http = lambda: FakeClient()
    mod._proj = lambda p: p.strip().lower()
    return mod



new = load(NEW_DIR, "server_new")


def as_(who):
    new.current_agent.set(who)
    return new


fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


def raises(fn):
    try:
        fn()
    except ValueError:
        return True
    return False


def get(mid): return [m for m in STORE if m["id"] == mid][0]
def sid(res): return res["result"]["results"][0]["id"]
def age(mid, hours):  # 把期限往前推，模擬時間過去
    md = get(mid)["metadata"]
    md["due_at"] = (dt.datetime.fromisoformat(md["due_at"]) - dt.timedelta(hours=hours)).isoformat(timespec="seconds")


STORE.append({"id": str(uuid.uuid4()), "memory": "x", "metadata": {"type": "note", "project": "p"}, "agent_id": "codex-laptop",
              "created_at": _ts(0.1), "updated_at": _ts(0.1)})


def rr(mid, who="claude-laptop"):
    return as_(who).message_readers(mid)[0]


def stages(mid, who="claude-laptop"):
    return {r["to"]: r["stage"] for r in rr(mid, who)["recipients"]}


# ---- 沒要求查收的信：行為不變，只是簽收多記時間 ----
plain = sid(as_("claude-laptop").message_send("codex-laptop", "一般信"))
check("一般信沒有 receipt 欄", "receipt" not in get(plain)["metadata"])
check("一般信 inbox 不多查收欄", "receipt_requested" not in [x for x in as_("codex-laptop").inbox() if x["id"] == plain][0])
check("沒勾要動手／徵求意見／查收，還是不能設期限", raises(lambda: as_("claude-laptop").message_send("codex-laptop", "x", due_hours=1)))
as_("codex-laptop").message_ack(plain)
ra = json.loads(get(plain)["metadata"]["read_at"])
check("簽收記誰＋時間（所有信都記）", list(ra) == ["codex-laptop"] and ra["codex-laptop"].endswith("+00:00"))
first = ra["codex-laptop"]
as_("codex-laptop").message_ack(plain)
check("重複簽收不改時間", json.loads(get(plain)["metadata"]["read_at"])["codex-laptop"] == first)

# ---- 要求查收：四格 ----
res = as_("claude-laptop").message_send("codex-laptop,codex-pc,user", "請確認收到新規則", receipt=True, session="writer")
a = sid(res)
check("receipt 記在信上、內文有提示", get(a)["metadata"].get("receipt") == "yes" and "要求查收" in get(a)["memory"])
check("寄出回傳有查進度的說明", "message_readers" in res.get("receipt", ""))
row = [x for x in as_("codex-laptop").inbox() if x["id"] == a][0]
check("收件人 inbox 看得到要求查收", row.get("receipt_requested") is True and "message_ack" in row.get("receipt_hint", ""))
check("一開始兩位待查收、使用者不適用",
      stages(a) == {"codex-laptop": "pending", "codex-pc": "pending", "user": "n/a"})
as_("codex-laptop").message_ack(a)
r = rr(a)
cl = [x for x in r["recipients"] if x["to"] == "codex-laptop"][0]
check("簽收後變已查收，寄件人看得到誰＋時間", cl["stage"] == "acked" and cl["acked"][0]["by"] == "codex-laptop"
      and cl["acked"][0]["at"].endswith("+00:00"))
check("summary 一行看得懂", r["summary"] == "待查收 1／已查收 1／不適用 1" and r["receipt"] is True)
o = [x for x in as_("codex-pc").message_readers(a)[0]["recipients"] if x["to"] == "codex-laptop"][0]
check("不是寄件人只看到格子、看不到時間", o["stage"] == "acked" and "at" not in o["acked"][0])
check("已讀不等於辦完：簽收後不會變已辦完", stages(a)["codex-laptop"] != "done")
rep = sid(as_("codex-pc").message_send("claude-laptop:writer", "收到，照辦", reply_to=a))
st = rr(a)
pc = [x for x in st["recipients"] if x["to"] == "codex-pc"][0]
check("沒先簽收直接回也算已回覆，附回信編號", pc["stage"] == "replied" and pc["replied"]["id"] == rep)
as_("claude-laptop").message_close(a, "大家都知道了", session="writer")
check("寄件人結案後全部已辦完", set(stages(a).values()) == {"done", "n/a"})
bc = {r["to"]: r.get("before_close") for r in rr(a)["recipients"]}
check("結案後仍看得出每位原本在哪一格", bc["codex-laptop"] == "acked" and bc["codex-pc"] == "replied")

# ---- 寄給某一串：別串不能代簽，也不能用回覆繞過 ----
b = sid(as_("codex-laptop").message_send("claude-laptop:t1", "請 t1 查收", receipt=True))
check("別串代簽被擋", raises(lambda: as_("claude-laptop").message_ack(b, session="t2")))
as_("claude-laptop").message_send("codex-laptop", "我是 t2 我來回", reply_to=b, session="t2")
check("別串回覆不推進那一串的格子", stages(b, "codex-laptop") == {"claude-laptop:t1": "pending"})
wa = as_("claude-laptop").message_ack(b)
check("寄給某一串：不帶串名簽收不算（記不到哪一串）", stages(b, "codex-laptop") == {"claude-laptop:t1": "pending"})
check("不帶串名簽收時，回傳告訴收件人要帶 session", "session=\"t1\"" in wa.get("warning", ""))
check("不帶串名簽收後，那一串的收件匣照樣列出這封", b in [x["id"] for x in as_("claude-laptop").inbox(session="t1", projects="general")])
as_("claude-laptop").message_ack(b, session="t1")
r = as_("codex-laptop").message_readers(b)[0]["recipients"][0]
check("那一串自己簽收才算，記成 身分:串名", r["stage"] == "acked" and r["acked"][0]["by"] == "claude-laptop:t1")

# ---- 舊信：改版前簽過、沒時間 ----
old = sid(as_("claude-laptop").message_send("codex-laptop", "舊信", receipt=True))
get(old)["metadata"]["read_by"] = "codex-laptop"
r = rr(old)["recipients"][0]
check("舊版已讀算已查收、時間寫舊版", r["stage"] == "acked" and r["acked"][0]["at"] == "舊版已讀，沒記時間")

# ---- 群組算一位 ----
g = sid(as_("claude-laptop").message_send("codex", "全組查收", receipt=True))
as_("codex-pc").message_ack(g)
check("寄給群組算一位，任一成員簽收就算", stages(g) == {"codex": "acked"})

# ---- mine：寄件端列表 ----
mine = as_("claude-laptop").message_readers(mine=True)
ids = [x["id"] for x in mine]
check("mine 列我寄的、要求查收、沒結案的", old in ids and g in ids and a not in ids and b not in ids)
check("mine 帶 session 只看本串", as_("claude-laptop").message_readers(mine=True, session="writer") == [])
check("沒給 ids 也沒 mine 擋下", raises(lambda: as_("claude-laptop").message_readers()))
check("ids 和 mine 同時給擋下", raises(lambda: as_("claude-laptop").message_readers(old, mine=True)))

# ---- 逾期沒查收 ----
c = sid(as_("claude-laptop").message_send("codex-laptop,codex-pc", "限時查收", receipt=True, due_hours=1, escalate_to="user"))
age(c, 2)
od = [x for x in as_("claude-laptop").message_overdue() if x["id"] == c][0]
check("只要求查收：沒簽也沒回就欠", sorted(od["owed"]) == ["codex-laptop", "codex-pc"])
as_("codex-laptop").message_ack(c)
od = [x for x in as_("claude-laptop").message_overdue() if x["id"] == c][0]
check("簽收就還清（不用回信）", od["owed"] == ["codex-pc"])
mine = as_("claude-laptop").message_readers(mine=True)
check("mine 逾期的排最前面", mine[0]["id"] == c and mine[0]["overdue"]["owed"] == ["codex-pc"])
n0 = len(STORE)
done = new._escalate_overdue()
escs = [m["metadata"] for m in STORE[n0:] if m["metadata"].get("escalation_of") == c]
esc = escs[0] if escs else {}
check("逾期沒查收只升級一封", len(escs) == 1)
n1 = len(STORE)
check("同一層重跑不再寄", c not in new._escalate_overdue() and len(STORE) == n1)
check("逾期沒查收會升級，主旨寫清楚", c in done and esc["to"] == "user" and esc["subject"].startswith("逾期沒查收"))
check("升級信寫查收進度", "查收進度" in esc["body"] and "codex-pc 待查收" in esc["body"])
as_("codex-pc").message_send("claude-laptop", "看到了", reply_to=c)
check("回覆也算還清", c not in [x["id"] for x in as_("claude-laptop").message_overdue()])

# ---- 要求查收＋要動手：照舊以回覆為準 ----
d = sid(as_("claude-laptop").message_send("codex-laptop", "查收並動手", receipt=True, needs_action=True, due_hours=1))
as_("codex-laptop").message_ack(d)
age(d, 2)
od = [x for x in as_("claude-laptop").message_overdue() if x["id"] == d]
check("要動手的信：簽收不算還清，要回覆", len(od) == 1 and od[0]["owed"] == ["codex-laptop"])

# ---- 撤回 ----
e = sid(as_("claude-laptop").message_send("codex-laptop", "寄錯了", receipt=True))
as_("claude-laptop").message_recall(e, "寄錯對象")
check("撤回的信顯示已撤回", stages(e) == {"codex-laptop": "recalled"})

# ---- 寄件時提醒：收件人從沒簽收過 ----
w = as_("claude-laptop").message_send("hermes-gamma", "你有在讀嗎", receipt=True)
check("點名從沒簽收過的身分會提醒", any("hermes-gamma" in x for x in w.get("receipt_warnings", [])))
w = as_("claude-laptop").message_send("codex-laptop", "你有在讀", receipt=True)
check("有簽收紀錄的不提醒", "receipt_warnings" not in w)

# ---- 寄件人自己簽收群組信不算（金魚 diff 審查 Major 1）----
h = sid(as_("codex-laptop").message_send("codex", "組內查收", receipt=True, due_hours=1))
as_("codex-laptop").message_ack(h)
check("寄件人自己簽收不算對方查收", stages(h, "codex-laptop") == {"codex": "pending"})
age(h, 2)
check("寄件人自己簽收不會讓逾期消失", h in [x["id"] for x in as_("codex-laptop").message_overdue()])
as_("codex-pc").message_ack(h)
check("其他成員簽收才算", stages(h, "codex-laptop") == {"codex": "acked"}
      and h not in [x["id"] for x in as_("codex-laptop").message_overdue()])

# ---- 寄件人帶串名寄群組信：自己別串或不帶串名簽收都不算（金魚第二輪 Major）----
h2 = sid(as_("codex-laptop").message_send("codex", "帶串名的組內查收", receipt=True, session="s1", due_hours=1))
as_("codex-laptop").message_ack(h2, session="s2")
as_("codex-laptop").message_ack(h2)
check("寄件人別串、不帶串名簽收群組信都不算", stages(h2, "codex-laptop") == {"codex": "pending"})
age(h2, 2)
check("寄件人自己簽收不讓群組信逾期消失", h2 in [x["id"] for x in as_("codex-laptop").message_overdue(session="s1")])
# 同身分寄給自己別串：別串簽收照算
h3 = sid(as_("claude-laptop").message_send("claude-laptop:t9", "給我自己的別串", receipt=True, session="t8"))
as_("claude-laptop").message_ack(h3, session="t9")
check("同身分寄給自己別串，別串簽收照算", stages(h3) == {"claude-laptop:t9": "acked"})

# ---- mine 帶 session：本串的列、別串的不列 ----
k = sid(as_("claude-laptop").message_send("codex-laptop", "本串查收", receipt=True, session="writer"))
mw = [x["id"] for x in as_("claude-laptop").message_readers(mine=True, session="writer")]
check("mine 帶 session：本串沒結案的有列、別串的沒列", mw == [k])

# ---- mine 排序：逾期晚越多越前，其餘新的在前 ----
p1 = sid(as_("claude-laptop").message_send("codex-laptop,codex-max", "晚一點的", receipt=True, due_hours=1))
p2 = sid(as_("claude-laptop").message_send("codex-laptop,codex-max", "晚很多的", receipt=True, due_hours=1))
age(p1, 2)
age(p2, 10)
order = [x["id"] for x in as_("claude-laptop").message_readers(mine=True)]
check("mine 排序：逾期晚越多越前", order.index(p2) < order.index(p1))
n1 = sid(as_("claude-laptop").message_send("codex-laptop", "沒期限舊的", receipt=True))
n2 = sid(as_("claude-laptop").message_send("codex-laptop", "沒期限新的", receipt=True))
order = [x["id"] for x in as_("claude-laptop").message_readers(mine=True)]
check("mine 排序：沒逾期的新的在前", n2 in order and n1 in order and order.index(n2) < order.index(n1)
      and order.index(p1) < order.index(n2))
late_n = sum(1 for x in as_("claude-laptop").message_readers(mine=True) if x.get("overdue"))
check("mine 排序：逾期的都在沒逾期的前面", all(x.get("overdue") for x in as_("claude-laptop").message_readers(mine=True)[:late_n]))

# ---- 非寄件人看不到回覆時間 ----
q = sid(as_("claude-laptop").message_send("codex-laptop,codex-pc", "回覆時間測試", receipt=True))
as_("codex-pc").message_send("claude-laptop", "回了", reply_to=q)
other = [x for x in as_("codex-laptop").message_readers(q)[0]["recipients"] if x["to"] == "codex-pc"][0]
mine_v = [x for x in as_("claude-laptop").message_readers(q)[0]["recipients"] if x["to"] == "codex-pc"][0]
check("非寄件人只看到已回覆格子、看不到回信編號和時間；寄件人看得到",
      other["stage"] == "replied" and "replied" not in other and mine_v["replied"].get("at") and mine_v["replied"]["id"])

# ---- 舊欄位相容：一般信 read／read_by 照舊 ----
r0 = as_("claude-laptop").message_readers(plain)[0]
check("一般信 read／read_by 照舊", r0["recipients"][0]["read"] is True and r0["recipients"][0]["read_by"] == ["codex-laptop"]
      and r0["receipt"] is False and r0["read_by"] == ["codex-laptop"])
check("一般信不給四格與 summary（不像有要求查收），但有簽收時間",
      "stage" not in r0["recipients"][0] and "summary" not in r0 and r0["recipients"][0]["acked"][0]["at"].endswith("+00:00"))

# ---- 只寄給使用者：提醒 ----
wu = as_("claude-laptop").message_send("user", "給本人看", receipt=True)
check("只寄給使用者會提醒看公告欄", any("使用者" in x for x in wu.get("receipt_warnings", [])))
wg = as_("claude-laptop").message_send("codex,hermes-gamma", "群組不點名提醒", receipt=True)
check("群組不提醒、點名的才提醒", [x.split(" ")[0] for x in wg.get("receipt_warnings", [])] == ["hermes-gamma"])

# ---- 信寄出後提醒出錯，寄信仍成功（金魚 diff 審查 Major 2）----
orig = new._receipt_warnings
new._receipt_warnings = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("儲存層斷線"))  # 模擬掃信失敗
n0 = len(STORE)
try:
    res = as_("claude-laptop").message_send("codex-laptop", "提醒會壞", receipt=True)
    ok = res.get("sent") is True and len(STORE) == n0 + 1
except Exception:
    ok = False
new._receipt_warnings = orig
check("寄件提醒出錯不影響寄信結果（不會害呼叫端重寄）", ok)

# ---- 已投遞（轉送站代蓋章 message_mark_delivered）：不算已讀 ----
d = sid(as_("claude-laptop").message_send("codex-laptop,claude-laptop:t9", "投遞測試", receipt=True, session="writer", due_hours=1))
check("一開始待查收", stages(d) == {"codex-laptop": "pending", "claude-laptop:t9": "pending"})
todo0, waits0 = new._is_todo(get(d)), new._waits(get(d))
rd = as_("codex-laptop").message_mark_delivered(d)
md_d = get(d)["metadata"]
check("message_ack 沒有 delivered 參數（不跟簽收混用）", "delivered" not in new.message_ack.__code__.co_varnames)
check("投遞後待辦不消失、等誰不變", new._is_todo(get(d)) == todo0 and new._waits(get(d)) == waits0)
check("回傳寫明不是簽收", "不是簽收" in rd.get("note", ""))
check("蓋投遞章回傳 delivered、只寫 delivered_at", rd.get("delivered") == d and "codex-laptop" not in (md_d.get("read_by") or "")
      and "codex-laptop" in json.loads(md_d["delivered_at"]) and "codex-laptop" not in json.loads(md_d.get("read_at") or "{}"))
check("投遞後格子變已投遞", stages(d)["codex-laptop"] == "delivered")
dl = [x for x in rr(d)["recipients"] if x["to"] == "codex-laptop"][0]
check("寄件人看得到投遞時間", dl["delivered"][0]["by"] == "codex-laptop" and dl["delivered"][0]["at"].endswith("+00:00"))
dl_o = [x for x in rr(d, "codex-pc")["recipients"] if x["to"] == "codex-laptop"][0]
check("非寄件人看不到投遞時間", "at" not in dl_o["delivered"][0])
check("投遞不算已讀：收件匣照樣列出", any(x["id"] == d and x["read"] is False for x in as_("codex-laptop").inbox()))
first_d = json.loads(get(d)["metadata"]["delivered_at"])["codex-laptop"]
as_("codex-laptop").message_mark_delivered(d)
check("重複投遞不改時間", json.loads(get(d)["metadata"]["delivered_at"])["codex-laptop"] == first_d)
age(d, 2)
owed = [x for x in as_("claude-laptop").message_overdue(session="writer") if x.get("id") == d]
check("投遞了沒簽收，逾期照樣算欠查收", owed and "codex-laptop" in owed[0].get("owed", []))
check("寄給某一串：不帶串名的投遞章直接拒絕、不寫", raises(lambda: as_("claude-laptop").message_mark_delivered(d))
      and "claude-laptop" not in json.loads(get(d)["metadata"]["delivered_at"]))
check("別串不能替 t9 蓋投遞章", raises(lambda: as_("claude-laptop").message_mark_delivered(d, session="t8")))
as_("claude-laptop").message_mark_delivered(d, session="t9")
check("那一串的投遞章才算", stages(d)["claude-laptop:t9"] == "delivered")
as_("codex-laptop").message_ack(d)
check("投遞後再簽收：變已查收", stages(d)["codex-laptop"] == "acked")
check("不是收件人不能蓋投遞章", raises(lambda: as_("hermes-gamma").message_mark_delivered(d)))
check("summary 有已投遞", "已投遞 1" in rr(d)["summary"])
mine_d = [x for x in as_("claude-laptop").message_readers(mine=True, session="writer") if x["id"] == d][0]
check("mine 清單把已投遞的算在還在等", "claude-laptop:t9" in mine_d["waiting"])
fd = new._receipt_feed(get(d), copy.deepcopy(STORE))
check("公告欄每位收件人一格＋時間", {x["to"]: x["label"] for x in fd} == {"codex-laptop": "已查收", "claude-laptop:t9": "已投遞"}
      and all(x.get("at") for x in fd))
plain2 = sid(as_("claude-laptop").message_send("codex-laptop", "一般信沒四格"))
check("一般信的公告欄資料沒有 receipt", "receipt" not in new._message_feed(get(plain2), copy.deepcopy(STORE)))
check("要求查收的信公告欄資料有 receipt", len(new._message_feed(get(d), copy.deepcopy(STORE))["receipt"]) == 2)
as_("claude-laptop").message_close(d, "好了", session="writer")
fc = {x["to"]: x for x in new._receipt_feed(get(d), copy.deepcopy(STORE))}
check("結案後公告欄寫已辦完、附原本在哪格", fc["claude-laptop:t9"]["label"] == "已辦完" and fc["claude-laptop:t9"]["before"] == "已投遞")

# 同一身分最多記 DELIVERED_PER_ID 個串，別的身分不受影響
g = sid(as_("claude-laptop").message_send("codex-laptop,hermes-gamma", "上限測試", receipt=True))
for i in range(new.DELIVERED_PER_ID):
    as_("codex-laptop").message_mark_delivered(g, session=f"s{i}")
check("同一身分蓋滿上限就不再多記", "skipped" in as_("codex-laptop").message_mark_delivered(g, session="over") and "codex-laptop:over" not in get(g)["metadata"]["delivered_at"])
as_("hermes-gamma").message_mark_delivered(g)
check("別的身分照樣蓋得上", stages(g)["hermes-gamma"] == "delivered")

check("沒要求查收的信不記投遞", "skipped" in as_("codex-laptop").message_mark_delivered(plain) and "delivered_at" not in get(plain)["metadata"])

print(f"\n{'全部通過' if not fails else f'失敗 {len(fails)} 項：' + '、'.join(fails)}")
sys.exit(1 if fails else 0)
