"""離線測試：球帳本（預設期限＋ball_list）。
用法：python test_ball_ledger.py <新版 server.py 目錄>（不連任何真實服務）"""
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
os.environ.update({"RT_DEFAULT_DUE_HOURS": "24", "ESCALATE_TO": "codex-pc", "RT_STORE": "mem0", "MEM0_API_KEY": "fake", "MEM0_URL": "http://fake", "MCP_ALIASES": "claude,claude-laptop", "PERSONA_OWNERS": "hermes-gamma:gamma;claude:alpha", "PERSONA_NAMES": "alpha,beta,gamma", "MCP_TOKEN_CLAUDE_LAPTOP": "t1",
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


s = as_("claude-laptop")
# ---- 預設期限 ----
a = sid(s.message_send("codex-laptop", "沒寫期限要動手", needs_action=True, project="p"))
md = get(a)["metadata"]
check("沒寫期限的要動手信自動有期限", bool(md.get("due_at")) and md.get("due_default") == "yes" and md.get("due_hours") == "24.0")
o = sid(s.message_send("codex-laptop", "沒寫期限徵求意見", ask_opinion=True, project="p"))
check("徵求意見也自動有期限", get(o)["metadata"].get("due_default") == "yes")
n = sid(s.message_send("codex-laptop", "一般通知", project="p"))
check("一般通知（不用動手）不加期限", "due_at" not in get(n)["metadata"])
u = sid(s.message_send("user", "給使用者", needs_action=True, project="p"))
check("寄給使用者不加期限", "due_at" not in get(u)["metadata"])
al = sid(s.message_send("all", "全體", needs_action=True, project="p"))
check("寄給 all 不加期限", "due_at" not in get(al)["metadata"])
x = sid(s.message_send("codex-laptop", "自己寫期限", needs_action=True, due_hours=2, project="p"))
check("自己寫的期限優先、不標預設", get(x)["metadata"].get("due_hours") == "2.0" and "due_default" not in get(x)["metadata"])
z = sid(s.message_send("codex-laptop", "不要期限", needs_action=True, due_hours=-1, project="p"))
check("due_hours=-1 不要期限", "due_at" not in get(z)["metadata"])
check("其他負數照舊擋下（打錯字不默默變沒期限）", raises(lambda: s.message_send("codex-laptop", "負五", needs_action=True, due_hours=-5)))
mixed = sid(s.message_send("user,codex-laptop", "混合收件人", needs_action=True, project="p"))
check("混合收件人（user＋AI）照樣套預設期限", get(mixed)["metadata"].get("due_default") == "yes")
e = sid(s.message_send("codex-laptop", "只給升級鏈", needs_action=True, escalate_to="codex-pc", project="p"))
check("只給 escalate_to 也行（用預設期限）", get(e)["metadata"].get("escalate_to") == "codex-pc" and bool(get(e)["metadata"].get("due_at")))

# ---- 球帳本 ----
b = new.ball_list()
ids = {r["id"] for r in b["balls"]}
check("球帳本列出所有還沒接的球（含沒期限的）", {a, o, x, z, e} <= ids)
check("一般通知、寄給使用者的不算球", n not in ids and u not in ids)
check("沒期限的球標 due=none、有統計", [r for r in b["balls"] if r["id"] == z][0]["due"] == "none" and b["no_due"] >= 1)
check("依持球人統計", any(h["holder"] == "codex-laptop" and h["balls"] >= 5 for h in b["by_holder"]))
check("預設期限標出來", [r for r in b["balls"] if r["id"] == a][0].get("due_default") is True)

age(a, 30)  # 過期 6 小時
b = new.ball_list(overdue_only=True)
check("只看逾期：剛好那一顆，排第一", [r["id"] for r in b["balls"]] == [a] and b["balls"][0]["late_hours"] >= 5.9)
check("holder 篩選", new.ball_list(holder="codex-pc")["total"] == 0 and new.ball_list(holder="codex")["total"] >= 5)
check("project 篩選", new.ball_list(project="other")["total"] == 0)

# 逾期升級：預設期限的球也照 ESCALATE_TO 升級
done = new._escalate_overdue()
check("預設期限的球逾期會自動升級", a in done)
b = new.ball_list(overdue_only=True)
check("帳本看得到升到第幾層、給誰", b["balls"][0].get("escalated_level") == 1 and b["balls"][0].get("escalated_to") == "codex-pc")
esc = [m for m in STORE if (m["metadata"].get("escalation_of") == a)]
check("升級信本身沒有被加預設期限（不會升級升級信）", esc and "due_at" not in esc[0]["metadata"])
check("升級信不另算一顆球", esc and esc[0]["id"] not in {r["id"] for r in new.ball_list()["balls"]})

# 預設期限只升第一層：設成兩層鏈也不往下
new.ESCALATE_TO = "codex-pc,hermes-gamma"
d2 = sid(s.message_send("codex-laptop", "兩層鏈的預設期限球", needs_action=True, project="p"))
age(d2, 30)
new._escalate_overdue()
age(d2, 30)
new._escalate_overdue()
esc2 = [m for m in STORE if m["metadata"].get("escalation_of") == d2]
check("預設期限的球只升第一層一次", len(esc2) == 1 and esc2[0]["metadata"]["to"] == "codex-pc")
e2 = sid(s.message_send("codex-laptop", "自己給鏈的球", needs_action=True, escalate_to="codex-pc,hermes-gamma", project="p"))
age(e2, 30)
new._escalate_overdue()
age(e2, 30)
new._escalate_overdue()
check("自己給 escalate_to 的走完整條鏈", len([m for m in STORE if m["metadata"].get("escalation_of") == e2]) == 2)
new.ESCALATE_TO = "codex-pc"

# 接住：收件人回覆原信
as_("codex-laptop").message_send("claude-laptop", "做好了", reply_to=a, project="p")
check("回覆之後球不在帳本上", a not in {r["id"] for r in new.ball_list()["balls"]})
as_("claude-laptop").message_close(z, "不用了")
check("結案之後球不在帳本上", z not in {r["id"] for r in new.ball_list()["balls"]})

# 已讀未回
as_("codex-laptop").message_ack(o)
row = [r for r in new.ball_list()["balls"] if r["id"] == o]
check("讀了沒回還是球，標出誰讀了", row and row[0]["read"] == ["codex-laptop"])

# 太舊的不列
get(x)["created_at"] = _ts(40)
check("預設只看 30 天內", x not in {r["id"] for r in new.ball_list()["balls"]} and x in {r["id"] for r in new.ball_list(days=60)["balls"]})

# 剛逾期（0 小時）也排在逾期區；缺 from 的舊信不讓工具壞掉
j = sid(as_("claude-laptop").message_send("codex-laptop", "剛好到期", needs_action=True, project="p"))
md = get(j)["metadata"]
md["due_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=5)).isoformat(timespec="seconds")
check("剛逾期的球排在逾期區最前面之一", "late_hours" in [r for r in new.ball_list()["balls"] if r["id"] == j][0]
      and all("late_hours" in r for r in new.ball_list()["balls"][:new.ball_list()["overdue"]]))
STORE.append({"id": str(uuid.uuid4()), "memory": "x", "metadata": {"type": "message", "to": "codex-laptop", "needs_action": "yes",
              "project": "p", "subject": "沒有寄件人"}, "agent_id": "x", "created_at": _ts(), "updated_at": _ts()})
check("缺寄件人的舊信不讓帳本壞掉", new.ball_list()["total"] >= 1)
check("days=0 夾到 1 天", isinstance(new.ball_list(days=0)["total"], int))

print()
if fails:
    print("失敗：" + "、".join(fails))
    sys.exit(1)
print("全部通過")
