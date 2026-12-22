"""離線測試：回覆期限（due_hours）、逾期標記、message_overdue、自動升級只寄一次。
用法：python test_message_due.py <新版 server.py 目錄>（不連任何真實服務）"""
import copy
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
os.environ.update({"RT_DEFAULT_DUE_HOURS": "0", "RT_STORE": "mem0", "MEM0_API_KEY": "fake", "MEM0_URL": "http://fake", "MCP_ALIASES": "claude,claude-laptop", "PERSONA_OWNERS": "hermes-gamma:gamma;claude:alpha", "PERSONA_NAMES": "alpha,beta,gamma", "MCP_TOKEN_CLAUDE_LAPTOP": "t1",
                   "MCP_TOKEN_CODEX_LAPTOP": "t2", "MCP_TOKEN_CODEX_PC": "t3", "MCP_TOKEN_CODEX_MAX": "t4",
                   "MCP_TOKEN_HERMES_GAMMA": "t5", "MCP_TOKEN_HERMES_BETA": "t6"})

NOW = dt.datetime.now(dt.timezone.utc)
STORE = []


def _ts(days_ago=0.0):
    return (NOW - dt.timedelta(days=days_ago)).isoformat()


class FakeResp:
    def __init__(self, data=None): self._d = data or {}
    def raise_for_status(self): pass
    def json(self): return self._d


class FakeClient:
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def post(self, path, json=None, **k):
        mid = str(uuid.uuid4())
        STORE.append({"id": mid, "memory": json["messages"][0]["content"], "metadata": dict(json["metadata"]),
                      "agent_id": json.get("agent_id"), "created_at": _ts(), "updated_at": _ts()})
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


# 讓 codex-laptop、claude-laptop 算活躍
STORE.append({"id": str(uuid.uuid4()), "memory": "x", "metadata": {"type": "note", "project": "p"}, "agent_id": "codex-laptop",
              "created_at": _ts(0.1), "updated_at": _ts(0.1)})

# ---- 寄信參數檢查 ----
s = as_("claude-laptop")
check("沒 needs_action 也沒徵求意見不能設期限", raises(lambda: s.message_send("codex-laptop", "一般信", due_hours=2)))
check("期限超過上限擋下", raises(lambda: s.message_send("codex-laptop", "太久", needs_action=True, due_hours=200)))
check("期限負數＝不要期限（球帳本：用來關掉預設期限）", "due_at" not in get(sid(s.message_send("codex-laptop", "負的", needs_action=True, due_hours=-1)))["metadata"])
check("escalate_to 亂寫擋下", raises(lambda: s.message_send("codex-laptop", "亂寫", needs_action=True, due_hours=1, escalate_to="nobody")))

plain = sid(s.message_send("codex-laptop", "沒期限的信", needs_action=True))
check("沒期限的信不多欄位", "due_at" not in get(plain)["metadata"])
r_inbox = [x for x in as_("codex-laptop").inbox() if x["id"] == plain][0]
check("沒期限的信 inbox 輸出不多欄", "due_at" not in r_inbox and "overdue" not in r_inbox)

a = sid(as_("claude-laptop").message_send("codex-laptop", "請核 IP 清單", needs_action=True, due_hours=2, escalate_to="user"))
md = get(a)["metadata"]
check("有期限寫 due_at 與 escalate_to", bool(md.get("due_at")) and md.get("escalate_to") == "user")
check("內文註明期限", "期限" in get(a)["memory"])

# ---- 還沒到期 ----
check("未到期不算逾期", as_("claude-laptop").message_overdue() == [])
row = [x for x in as_("codex-laptop").inbox() if x["id"] == a][0]
check("未到期 inbox 有 due_at、overdue 是 None", row["due_at"] and row["overdue"] is None)

# ---- 讀了但沒回、到期 ----
as_("codex-laptop").message_ack(a)
check("ACK 後未到期就不列", a not in [x["id"] for x in as_("codex-laptop").inbox()])
age(a, 3)
rows = [x for x in as_("codex-laptop").inbox() if x["id"] == a]
check("逾期：ACK 過也繼續列出", len(rows) == 1 and rows[0]["overdue"] and rows[0]["overdue"]["owed"] == ["codex-laptop"])
od = as_("claude-laptop").message_overdue()
check("寄件人看得到逾期與誰欠", len(od) == 1 and od[0]["id"] == a and od[0]["late_hours"] >= 0.9)
check("別人看不到我的逾期（除非 everyone）", as_("codex-laptop").message_overdue() == []
      and len(as_("codex-laptop").message_overdue(everyone=True)) == 1)

# ---- 自動升級只寄一次 ----
n0 = len(STORE)
done = new._escalate_overdue()
check("升級寄出一封", done == [a] and len(STORE) == n0 + 1)
esc = STORE[-1]["metadata"]
check("升級信寄給 escalate_to、回覆原信、要動手", esc["to"] == "user" and esc["reply_to"] == a and esc["needs_action"] == "yes")
check("升級信不用翻前情也看得懂（主旨、誰欠、編號）", "請核 IP 清單" in esc["body"] and "codex-laptop" in esc["body"] and a in esc["body"])
check("原信記下 escalated", get(a)["metadata"].get("escalated_id") == STORE[-1]["id"])
check("第二輪不再寄", new._escalate_overdue() == [] and len(STORE) == n0 + 1)
check("message_overdue 顯示已升級", as_("claude-laptop").message_overdue()[0].get("escalated", {}).get("to") == "user")

# ---- 對方回了就不算逾期 ----
as_("codex-laptop").message_send("claude-laptop", "核完了", reply_to=a)
check("收件人回覆後不再逾期", as_("claude-laptop").message_overdue() == [])
check("收件人回覆後 inbox 不再列", a not in [x["id"] for x in as_("codex-laptop").inbox()])

# ---- 徵求意見：沒連線的也算欠 ----
b = sid(as_("claude-laptop").message_send("codex", "選哪個方案", ask_opinion=True, due_hours=1))
age(b, 2)
owed = as_("claude-laptop").message_overdue()[0]["owed"]
check("群組徵求意見：只算活躍沒回的，沒連線的不擋", owed == ["codex-laptop"])
check("沒有升級對象就只標逾期不寄", new._escalate_overdue() == [])

# ---- 結案就消失 ----
as_("claude-laptop").message_close(b, "改由主控裁定")
check("結案後不算逾期", as_("claude-laptop").message_overdue() == [])

# ---- 環境預設升級對象 ----
c = sid(as_("claude-laptop").message_send("codex-laptop", "跑測試", needs_action=True, due_hours=1))
age(c, 2)
new.ESCALATE_TO = "codex-pc"
n0 = len(STORE)
check("沒填 escalate_to 用 ESCALATE_TO", new._escalate_overdue() == [c] and STORE[-1]["metadata"]["to"] == "codex-pc")
new.ESCALATE_TO = ""

# ---- 送出時就擋的寫法 ----
check("升級鏈有寄件人自己擋下", raises(lambda: as_("claude-laptop").message_send("codex-laptop", "自己", needs_action=True, due_hours=1, escalate_to="claude-laptop")))
check("升級鏈重複擋下", raises(lambda: as_("claude-laptop").message_send("codex-laptop", "重複", needs_action=True, due_hours=1, escalate_to="user,user")))
check("身分打錯字擋下", raises(lambda: as_("claude-laptop").message_send("codex-laptop", "錯字", needs_action=True, due_hours=1, escalate_to="codex-lptop:foo")))
check("只給 escalate_to 不給期限擋下", raises(lambda: as_("claude-laptop").message_send("codex-laptop", "沒期限", needs_action=True, escalate_to="user")))
check("只寄給使用者不能設期限", raises(lambda: as_("claude-laptop").message_send("user", "催使用者", needs_action=True, due_hours=1)))

# ---- 寄不出（例如對象不在了）也記下、不重試 ----
d = sid(as_("claude-laptop").message_send("codex-laptop", "對象寄不出", needs_action=True, due_hours=1, escalate_to="codex-pc"))
age(d, 2)
_real_send = new._send
new._send = lambda *a, **k: (_ for _ in ()).throw(ValueError("模擬寄不出"))
n0 = len(STORE)
check("寄不出也記下", new._escalate_overdue() == [d] and len(STORE) == n0 and "寄不出" in get(d)["metadata"]["escalated_to"])
new._send = _real_send
check("寄不出不重試", new._escalate_overdue() == [])

# ---- 金魚審抓到的：同身分串間信，升級信和自己追問都不能清掉逾期 ----
h = sid(as_("claude-laptop").message_send("claude-laptop:worker", "串間要動手", needs_action=True, due_hours=2,
                                          session="boss", escalate_to="codex-pc,user"))
age(h, 3)
as_("claude-laptop").message_send("claude-laptop:worker", "還在嗎", reply_to=h, session="boss")
check("寄件人自己追問不算回", any(x["id"] == h for x in as_("claude-laptop").message_overdue(session="boss")))
check("串間信升級第 1 層", new._escalate_overdue() == [h] and STORE[-1]["metadata"]["escalation_of"] == h)
check("升級信不會讓逾期消失", any(x["id"] == h for x in as_("claude-laptop").message_overdue(session="boss")))
as_("claude-laptop").message_send("claude-laptop:boss", "我是別串亂回", reply_to=h, session="other")
check("同身分別串回覆不算指定那串回了", any(x["id"] == h for x in as_("claude-laptop").message_overdue(session="boss")))
age(h, 2)
check("串間信升級第 2 層", new._escalate_overdue() == [h] and STORE[-1]["metadata"]["to"] == "user")
as_("claude-laptop").message_send("claude-laptop:boss", "做完了", reply_to=h, session="worker")
check("指定那串回了就解除", not any(x["id"] == h for x in as_("claude-laptop").message_overdue(session="boss")))

# ---- 升級對象代回原信就算解決 ----
k = sid(as_("claude-laptop").message_send("codex-laptop", "代回測試", needs_action=True, due_hours=1, escalate_to="codex-pc,hermes-gamma"))
age(k, 2)
check("代回：先升級給 codex-pc", new._escalate_overdue() == [k])
as_("codex-pc").message_send("claude-laptop", "我替他回：已處理", reply_to=k)
check("升級對象代回就不再逾期", not any(x["id"] == k for x in as_("claude-laptop").message_overdue()))
age(k, 5)
check("代回後不再往下升級", new._escalate_overdue() == [])

# ---- 環境變數寫多層 ----
q = sid(as_("claude-laptop").message_send("codex-laptop", "環境變數多層", needs_action=True, due_hours=1, project="envchain"))
age(q, 2)
new.ESCALATE_TO = "codex-pc,hermes-gamma"
def esc_for(mid):
    return [x["metadata"]["to"] for x in STORE if x["metadata"].get("escalation_of") == mid]
check("環境變數第 1 層只寄第一位", q in new._escalate_overdue() and esc_for(q) == ["codex-pc"])
age(q, 1)
check("環境變數第 2 層", q in new._escalate_overdue() and esc_for(q) == ["codex-pc", "hermes-gamma"])
new.ESCALATE_TO = ""

# ---- 封存不吃掉有期限還沒結案的信 ----
check("有期限沒結案不封存", new._archive_due_one(dict(get(q), created_at=_ts(30)), NOW, new._list_all()) is False)
as_("claude-laptop").message_close(q, "收掉")
check("結案後照常封存", new._archive_due_one(dict(get(q), created_at=_ts(30)), NOW, new._list_all()) is True)

# ---- 測試信不升級 ----
e = sid(as_("claude-laptop").message_send("codex-laptop", "上線測試", needs_action=True, due_hours=1, project="inbox-test-1", escalate_to="user"))
age(e, 2)
check("測試信不升級", new._escalate_overdue() == [])

# ---- 升級鏈：一層一層往下，每層只寄一次 ----
f = sid(as_("claude-laptop").message_send("codex-laptop", "鏈式升級", needs_action=True, due_hours=2,
                                          escalate_to="codex-pc,claude-laptop:navigator,user"))
check("鏈寫進 metadata", get(f)["metadata"]["escalate_to"] == "codex-pc,claude-laptop:navigator,user")
check("超過 4 層擋下", raises(lambda: as_("claude-laptop").message_send("codex-laptop", "太多層", needs_action=True, due_hours=1,
                                                                    escalate_to="user,codex-pc,codex-max,hermes-beta,hermes-gamma")))
age(f, 3)  # 剛過期 1 小時
check("第 1 層寄給鏈的第一位", new._escalate_overdue() == [f] and STORE[-1]["metadata"]["to"] == "codex-pc")
check("同層不重寄", new._escalate_overdue() == [])
age(f, 2)  # 過期 3 小時 ≥ 1 個期限長度（2 小時）
check("再過一個期限寄第 2 層", new._escalate_overdue() == [f] and STORE[-1]["metadata"]["to"] == "claude-laptop:navigator")
age(f, 2)
check("第 3 層寄使用者", new._escalate_overdue() == [f] and STORE[-1]["metadata"]["to"] == "user"
      and "第 3 層" in STORE[-1]["metadata"]["subject"])
age(f, 10)
check("鏈走完就停", new._escalate_overdue() == [])
check("overdue 顯示第幾層", as_("claude-laptop").message_overdue()[0]["escalated"]["level"] == 3)

# ---- 專案卡的升級鏈 ----
STORE.append({"id": str(uuid.uuid4()), "memory": "[狀態] x", "agent_id": "claude-laptop", "created_at": _ts(0.1), "updated_at": _ts(0.1),
              "metadata": {"type": "status", "project": "chainproj", "escalate_chain": "hermes-gamma,user"}})
g = sid(as_("claude-laptop").message_send("codex-laptop", "照專案卡升級", needs_action=True, due_hours=1, project="chainproj"))
age(g, 2)
check("沒填 escalate_to 用專案卡的鏈", new._escalate_overdue() == [g] and STORE[-1]["metadata"]["to"] == "hermes-gamma")

# ---- 第二輪金魚審 ----
# 點名寄給沒連線的人（像失聯的對帳對象）的徵求意見：照樣算欠
o = sid(as_("claude-laptop").message_send("hermes-beta", "點名問失聯的人", ask_opinion=True, due_hours=1))
age(o, 2)
check("點名寄給沒連線的人：算欠", [x["owed"] for x in as_("claude-laptop").message_overdue() if x["id"] == o] == [["hermes-beta"]])
as_("claude-laptop").message_close(o, "測完")

# 鏈上寫群組，成員代回就算解決
g2 = sid(as_("claude-laptop").message_send("hermes-beta", "鏈寫群組", needs_action=True, due_hours=1, escalate_to="codex,user"))
age(g2, 2)
check("群組層：先寄 codex", g2 in new._escalate_overdue() and esc_for(g2) == ["codex"])
as_("codex-pc").message_send("claude-laptop", "群組成員代回", reply_to=g2)
check("群組成員代回就解決", not any(x["id"] == g2 for x in as_("claude-laptop").message_overdue()))
new._escalate_overdue()
check("解決後升級信自動結案", all(m["metadata"].get("closed_by") for m in STORE if m["metadata"].get("escalation_of") == g2)
      and any(m["metadata"].get("escalation_of") == g2 for m in STORE))
check("原信記 escalation_done", bool(get(g2)["metadata"].get("escalation_done")))

# 鏈上寫「身分:串名」：同身分別串回不算
g3 = sid(as_("codex-pc").message_send("hermes-beta", "鏈寫串地址", needs_action=True, due_hours=1, escalate_to="claude-laptop:navigator,user"))
age(g3, 2)
check("串地址層：先寄 navigator", g3 in new._escalate_overdue() and esc_for(g3) == ["claude-laptop:navigator"])
as_("claude-laptop").message_send("codex-pc", "無關的串亂回", reply_to=g3, session="random")
check("同身分別串回不算那層解決", any(x["id"] == g3 for x in as_("codex-pc").message_overdue()))
as_("claude-laptop").message_send("codex-pc", "主控回了", reply_to=g3, session="navigator")
check("那一串回了才算", not any(x["id"] == g3 for x in as_("codex-pc").message_overdue()))

# 收件人回的是寄件人的追問，也算回了原信
g4 = sid(as_("claude-laptop").message_send("codex-laptop", "回追問測試", needs_action=True, due_hours=1))
age(g4, 2)
fu = sid(as_("claude-laptop").message_send("codex-laptop", "還在嗎", reply_to=g4))
check("只有追問還算逾期", any(x["id"] == g4 for x in as_("claude-laptop").message_overdue()))
as_("codex-laptop").message_send("claude-laptop", "在，做完了", reply_to=fu)
check("回追問也算回了原信", not any(x["id"] == g4 for x in as_("claude-laptop").message_overdue()))

# 鏈不能有自己這一串
check("鏈有自己這一串擋下", raises(lambda: as_("claude-laptop").message_send("codex-laptop", "自己串", needs_action=True, due_hours=1,
                                                                    session="boss", escalate_to="claude-laptop:boss")))
check("同身分別串可以當鏈", sid(as_("claude-laptop").message_send("codex-laptop", "別串當鏈", needs_action=True, due_hours=1,
                                                                    session="boss", escalate_to="claude-laptop:navigator")) is not None)

# 第一次升級時把鏈固定在信上
STORE.append({"id": str(uuid.uuid4()), "memory": "[狀態] y", "agent_id": "claude-laptop", "created_at": _ts(0.1), "updated_at": _ts(0.1),
              "metadata": {"type": "status", "project": "freeze", "escalate_chain": "codex-pc,user"}})
fz = sid(as_("claude-laptop").message_send("codex-laptop", "鏈固定", needs_action=True, due_hours=1, project="freeze"))
age(fz, 2)
new._escalate_overdue()
check("第一次升級後鏈寫在信上", get(fz)["metadata"].get("escalate_to") == "codex-pc,user")

print(f"\n{'全部通過' if not fails else '失敗：' + '、'.join(fails)}")
sys.exit(1 if fails else 0)
