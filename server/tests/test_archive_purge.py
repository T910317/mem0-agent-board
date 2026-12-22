"""離線測試：回收桶讀回只讀那一筆、回收桶保存期限清理（2026-12-14）。
用法：python test_archive_purge.py <改版後 server.py 目錄>（用假的 Mem0，不連任何真實服務）"""
import datetime as dt
import importlib.util
import json
import os
import sys
import threading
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
os.environ.pop("MSG_ARCHIVE", None)
os.environ.update({"RT_STORE": "mem0", "MEM0_API_KEY": "fake", "MEM0_URL": "http://fake", "MCP_ALIASES": "claude,claude-laptop", "PERSONA_OWNERS": "hermes-gamma:gamma;claude:alpha", "PERSONA_NAMES": "alpha,beta,gamma",
                   "MCP_TOKEN_CLAUDE_LAPTOP": "t1", "MCP_TOKEN_CODEX_LAPTOP": "t2",
                   "RT_LIST_CACHE_S": "0"})  # 這個測試直接改假 Mem0 的資料（DB[...]）再讀，要關掉 _list_all 的短快取

NOW = dt.datetime.now(dt.timezone.utc)
DB = {}            # 假的 Mem0：id → 紀錄
CALLS = []
FAULT = {"add_mangle": False, "delete_noop": False}


def ago(days):
    return (NOW - dt.timedelta(days=days)).isoformat()


def put(i, text, user_id="roundtable", agent="codex-laptop", days=20, **md):
    DB[i] = {"id": i, "memory": text, "user_id": user_id, "agent_id": agent, "metadata": dict(md),
             "created_at": ago(days), "updated_at": ago(days)}
    return DB[i]


def msg(i, days=20, to="claude-laptop", frm="codex-laptop", subject="主旨", needs_action="no", read_by="claude-laptop", **md):
    return put(i, f"[訊息] {frm}→{to}｜{subject}", agent=frm, days=days, type="message", to=to, **{"from": frm},
               subject=subject, body="", needs_action=needs_action, read_by=read_by, project=md.pop("project", "mem0"),
               ref="", attachments="", **md)


def uid(n):
    return str(uuid.UUID(int=n))


class Resp:
    def __init__(self, d, code=200): self.d, self.status_code = d, code
    def raise_for_status(self): pass
    def json(self): return self.d


def _out(r):
    return {k: (dict(v) if k == "metadata" else v) for k, v in r.items()}


class Client:
    def __enter__(self): return self
    def __exit__(self, *a): return False

    def get(self, path, params=None):
        CALLS.append(("get", path, (params or {}).get("user_id")))
        if path == "/memories":
            return Resp({"results": [_out(r) for r in DB.values() if r["user_id"] == params["user_id"]]})
        r = DB.get(path[len("/memories/"):])
        return Resp(_out(r) if r else None)

    def post(self, path, json=None):
        CALLS.append(("post", path, json))
        if path == "/memories":
            i = str(uuid.uuid4())
            md = dict(json.get("metadata") or {})
            if FAULT["add_mangle"]:
                md["subject"] = "被改掉了"
            DB[i] = {"id": i, "memory": json["messages"][0]["content"], "user_id": json["user_id"],
                     "agent_id": json.get("agent_id"), "metadata": md,
                     "created_at": NOW.isoformat(), "updated_at": NOW.isoformat()}
            return Resp({"results": [{"id": i, "memory": DB[i]["memory"], "event": "ADD"}]})
        f = dict(json["filters"])
        zone = f.pop("user_id")
        out = []
        for r in DB.values():
            if r["user_id"] != zone:
                continue
            if any((r["agent_id"] if k == "agent_id" else r["metadata"].get(k)) != v for k, v in f.items()):
                continue
            score = 0.8 if json["query"] in r["memory"] else 0.3
            out.append({**_out(r), "score": score})
        out.sort(key=lambda x: -x["score"])
        return Resp({"results": out[: json.get("top_k") or 20]})

    def put(self, path, json=None):
        r = DB[path[len("/memories/"):]]
        r["memory"], r["metadata"] = json["text"], dict(json["metadata"])
        return Resp({})

    def delete(self, path):
        CALLS.append(("delete", path, None))
        if not FAULT["delete_noop"]:
            DB.pop(path[len("/memories/"):], None)
        return Resp({"message": "ok"})


sys.path.insert(0, NEW_DIR)
spec = importlib.util.spec_from_file_location("srv_new", os.path.join(NEW_DIR, "server.py"))
S = importlib.util.module_from_spec(spec)
spec.loader.exec_module(S)
S.STORE.http = lambda: Client()
S.current_agent.set("claude-laptop")
fails = []


def check(name, ok):
    print(("通過 " if ok else "失敗 ") + name)
    if not ok:
        fails.append(name)


# 1. memory_delete：讀回核對只讀新的那一筆，不整桶撈回收桶
note = put(uid(1), "[筆記] 要刪的筆記", type="note", project="mem0")
for i in range(30):
    put(uid(100 + i), "{}", user_id="roundtable-archive", type="memory_revision", at=ago(1))
CALLS.clear()
res = S.memory_delete(uid(1), reason="測試", base_version=S._version(note["memory"]))
check("刪除成功並回 trash_id", bool(res.get("trash_id")) and uid(1) not in DB)
check("刪除時沒有整桶列回收桶", not any(c[0] == "get" and c[1] == "/memories" and c[2] == "roundtable-archive" for c in CALLS))
check("改用編號讀回那一筆", ("get", f"/memories/{res['trash_id']}", None) in CALLS)
check("回收桶真的有那筆刪除紀錄", DB[res["trash_id"]]["metadata"].get("type") == "memory_trash")

# 2. 讀回失敗（假後端讀不到）時退回整桶比對，仍然成功
note2 = put(uid(2), "[筆記] 第二筆", type="note", project="mem0")
orig_get = Client.get


def get_no_single(self, path, params=None):
    if path.startswith("/memories/"):
        CALLS.append(("get", path, None))
        return Resp(None)
    return orig_get(self, path, params)


Client.get = get_no_single
CALLS.clear()
try:
    res2 = S._archive(DB[uid(2)], "memory_trash", "測試", "claude-laptop")
    ok2 = bool(res2)
except Exception as e:
    ok2 = False
Client.get = orig_get
check("讀不到那一筆時退回整桶比對", ok2 and any(c[1] == "/memories" and c[2] == "roundtable-archive" for c in CALLS))

# 3. 保存期限清理
DB.clear()
rows = {
    "rev_old": ("memory_revision", 200), "rev_new": ("memory_revision", 100),
    "trash_old": ("memory_trash", 400), "trash_new": ("memory_trash", 300),
    "other_old": ("something_else", 999),
}
for n, (t, d) in enumerate(rows.values()):
    put(uid(500 + n), "{}", user_id="roundtable-archive", type=t, at=ago(d))
put(uid(600), "{}", user_id="roundtable-archive", type="memory_revision", at="看不懂的時間")
put(uid(601), "[筆記] 活的", type="note", at=ago(999))  # 別區的不能動
r = S._archive_purge()
left = {DB[k]["metadata"]["type"] + ":" + str(k) for k in DB}
check("過期的改版舊稿被清掉", uid(500) not in DB)
check("沒過期的改版舊稿留著", uid(501) in DB)
check("過期的刪除紀錄被清掉", uid(502) not in DB)
check("沒過期的刪除紀錄留著", uid(503) in DB)
check("其他類型不動", uid(504) in DB)
check("時間讀不懂的不動", uid(600) in DB)
check("回收桶以外的區不動", uid(601) in DB)
check("回報清了 2 筆", r.get("purged") == 2 and not r.get("error"))

# 4. 設 0＝永久保留
put(uid(700), "{}", user_id="roundtable-archive", type="memory_revision", at=ago(5000))
S.ARCHIVE_KEEP_DAYS["memory_revision"] = 0
S._archive_purge()
check("天數設 0 就不清", uid(700) in DB)
S.ARCHIVE_KEEP_DAYS["memory_revision"] = 180
DB.pop(uid(700))

# 5. 一次上限
for i in range(7):
    put(uid(800 + i), "{}", user_id="roundtable-archive", type="memory_revision", at=ago(300 + i))
r = S._archive_purge(limit=3)
check("最舊的三筆先清", all(uid(800 + i) not in DB for i in (4, 5, 6)))
check("一次最多清 limit 筆、舊的先清", r.get("purged") == 3 and sum(1 for i in range(7) if uid(800 + i) in DB) == 4)

# 6. 單筆讀回內容被改掉：要報錯，原記憶不動
note3 = put(uid(900), "[筆記] 第三筆", type="note", project="mem0")
orig_post = Client.post


def post_mangle(self, path, json=None):
    r = orig_post(self, path, json)
    if path == "/memories" and json.get("user_id") == "roundtable-archive":
        DB[r.d["results"][0]["id"]]["memory"] += "（被改掉了）"
    return r


Client.post = post_mangle
try:
    S.memory_delete(uid(900), reason="測試", base_version=S._version(note3["memory"]))
    ok6 = False
except Exception as e:
    ok6 = "讀不回一樣的內容" in str(e)
Client.post = orig_post
check("快照被改掉時報錯、原記憶還在", ok6 and uid(900) in DB)

# 7. memory_update 也走單筆讀回
note4 = put(uid(901), "[筆記] 2026-12-14 第四筆", type="note", project="mem0")
CALLS.clear()
r7 = S.memory_update(uid(901), "2026-12-14 第四筆改過", S._version(note4["memory"]), reason="測試")
check("memory_update 成功且沒整桶列回收桶", r7.get("changed") and r7.get("archive_id") in DB
      and not any(c[0] == "get" and c[1] == "/memories" and c[2] == "roundtable-archive" for c in CALLS))

# 8. 後端說刪了卻沒刪：清理要停下，不空轉
for i in range(3):
    put(uid(950 + i), "{}", user_id="roundtable-archive", type="memory_trash", at=ago(400))
FAULT["delete_noop"] = True
r8 = S._archive_purge()
FAULT["delete_noop"] = False
check("刪不掉時停下並回報錯誤（不空轉到上限）", bool(r8.get("error")) and r8.get("purged") < S.ARCHIVE_PURGE_MAX)

print(f"\n{'全部通過' if not fails else f'{len(fails)} 項失敗：' + '、'.join(fails)}")
sys.exit(1 if fails else 0)
