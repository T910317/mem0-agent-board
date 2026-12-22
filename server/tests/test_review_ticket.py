"""離線測試：審查單（review_open／review_verdict／review_fixed／review_withdraw／review_list）與白板「審查」欄。
用假的 Mem0（記憶體裡的清單＋歷史），不連任何真實服務。
用法：uv run --no-project --with starlette --with httpx python test_review_ticket.py <server.py 目錄>"""
import copy
import importlib.util
import os
import sys
import types
import uuid

SRC = sys.argv[1]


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


for n in ["mcp", "mcp.server", "mcp.server.transport_security"]:
    _stubmod(n)
_stubmod("mcp.server.mcpserver", MCPServer=FastMCP, Image=_Any)
_stubmod("mcp.server.mcpserver.exceptions", ToolError=type("ToolError", (Exception,), {}))
_stubmod("mcp.shared.exceptions", MCPError=type("MCPError", (Exception,), {}))
_stubmod("experience_store", register=lambda *a, **k: None)
for k in [k for k in os.environ if k.startswith("MCP_TOKEN_")]:
    del os.environ[k]
os.environ.update({"RT_STORE": "mem0", "MEM0_API_KEY": "fake", "MEM0_URL": "http://fake", "MCP_ALIASES": "claude,claude-laptop", "PERSONA_OWNERS": "hermes-gamma:gamma;claude:alpha", "PERSONA_NAMES": "alpha,beta,gamma", "MCP_TOKEN_CLAUDE_LAPTOP": "t1", "MCP_TOKEN_CODEX_LAPTOP": "t2", "MCP_TOKEN_HERMES_GAMMA": "t5", "MCP_TOKEN_HERMES_BETA": "t6",
                   "BOARD_USER": "u", "BOARD_PASSWORD": "p" * 16, "MSG_ARCHIVE": "0"})

DB, HIST, TICK = [], {}, [0]
FAIL = {"put_ignored": False}


def _ts():
    TICK[0] += 1
    return f"2026-10-19T02:{TICK[0] // 60:02d}:{TICK[0] % 60:02d}+00:00"


class R:
    def __init__(self, d=None): self.d = d if d is not None else {}
    def raise_for_status(self): pass
    def json(self): return self.d


class FakeClient:
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def get(self, path, params=None, **k):
        if path.endswith("/history"):
            return R(HIST.get(path.split("/")[2], []))
        return R({"results": [copy.deepcopy(m) for m in DB if m["user_id"] == (params or {}).get("user_id")]})
    def post(self, path, json=None, **k):
        mid, t = str(uuid.uuid4()), _ts()
        DB.append({"id": mid, "memory": json["messages"][0]["content"], "metadata": copy.deepcopy(json.get("metadata") or {}),
                   "agent_id": json.get("agent_id"), "user_id": json["user_id"], "created_at": t, "updated_at": t})
        HIST[mid] = [{"event": "ADD"}]
        return R({"results": [{"id": mid, "event": "ADD"}]})
    def put(self, path, json=None, **k):
        mid = path.rsplit("/", 1)[1]
        if FAIL["put_ignored"]:
            return R()
        for m in DB:
            if m["id"] == mid:
                HIST.setdefault(mid, []).append({"event": "UPDATE", "old_memory": m["memory"], "new_memory": json["text"]})
                m["memory"], m["metadata"], m["updated_at"] = json["text"], copy.deepcopy(json["metadata"]), _ts()
        return R()
    def delete(self, path, **k):
        DB[:] = [m for m in DB if m["id"] != path.rsplit("/", 1)[1]]
        return R()


spec = importlib.util.spec_from_file_location("srv", os.path.join(SRC, "server.py"))
S = importlib.util.module_from_spec(spec)
sys.path.insert(0, SRC)
spec.loader.exec_module(S)
S.STORE.http = lambda: FakeClient()
S._cookie_ok = lambda request: True
S.BOARD_REV_CHECK = False
from starlette.testclient import TestClient  # noqa: E402

web = TestClient(S.board_app)
results = []


def check(name, ok):
    results.append((name, bool(ok)))


def raises(exc, fn, *a):
    try:
        fn(*a)
        return False
    except exc:
        return True



def who(n):
    S.current_agent.set(n)


def msgs_ref(tid):
    return [m for m in DB if (m["metadata"] or {}).get("type") == "message" and m["metadata"].get("ref") == f"ticket:{tid}"]


def card(p):
    return next(s for s in S._whiteboard(S._list_all())[0] if s["project"] == p)


who("claude-laptop")
S.project_set_status("mem0", "名稱：Mem0\n現在：做審查單", "implementing")

# 送審
check("金魚盲審（預設）沒附 packet 擋下", raises(ValueError, S.review_open, "codex-laptop", "x", "", "mem0", "", "b-ticket"))
check("mode 亂寫擋下", raises(ValueError, S.review_open, "codex-laptop", "x", "", "mem0", "", "", "blind", "p"))
t = S.review_open("codex-laptop", "審 relay 看門狗", target="PR #9", project="mem0", body="看一下逾時", session="b-ticket",
                  packet="看門狗設計：佇列有信超過 15 分鐘沒人領就寄警報。問題：會不會重複寄？")
tid = t["id"]
check("預設是金魚盲審", t["mode"] == "goldfish" and t["mode_label"] == "金魚盲審")
check("送審後狀態是待審、第 1 輪", t["state"] == "open" and t["round"] == 1 and t["state_label"] == "待審")
check("送審者記串名", t["author"] == "claude-laptop:b-ticket")
m1 = msgs_ref(tid)
check("送審會寄一封要動手的信給審查者，ref 指向單號", len(m1) == 1 and m1[0]["metadata"]["to"] == "codex-laptop"
      and m1[0]["metadata"]["needs_action"] == "yes")
check("送審信寫明金魚規則", "全新的上下文" in m1[0]["metadata"]["body"])
check("單張查詢帶 packet", "重複寄" in S.review_list(ticket_id=tid)[0]["packet"])
check("列表不帶 packet（只在單張查詢給）", "packet" not in S.review_list(project="mem0")[0])
check("不能自己審自己", raises(ValueError, S.review_open, "claude-laptop", "x", "", "mem0", "", "", "context"))
check("title 太長擋下", raises(ValueError, S.review_open, "codex-laptop", "長" * 61, "", "mem0", "", "", "context"))
check("白板專案卡顯示 1 張待審", (card("mem0")["reviews"] or {}).get("open") == 1)
check("記憶頁不列審查單", "[審查單]" not in str(S._memory_html(data_only=True)))

# 權限與判定規則
check("不是審查者不能判", raises(ValueError, S.review_verdict, tid, "pass", "ok", "", "", ""))
who("codex-laptop")
check("判定沒寫理由擋下", raises(ValueError, S.review_verdict, tid, "pass", " ", "", "", ""))
check("verdict 亂寫擋下", raises(ValueError, S.review_verdict, tid, "maybe", "x", "", "", ""))
check("退回沒列待改清單擋下", raises(ValueError, S.review_verdict, tid, "changes", "不行", "", "", ""))
check("金魚單沒帶 blind=true 擋下", raises(ValueError, S.review_verdict, tid, "changes", "x", "加逾時", "", ""))
t = S.review_verdict(tid, "changes", "逾時沒處理", "1. 加逾時\n- 補測試", "", "", True)
check("退回後狀態是退回，清單兩項都沒勾", t["state"] == "changes" and t["open_items"] == 2 and t["waiting_on"] == ["claude-laptop:b-ticket"])
check("送審信已結案、判定信寄回送審者那一串", S._closed(S._find_message(m1[0]["id"])) is not None
      and msgs_ref(tid)[-1]["metadata"]["to"] == "claude-laptop:b-ticket")
check("退回時不能再判", raises(ValueError, S.review_verdict, tid, "pass", "x", "", "", ""))
check("審查者不能標改好了", raises(ValueError, S.review_fixed, tid, "", ""))

# 改好了 → 自動請原審查者複驗
who("claude-laptop")
check("金魚單複驗沒附新 packet 擋下", raises(ValueError, S.review_fixed, tid, "兩項都改了", "b-ticket"))
t = S.review_fixed(tid, "兩項都改了", "b-ticket", "看門狗第二版：加了 6 小時冷卻。")
pk = S.review_list(ticket_id=tid)[0]["packet"]
check("複驗 packet 換成新版並自動附上沒勾的待改項", "第二版" in pk and "看門狗設計" not in pk and "1. 加逾時" in pk and "2. 補測試" in pk)
check("複驗信提醒這輪也要重開", "不沿用上一輪" in msgs_ref(tid)[-1]["metadata"]["body"])
check("改好了後進入待複驗、第 2 輪", t["state"] == "recheck" and t["round"] == 2)
check("複驗信自動寄給原審查者", msgs_ref(tid)[-1]["metadata"]["to"] == "codex-laptop" and "複驗" in msgs_ref(tid)[-1]["metadata"]["subject"])
who("codex-laptop")
check("清單沒勾完不能判通過", raises(ValueError, S.review_verdict, tid, "pass", "ok", "", "1", ""))
check("勾不存在的項次擋下", raises(ValueError, S.review_verdict, tid, "pass", "ok", "", "1,9", ""))
check("通過時不能再加待改項", raises(ValueError, S.review_verdict, tid, "pass", "ok", "再加一項", "1,2", ""))
t = S.review_verdict(tid, "pass", "都修好了", "", "1,2", "", True)
check("全勾後通過", t["state"] == "pass" and t["open_items"] == 0)
check("通過的單不在白板審查欄", card("mem0")["reviews"] is None)
check("通過後不能撤銷", raises(ValueError, S.review_withdraw, tid, "x", ""))

# 多位審查者：有人有條件，全判完才算；有條件可再送複驗
who("claude-laptop")
t2 = S.review_open("codex-laptop,hermes-gamma", "審 UI", "", "mem0", "", "", "context")["id"]
who("codex-laptop")
t = S.review_verdict(t2, "pass", "ok", "", "", "")
check("帶脈絡審不用 blind；一位判完另一位還沒：仍待審、等另一位", t["state"] == "open" and t["waiting_on"] == ["hermes-gamma"])
who("hermes-gamma")
t = S.review_verdict(t2, "conditional", "顏色要改", "按鈕顏色", "", "")
check("全判完有人有條件＝有條件通過", t["state"] == "conditional" and t["open_items"] == 1)
check("白板記有條件 1 張", (card("mem0")["reviews"] or {}).get("conditional") == 1)
who("claude-laptop")
t = S.review_fixed(t2, "改了顏色", "")
check("有條件通過也能送複驗，判定清空", t["state"] == "recheck" and t["verdicts"] == {})

# 撤銷、列表
t = S.review_withdraw(t2, "不審了", "")
check("送審者可撤銷", t["state"] == "withdrawn")
check("review_list active 不列已結束的", S.review_list(state="active") == [])
check("review_list 依專案列出兩張", len(S.review_list(project="mem0")) == 2)
who("hermes-beta")
check("mine 只列跟我有關的", S.review_list(mine=True) == [])
check("用 ticket:單號 也找得到", S.review_list(ticket_id="ticket:" + tid)[0]["id"] == tid)
check("單號格式不對擋下", raises(ValueError, S.review_list, "", "", False, "abc"))

# Codex 審查指出的四個洞
who("claude-laptop")
check("群組當審查者擋下", raises(ValueError, S.review_open, "codex", "x", "", "mem0", "", "", "context"))
check("all 當審查者擋下", raises(ValueError, S.review_open, "all", "x", "", "mem0", "", "", "context"))
check("user 當審查者擋下", raises(ValueError, S.review_open, "user", "x", "", "mem0", "", "", "context"))
t3 = S.review_open("codex-laptop:a,codex-laptop:b", "兩串審", "", "mem0", "", "", "context")["id"]
who("codex-laptop")
S.review_verdict(t3, "pass", "a 看過", "", "", "a")
check("同一串同一輪不能再判", raises(ValueError, S.review_verdict, t3, "pass", "再判", "", "", "a"))
t = S.review_verdict(t3, "pass", "b 看過", "", "", "b")
check("同身分兩串各判一格，全判完才通過", t["state"] == "pass" and set(t["verdicts"]) == {"codex-laptop:a", "codex-laptop:b"})
who("claude-laptop")
t4 = S.review_open("codex-laptop,hermes-gamma", "長判定", "", "mem0", "", "", "context")["id"]
who("codex-laptop")
S.review_verdict(t4, "conditional", "先有條件", "條件一", "", "")
check("同一位多人單裡不能改判（防止自己勾掉自己的條件）", raises(ValueError, S.review_verdict, t4, "pass", "改判", "", "1", ""))
who("hermes-gamma")
long_items = "\n".join("項目" + str(i) + "：" + "很長的說明" * 35 for i in range(6))
t = S.review_verdict(t4, "changes", "理" * 999, long_items, "", "")
last = msgs_ref(t4)[-1]["metadata"]
check("很長的判定也寄得出去（本文截短、指回審查單）", t["state"] == "changes" and len(last["body"]) <= 1000 and "review_list" in last["body"])
check("完整理由留在審查單上", len(S.review_list(ticket_id=t4)[0]["last_reason"]) == 999)

fail = [n for n, ok in results if not ok]
for n, ok in results:
    print(("通過 " if ok else "失敗 ") + n)
print(f"共 {len(results)} 項，失敗 {len(fail)} 項")
sys.exit(1 if fail else 0)
