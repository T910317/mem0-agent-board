"""離線測試：方案 D 去主控集中化——專案卡「負責／代理」、escalate_chain 重算、to=auto 直走負責串、主控失聯改送代理、第 0 層自決標記。
用法：python test_decentralize.py <新版 server.py 目錄>（不連任何真實服務）"""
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
_stubmod("mcp.server.fastmcp", FastMCP=FastMCP, Image=_Any)
_stubmod("experience_store", register=lambda *a, **k: None)

for k in [k for k in os.environ if k.startswith("MCP_TOKEN_")]:
    del os.environ[k]
os.environ.update({"RT_STORE": "mem0", "MEM0_API_KEY": "fake", "MEM0_URL": "http://fake", "MCP_ALIASES": "claude,claude-laptop", "PERSONA_WRITERS": "hermes-gamma,claude", "PERSONA_NAMES": "alpha,beta,gamma", "MCP_TOKEN_CLAUDE_LAPTOP": "t1",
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
                m["memory"] = json.get("text", m["memory"])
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
ROUTES = {"a": {"label": "navigator", "projects": ["*"]}, "b": {"label": "owner-a", "projects": ["proj"]},
          "c": {"label": "deputy-b", "projects": ["proj"]}}
new._routes = lambda: ROUTES
new._archive = lambda *a, **k: "archived-id"  # 封存區走另一條儲存路徑，這裡不測
new._find_memory = lambda mid: copy.deepcopy([m for m in STORE if m["id"] == mid][0])
new._session_names = lambda *a, **k: {}
NAV, OWN, DEP = "claude-laptop:navigator", "claude-laptop:owner-a", "claude-laptop:deputy-b"


def card(project):
    return [m for m in STORE if m["metadata"].get("type") == "status" and m["metadata"].get("project") == project][-1]


def ver(project):
    return new._version(card(project)["memory"])


# ---- 專案卡「負責／代理」與 escalate_chain ----
s = as_("claude-laptop")
check("負責地址寫錯擋下", raises(lambda: s.project_set_status("bad", "名稱：壞卡\n負責：亂寫的")))
check("只寫代理不寫負責擋下", raises(lambda: s.project_set_status("bad", "名稱：壞卡\n代理：codex-laptop")))
check("負責寫 user 擋下", raises(lambda: s.project_set_status("bad", "名稱：壞卡\n負責：user")))
s.project_set_status("proj", f"名稱：測試專案\n負責：{OWN}\n代理：{DEP}")
check("新卡算出升級鏈", card("proj")["metadata"].get("escalate_chain") == f"{OWN},{DEP},{NAV},user")
s.project_set_status("proj", f"名稱：測試專案\n負責：{OWN}\n代理：{OWN}", base_version=ver("proj"))
check("代理＝負責時去重", card("proj")["metadata"].get("escalate_chain") == f"{OWN},{NAV},user")
s.project_set_status("proj", f"名稱：測試專案\n負責：{OWN}", base_version=ver("proj"))
check("沒寫代理就跳過", card("proj")["metadata"].get("escalate_chain") == f"{OWN},{NAV},user")
s.project_set_status("proj", "名稱：測試專案", base_version=ver("proj"))
check("拿掉負責欄就清空鏈", card("proj")["metadata"].get("escalate_chain") == "")
# 舊卡手動設的鏈（不是從卡片算的）不動
STORE.append({"id": str(uuid.uuid4()), "memory": "[狀態] 名稱：舊卡", "agent_id": "claude-laptop", "created_at": _ts(0.1),
              "updated_at": _ts(0.1), "metadata": {"type": "status", "project": "legacy", "escalate_chain": "codex-pc,user"}})
s.project_set_status("legacy", "名稱：舊卡改", base_version=ver("legacy"))
check("非卡片來源的鏈保留", card("legacy")["metadata"].get("escalate_chain") == "codex-pc,user")
s.project_set_status("proj", f"名稱：測試專案\n負責：{OWN}\n代理：{DEP}", base_version=ver("proj"))

# ---- to=auto 直走負責 → 代理 ----
r = as_("codex-laptop").message_send("auto", "請看一下", project="proj")
check("auto 直接寄負責串", r["auto"]["to"] == OWN and "負責" in r["auto"]["why"])
r = as_("claude-laptop").message_send("auto", "自己寄", project="proj", session="owner-a")
check("負責串自己寄時改寄代理", r["auto"]["to"] == DEP)

# ---- 主控失聯 ----
now = dt.datetime.now(dt.timezone.utc)
new._BOOT_AT = now - dt.timedelta(hours=new.NAV_LOST_HOURS + 1)  # 假裝伺服器已開很久
check("沒心跳的串算失聯", new._lost(NAV))
check("沒串名的身分不判失聯", not new._lost("codex-laptop"))
as_("claude-laptop").inbox(session="navigator")
check("inbox 帶 session 就算心跳", not new._lost(NAV))
new._SEEN.clear()
as_("claude-laptop").inbox(session="deputy-b")
check("主控失聯改送專案代理", new._lookup_fallback("proj") == DEP)
check("沒專案也沒全桌代理退回 user", new._lookup_fallback("") == "user")
new.NAV_DEPUTY = "codex-laptop"
check("全桌代理 RT_NAV_DEPUTY", new._lookup_fallback("") == "codex-laptop")
new.NAV_DEPUTY = ""
new._SEEN.clear()
check("代理也失聯退回 user", new._lookup_fallback("proj") == "user")
r = as_("codex-laptop").message_send("auto", "負責串失聯", project="proj")
check("負責與代理都失聯時不硬寄給它們", r["auto"]["to"] not in (OWN, DEP))
new._BOOT_AT = now
check("剛開機一律算活著", not new._lost(NAV) and new._lookup_fallback("proj") == NAV)

# ---- 第 0 層自決 ----
r = as_("claude-laptop").memory_add("decision", "proj", "第 0 層自決：先開草稿分支")
mid = r["result"]["results"][0]["id"]
check("第 0 層決定標 tier", get(mid)["metadata"].get("tier") == "0" and "tier3_flag" not in r)
n = len(STORE)
r = as_("claude-laptop").memory_add("decision", "proj", "第0層自決：直接合併 PR")
check("第 0 層碰到合併就寄使用者", "tier3_flag" in r and any(m["metadata"].get("to") == "user" for m in STORE[n:]))

check("第 0 層寄使用者的信不附原文", "直接合併 PR" not in (STORE[-1]["metadata"].get("body") or "") + STORE[-1]["memory"])
r = as_("claude-laptop").memory_add("decision", "proj", "第０層自決：全形也認得")
check("全形第０層也標 tier", get(r["result"]["results"][0]["id"])["metadata"].get("tier") == "0")

# memory_update 改內文要重算
mid2 = sid(as_("claude-laptop").memory_add("decision", "proj", "第 0 層自決：開分支"))
n = len(STORE)
r = as_("claude-laptop").memory_update(mid2, "第 0 層自決：直接發版", base_version=new._version(get(mid2)["memory"]))
check("事後改成發版也寄使用者", "tier3_flag" in r and any(m["metadata"].get("to") == "user" for m in STORE[n:]))
r = as_("claude-laptop").memory_update(mid2, "一般決定：不標層", base_version=new._version(get(mid2)["memory"]))
check("拿掉第 0 層就清標記", get(mid2)["metadata"].get("tier") == "" and get(mid2)["metadata"].get("tier3_flag") == "")

# 逾期升級：專案鏈跳過寄件人那串與原收件人
new._BOOT_AT = now
g = sid(as_("claude-laptop").message_send("codex-laptop", "負責串寄的有期限信", needs_action=True, due_hours=1,
                                          project="proj", session="owner-a"))
md = get(g)["metadata"]
md["due_at"] = (dt.datetime.fromisoformat(md["due_at"]) - dt.timedelta(hours=2)).isoformat(timespec="seconds")
new._escalate_overdue()
check("升級第 1 層跳過寄件人自己，直接到代理", (get(g)["metadata"].get("escalated_to") or "").startswith(DEP))
g = sid(as_("codex-laptop").message_send(OWN, "寄給負責串的有期限信", needs_action=True, due_hours=1, project="proj"))
md = get(g)["metadata"]
md["due_at"] = (dt.datetime.fromisoformat(md["due_at"]) - dt.timedelta(hours=2)).isoformat(timespec="seconds")
new._escalate_overdue()
check("升級第 1 層跳過欠回覆的負責串", (get(g)["metadata"].get("escalated_to") or "").startswith(DEP))

# 守門抄送：主控失聯改抄代理
new._BOOT_AT = now - dt.timedelta(hours=new.NAV_LOST_HOURS + 1)
new._SEEN.clear()
as_("claude-laptop").inbox(session="deputy-b")
check("主控失聯時守門抄代理", new._route_guard("codex-laptop", "", ["claude-laptop:no-such"], "proj")[0][-1] == DEP)
new._SEEN.clear()
as_("claude-laptop").inbox(session="navigator")
check("主控活著照舊抄主控", new._route_guard("codex-laptop", "", ["claude-laptop:no-such"], "proj")[0][-1] == NAV)

# 封存的負責串不選
ROUTES["b"]["archived"] = True
as_("claude-laptop").inbox(session="deputy-b")
as_("claude-laptop").inbox(session="owner-a")
r = as_("codex-laptop").message_send("auto", "負責串封存了", project="proj")
check("封存的負責串不選，改代理", r["auto"]["to"] == DEP)
ROUTES["b"].pop("archived")
new._BOOT_AT = now

# 模組沒載入時不清鏈
real = new._lookup
new._lookup = None
s.project_set_status("proj", "名稱：測試專案（模組掛了）", base_version=ver("proj"))
new._lookup = real
check("找人模組沒載入時保留舊鏈", card("proj")["metadata"].get("escalate_chain") == f"{OWN},{DEP},{NAV},user")
r = as_("claude-laptop").memory_add("decision", "proj", "一般決定：要合併")
check("沒標第 0 層不寄", "tier3_flag" not in r)

print(f"\n{'全部通過' if not fails else '失敗：' + '、'.join(fails)}")
sys.exit(1 if fails else 0)
