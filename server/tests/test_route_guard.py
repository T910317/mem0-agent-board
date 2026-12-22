"""離線測試：寄信串名守門。
用法：python test_route_guard.py <server.py 目錄>（不連任何真實服務，_st_add 被攔截不寫資料庫）"""
import importlib.util
import json
import os
import time
import shutil
import sys
import tempfile
import types

SRC = sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="route-guard-")
UI = os.path.join(TMP, "ui")
os.makedirs(UI)
ROUTES = {"local_00000001-0000-0000": {"label": "navigator"},
          "local_00000002-0000-0000": {"label": "demo-thread-a"},
          "local_00000003-0000-0000": {"label": "demo-thread-b", "archived": "2026-11-20"}}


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


for n in ["httpx", "starlette", "starlette.concurrency", "starlette.requests", "starlette.responses",
          "mcp", "mcp.server", "mcp.server.transport_security"]:
    _stubmod(n)
_stubmod("mcp.server.mcpserver", MCPServer=FastMCP, Image=_Any)
_stubmod("mcp.server.mcpserver.exceptions", ToolError=type("ToolError", (Exception,), {}))
_stubmod("mcp.shared.exceptions", MCPError=type("MCPError", (Exception,), {}))
_stubmod("experience_store", register=lambda *a, **k: None)
for k in [k for k in os.environ if k.startswith("MCP_TOKEN_")]:
    del os.environ[k]
os.environ.update({"RT_STORE": "mem0", "MEM0_API_KEY": "fake", "MEM0_URL": "http://fake", "MCP_ALIASES": "claude,claude-laptop", "PERSONA_OWNERS": "hermes-gamma:gamma;claude:alpha", "PERSONA_NAMES": "alpha,beta,gamma",
                   "MCP_TOKEN_CLAUDE_LAPTOP": "t1", "MCP_TOKEN_CODEX_LAPTOP": "t2", "MCP_TOKEN_CODEX_PC": "t3",
                   "MCP_TOKEN_HERMES_GAMMA": "t5", "MCP_TOKEN_GEMINI_B": "t6",
                   "BOARD_USER": "u", "BOARD_PASSWORD": "p" * 16, "MSG_ARCHIVE": "0",
                   "MONITOR_DIR": os.path.join(TMP, "mon"), "MONITOR_ON": "0", "UI_DIR": UI})

sys.path.insert(0, SRC)
spec = importlib.util.spec_from_file_location("srv", os.path.join(SRC, "server.py"))
S = importlib.util.module_from_spec(spec)
spec.loader.exec_module(S)

ROUTES_FILE = os.path.join(UI, "session-routes.json")
SENT = []


def fake_add(uid, agent, text, md):
    SENT.append({"text": text, "md": md})
    return {"id": "fake", "memory": text}


S._st_add = fake_add
S._find_message = lambda x: {"id": x}


def set_routes(data):
    if data is None:
        if os.path.exists(ROUTES_FILE):
            os.remove(ROUTES_FILE)
    else:
        with open(ROUTES_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    S._routes_cache.update(mtime=None, routes={})


def send(to, frm="codex-laptop", fs="", **kw):
    SENT.clear()
    res = S._send(frm, to, "測試", "", False, "general", "", from_session=fs, **kw)
    return res, SENT[-1]["md"]["to"], SENT[-1]["text"]


results = []


def check(name, ok):
    print(("PASS " if ok else "FAIL ") + name)
    results.append(ok)


NAV = "claude-laptop:navigator"
set_routes(ROUTES)

res, to, text = send("claude-laptop:demo-thread-c")
check("沒登記的串名：照寄並加預設收件人", to == f"claude-laptop:demo-thread-c,{NAV}" and NAV in text)
check("回傳有 rerouted 且是白話", isinstance(res.get("rerouted"), list) and "demo-thread-c" in res["rerouted"][0] and "預設收件人" in res["rerouted"][0])
check("rerouted 之外原本的 results 還在", res.get("results", [{}])[0].get("event") == "ADD")

res, to, _ = send("claude-laptop:demo-thread-b")
check("archived：加預設收件人", to == f"claude-laptop:demo-thread-b,{NAV}" and "rerouted" in res)

res, to, _ = send("claude-laptop:demo-thread-a")
check("有登記：不動、沒有 rerouted", to == "claude-laptop:demo-thread-a" and "rerouted" not in res)

res, to, _ = send("claude-laptop:local_00000002")
check("local_ 編號換成串名", to == "claude-laptop:demo-thread-a" and "rerouted" in res and "demo-thread-a" in res["rerouted"][0])

res, to, _ = send("claude-laptop:local_00000001")
check("local_ 換成預設收件人本人：不重複加", to == NAV)

try:
    send("claude-laptop:local_0000000")
    amb = False
except Exception as e:  # noqa: BLE001
    amb = "好幾個" in str(e)
check("local_ 編號寫太短、對到好幾個：擋下來，不猜", amb)

res, to, _ = send("claude-laptop:local_ffffffff")
check("local_ 路由表沒有：當沒登記加預設收件人", to.endswith(NAV) and "rerouted" in res)

res, to, _ = send("codex-laptop:whatever", frm="claude-laptop", fs="demo-thread-a")
check("寄給 codex 串名：不動", to == "codex-laptop:whatever" and "rerouted" not in res)
res, to, _ = send("claude", frm="codex-laptop")
check("寄給整個身分（沒串名）：不動", to == "claude" and "rerouted" not in res)
res, to, _ = send("user", frm="codex-laptop")
check("寄給 user：不動", to == "user" and "rerouted" not in res)
res, to, _ = send("codex", frm="claude-laptop", fs="demo-thread-a")
check("寄給 codex 群組：不動", to == "codex" and "rerouted" not in res)

res, to, _ = send("claude-laptop:demo-thread-c", frm="claude-laptop", fs="navigator")
check("預設收件人自己寄：不加預設收件人也不報錯", to == "claude-laptop:demo-thread-c")
res, to, _ = send("claude-laptop:demo-thread-c", frm="claude-laptop", fs="demo-thread-a")
check("別的串寄給沒登記的串：加預設收件人", to == f"claude-laptop:demo-thread-c,{NAV}")

res, to, _ = send("claude-laptop:demo-thread-c,claude-laptop:navigator")
check("已經有預設收件人：不重複", to == f"claude-laptop:demo-thread-c,{NAV}")
res, to, _ = send("claude:demo-thread-c,claude-laptop:navigator")
check("已經有預設收件人（舊名）：不重複", to.count("navigator") == 1)

eight = ",".join(f"claude-laptop:x{i}" for i in range(8))
res, to, _ = send(eight)
check("8 位都沒登記：可以多加預設收件人成第 9 位", len(to.split(",")) == 9)
try:
    send(",".join(f"claude-laptop:x{i}" for i in range(9)))
    check("原本 9 位仍擋", False)
except ValueError:
    check("原本 9 位仍擋", True)

try:
    send("claude-laptop:navigator", frm="claude-laptop", fs="navigator")
    check("寄給自己仍擋", False)
except ValueError:
    check("寄給自己仍擋", True)

# 預設收件人不叫 navigator：照路由表裡 projects 含 * 的那一串（PR 10 審查）
set_routes({"local_00000001-0000-0000": {"label": "demo-hub", "projects": ["*"]},
            "local_00000002-0000-0000": {"label": "demo-thread-a"}})
res, to, _ = send("claude-laptop:demo-thread-c")
check("預設串改名：抄給 projects 含 * 的那一串", to == "claude-laptop:demo-thread-c,claude-laptop:demo-hub" and "navigator" not in to)
res, to, _ = send("claude-laptop:demo-thread-c", frm="claude-laptop", fs="demo-hub")
check("預設串改名後自己寄：不加自己", to == "claude-laptop:demo-thread-c")

set_routes({})
res, to, _ = send("claude-laptop:demo-thread-c")
check("路由表是空的：完全不動", to == "claude-laptop:demo-thread-c" and "rerouted" not in res)
set_routes(None)
res, to, _ = send("claude-laptop:demo-thread-c")
check("路由表讀不到（檔案不存在）：完全不動", to == "claude-laptop:demo-thread-c" and "rerouted" not in res)

# 金魚複審 I#1：路由表 label 寫成 null／數字，公告欄動態不能整個 500
set_routes({"local_00000009-0000-0000": {"label": None}, "local_0000000a-0000-0000": {"label": 7},
            "local_0000000b-0000-0000": {"label": "demo-ok", "title": "好"}})
os.utime(ROUTES_FILE, (time.time() + 5, time.time() + 5))
try:
    nm = S._session_names()
    ok = nm.get("demo-ok") == "好"
except Exception:  # noqa: BLE001
    ok = False
check("路由表 label 不是字串：跳過那幾列，其他照常", ok)

shutil.rmtree(TMP, ignore_errors=True)
print(f"{sum(results)}/{len(results)} 項通過")
sys.exit(0 if all(results) else 1)
