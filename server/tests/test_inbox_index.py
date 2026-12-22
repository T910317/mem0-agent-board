"""離線測試（12/21 圓桌卡頓）：收件匣改成「只讀不複製＋每封只看自己的回覆」後，結果要跟改前一模一樣。
做法：隨機產生幾千則留言（多串、徵求意見、有期限、追問、結案、撤回、查收），同一份資料分別給改前的 server.py
（git 813292b）和這一版算收件匣，每個身分×串名×含已讀 都要相同；順便印兩邊花的時間。
另外測白板進度卡歷史：每次最多當場查 RT_STATUS_HIST_SYNC 張，其餘背景補。
用法：python test_inbox_index.py <server.py 所在目錄>"""
import datetime as dt
import importlib.util
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import types

NEW_DIR = os.path.abspath(sys.argv[1])
BASE = "813292b"  # 改前的 main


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
_stubmod("mcp.server.fastmcp", FastMCP=FastMCP, Image=_Any)  # 舊版 server.py（對照用）
_stubmod("mcp.server.mcpserver", MCPServer=FastMCP, Image=_Any)
_stubmod("mcp.server.mcpserver.exceptions", ToolError=type("ToolError", (Exception,), {}))
_stubmod("mcp.shared.exceptions", MCPError=type("MCPError", (Exception,), {}))
_stubmod("experience_store", register=lambda *a, **k: None)
for k in [k for k in os.environ if k.startswith("MCP_TOKEN_")]:
    del os.environ[k]
AGENTS = ["claude-995xd", "codex-995xd", "atri", "hermes-kei", "codex-mini", "gemini"]
os.environ.update({"RT_STORE": "mem0", "MEM0_API_KEY": "fake", "MEM0_URL": "http://fake",
                   "RT_DEFAULT_DUE_HOURS": "0", "RT_STATUS_HIST_GAP_S": "0"})
for i, a in enumerate(AGENTS):
    os.environ["MCP_TOKEN_" + a.upper().replace("-", "_")] = "t%d" % i

FAILS = []


def check(name, ok):
    print(("通過 " if ok else "失敗 ") + name)
    if not ok:
        FAILS.append(name)


def load(d, name):
    sys.path.insert(0, d)
    spec = importlib.util.spec_from_file_location(name, os.path.join(d, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.path.pop(0)
    return mod


# ---- 隨機資料 ----
rnd = random.Random(20261221)
NOW = dt.datetime.now(dt.timezone.utc)
ROWS = {"roundtable": [], "roundtable-ops": []}
SESS = ["", "s1", "s2", "wake"]
n_id = [0]


def nid():
    n_id[0] += 1
    return "%08x-0000-4000-8000-%012x" % (n_id[0], n_id[0])


def ts(days):
    return (NOW - dt.timedelta(days=days)).isoformat()


for i in range(800):  # 筆記：讓「誰活躍」有東西算
    ROWS["roundtable"].append({"id": nid(), "memory": "note %d" % i, "agent_id": rnd.choice(AGENTS),
                               "metadata": {"type": "note", "project": "p%d" % rnd.randint(0, 9)},
                               "created_at": ts(rnd.choice([rnd.uniform(0, 6.9), rnd.uniform(7.1, 30)])), "updated_at": ts(0)})
msgs = []
for i in range(3000):
    frm = rnd.choice(AGENTS)
    others = [a for a in AGENTS if a != frm]
    r = rnd.random()
    if r < 0.15:
        to = "all"
    elif r < 0.3:
        to = ",".join(rnd.sample(others, 2))
    else:
        t = rnd.choice(others)
        s = rnd.choice(SESS)
        to = t + (":" + s if s else "")
    md = {"type": "message", "from": frm, "to": to, "subject": "主旨 %d" % i, "body": "內文 %d" % i,
          "project": rnd.choice(["general", "p1", "p2", "relay"]), "from_session": rnd.choice(SESS)}
    if msgs and rnd.random() < 0.45:
        parent = rnd.choice(msgs[-300:])
        md["reply_to"] = parent["id"]
        if rnd.random() < 0.3:  # 原寄件人追問
            pm = parent["metadata"]
            md["from"], md["from_session"] = pm["from"], pm.get("from_session", "")
    if rnd.random() < 0.08:
        md["ask_opinion"] = "yes"
        md["needs_action"] = "yes"
    if rnd.random() < 0.12:
        md["needs_action"] = "yes"
        md["due_at"] = (NOW - dt.timedelta(hours=rnd.choice([rnd.uniform(-10, -0.5), rnd.uniform(0.5, 60)]))).isoformat(timespec="seconds")  # 避開「剛好到期」的邊界
        if rnd.random() < 0.3:
            md["receipt"] = "yes"
    if rnd.random() < 0.5:
        md["read_by"] = ",".join(rnd.sample(AGENTS + ["claude-995xd:s1", "codex-995xd:wake"], rnd.randint(1, 3)))
    if rnd.random() < 0.1:
        md.update(closed_by=frm, closed_at=ts(0), closed_reason="done")
    if rnd.random() < 0.05:
        md["escalation_of"] = rnd.choice(msgs)["id"] if msgs else ""
    m = {"id": nid(), "memory": "留言 %d" % i, "agent_id": frm, "metadata": md,
         "created_at": ts(rnd.choice([rnd.uniform(0, 6.9), rnd.uniform(7.1, 13)])), "updated_at": ts(0)}
    msgs.append(m)
ROWS["roundtable-ops"].extend(msgs)
for a in AGENTS:  # 每個身分最近都寫過東西（活躍）
    ROWS["roundtable"].append({"id": nid(), "memory": "hi", "agent_id": a, "metadata": {"type": "note", "project": "p"},
                               "created_at": ts(0.1), "updated_at": ts(0.1)})


def fake_list(uid):
    return [json.loads(json.dumps(m)) for m in ROWS.get(uid, [])]


def prep(mod):
    mod.STORE.list = fake_list
    mod._proj = lambda p: p.strip().lower()
    mod._archived_copy = lambda oid: None
    return mod


def run(mod, who, session, inc):
    mod.current_agent.set(who)
    return mod.inbox(include_read=inc, session=session)


new = prep(load(NEW_DIR, "srv_new"))
old = None
repo = os.path.dirname(NEW_DIR)
p = subprocess.run(["git", "-C", repo, "show", BASE + ":server/server.py"], capture_output=True, text=True,
                   encoding="utf-8", errors="replace")
if p.returncode == 0:
    d = tempfile.mkdtemp(prefix="inbox-old-")
    for f in os.listdir(NEW_DIR):  # 其他模組沿用這一版（只換 server.py）
        if f.endswith(".py") and f != "server.py":
            shutil.copy(os.path.join(NEW_DIR, f), d)
    with open(os.path.join(d, "server.py"), "w", encoding="utf-8") as fh:
        fh.write(p.stdout)
    old = prep(load(d, "srv_old"))
else:
    print("注意：git 裡拿不到 %s 的 server.py，略過新舊對照" % BASE)

def norm(rows):
    """逾期幾小時（late_hours）是呼叫當下算的、四捨五入到 0.1：新舊兩次呼叫隔幾秒可能剛好跨過，比對時拿掉。"""
    out = json.loads(json.dumps(rows, default=str))
    for r in out:
        if isinstance(r.get("overdue"), dict):
            r["overdue"].pop("late_hours", None)
    return json.dumps(out, sort_keys=True)


if old is not None:
    same, total, t_old, t_new = 0, 0, 0.0, 0.0
    sizes = []
    for who in AGENTS:
        for session in SESS:
            for inc in (False, True):
                t0 = time.perf_counter()
                a = run(old, who, session, inc)
                t1 = time.perf_counter()
                b = run(new, who, session, inc)
                t2 = time.perf_counter()
                t_old += t1 - t0
                t_new += t2 - t1
                total += 1
                sizes.append(len(b))
                if norm(a) == norm(b):
                    same += 1
                elif total - same <= 3:
                    print("  不同：", who, session or "(無串名)", "含已讀" if inc else "未讀", len(a), len(b))
    check("改前改後收件匣完全一樣（%d/%d 組）" % (same, total), same == total)
    print("注意：收件匣 %d 次（每次平均 %d 封），改前 %.2f 秒、改後 %.2f 秒" % (total, sum(sizes) // max(1, len(sizes)), t_old, t_new))
    check("對照的收件匣有內容（不是空對空）", min(sizes) > 0)

# 只讀：收件匣不能改到快取裡的列
before = json.dumps(new._list_all(), sort_keys=True)
for who in AGENTS:
    run(new, who, "s1", True)
check("收件匣沒有改到快取的列", json.dumps(new._list_all(), sort_keys=True) == before)

# 寫入後索引會換新：新的一封要馬上看得到
mid = nid()
ROWS["roundtable-ops"].append({"id": mid, "memory": "新信", "agent_id": "atri",
                               "metadata": {"type": "message", "from": "atri", "to": "codex-mini", "subject": "新", "project": "general"},
                               "created_at": ts(0), "updated_at": ts(0)})
new._list_invalidate()
check("快取作廢後新信馬上出現", any(x["id"] == mid for x in run(new, "codex-mini", "", False)))

# ---- 白板進度卡歷史：每次最多當場查 3 張，其餘背景補 ----
calls = []
new.STORE.history = lambda mid: (calls.append(mid), [{"event": "ADD"}, {"event": "UPDATE"}, {"event": "UPDATE"}])[1]
cards = [{"id": nid(), "memory": "名稱：卡 %d" % i, "agent_id": "atri",
          "metadata": {"type": "status", "project": "c%d" % i, "stage": "implementing"},
          "created_at": ts(1), "updated_at": ts(0.5)} for i in range(40)]
st, _ = new._whiteboard(cards)
check("第一次畫白板只當場查 3 張", sum(1 for s in st if s["updates"] is not None) == 3)
deadline = time.time() + 10
while time.time() < deadline and len(new._status_hist) < 40:
    time.sleep(0.05)
st, _ = new._whiteboard(cards)
check("背景補完後每張都有次數", all(s["updates"] == 2 for s in st))
check("每張只查一次歷史", len(calls) == 40 and len(set(calls)) == 40)

print("全部通過" if not FAILS else "有 %d 項失敗" % len(FAILS))
sys.exit(1 if FAILS else 0)
