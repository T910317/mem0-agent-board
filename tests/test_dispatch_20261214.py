"""離線測試（2026-12-14）：轉送站「球掉了」通知、叫醒員（dispatch.py）。
不連真的圓桌、不起真的 AI：引擎換成小腳本，轉送站換成本機假伺服器。
跑法：python -X utf8 tests/test_dispatch_20261214.py（也能用 pytest 跑）"""
import json
import os
import stat
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "relay"))
import relay as R  # noqa: E402
import dispatch as D  # noqa: E402

results = []


def check(name, ok):
    results.append((name, bool(ok)))


tmp = Path(tempfile.mkdtemp(prefix="dispatch-test-"))
routes = tmp / "routes.json"
routes.write_text(json.dumps({"a": {"label": "board-ui", "projects": ["mcp"]}}), encoding="utf-8")
R.log = lambda m: None
D.log = lambda m: None


# ---------- 1. 轉送站：球掉了通知 ----------
sent = []
fail_to = set()


rpc_calls = []


def fake_rpc(url, tok, name, args, timeout=20.0):
    rpc_calls.append(args.get("to"))
    if args.get("to") in fail_to:
        raise RuntimeError("寄不出去")
    sent.append((name, dict(args)))
    return [{"ok": True}]


R.rpc = fake_rpc


def relay_for(name, **over):
    env = {"RT_URL": "http://fake/mcp", "RT_TOKEN": "tok-claude", "RELAY_TOKEN": "x", "ROUTES_FILE": str(routes),
           "RELAY_DATA": str(tmp / name), "GRACE_SECONDS": "0", **over}
    return R.Relay(R.Config(env))


def drop(rp, key, frm="claude-laptop", sess="roundtable", subject="第 1 封", notified=False):
    rp.stalled[key] = {"label": "board-ui", "id": key.split(":")[1], "subject": subject, "from": "x", "pings": 3,
                       "stalled_at": 100.0, "from_raw": frm, "from_session": sess, "notified": notified}


rp = relay_for("d1")
drop(rp, "board-ui:aaaaaaaa-1")
drop(rp, "board-ui:bbbbbbbb-2", subject="第 2 封")
drop(rp, "board-ui:cccccccc-3", frm="user", sess="")
drop(rp, "board-ui:dddddddd-4", notified=None)  # 模擬升級前就留著的舊紀錄：沒 notified 欄位
del rp.stalled["board-ui:dddddddd-4"]["notified"]
n = rp.dropped_check(now=200.0)
tos = sorted(a["to"] for _, a in sent)
check("同一個寄件人併成一封、使用者寄的寄給 WATCHDOG_TO", n == 2 and tos == ["claude-laptop:roundtable", "user"])
body = [a for _, a in sent if a["to"] == "claude-laptop:roundtable"][0]
check("通知列出每封信的主旨與編號、主旨講結論", "第 1 封" in body["body"] and "第 2 封" in body["body"]
      and "aaaaaaaa" in body["body"] and body["subject"].startswith("球掉了：2 封"))
check("不用 reply_to 原信（避免被當成已回覆）", all("reply_to" not in a for _, a in sent))
check("寄過的記 notified，舊紀錄（沒這欄）不補寄", rp.stalled["board-ui:aaaaaaaa-1"]["notified"] == 200.0
      and "notified" not in rp.stalled["board-ui:dddddddd-4"])
sent.clear()
check("第二輪不重寄", rp.dropped_check(now=300.0) == 0 and sent == [])
check("存檔後讀回還記得寄過", json.loads((tmp / "d1" / "stalled.json").read_text(encoding="utf-8"))["board-ui:aaaaaaaa-1"]["notified"] == 200.0)

rp = relay_for("d2")
drop(rp, "board-ui:eeeeeeee-5", frm="codex-laptop", sess="")
fail_to.add("codex-laptop")
n = rp.dropped_check(now=200.0)
check("寄件人寄不到：改寄 WATCHDOG_TO", n == 1 and sent[-1][1]["to"] == "user" and rp.stalled["board-ui:eeeeeeee-5"]["notified"] == 200.0)
fail_to.add("user")
drop(rp, "board-ui:ffffffff-6", frm="codex-laptop", sess="")
sent.clear()
check("兩邊都寄不到：留著下一輪再試", rp.dropped_check(now=250.0) == 0 and rp.stalled["board-ui:ffffffff-6"]["notified"] is False)
fail_to.clear()
check("恢復後（過了 5 分鐘退避）補寄", rp.dropped_check(now=260.0) == 0 and rp.dropped_check(now=560.0) == 1)

rp = relay_for("d3", DROPPED_NOTIFY="0")
drop(rp, "board-ui:99999999-7")
sent.clear()
check("DROPPED_NOTIFY=0 不寄", rp.dropped_check(now=200.0) == 0 and sent == [])

# 從 _absorb 歸到 stalled 的新紀錄會帶 notified=False、原寄件人
rp = relay_for("d4", MAX_PINGS="1", REPING_SECONDS="60")
R.call_inbox = lambda url, tok, session, projects: [
    {"id": "12345678-0000", "from": "codex-pc", "from_session": "", "subject": "請動手", "text": "x", "needs_action": True,
     "project": "mcp"}]
rp.poll_once(now=1000.0)
taken = rp.take(now=1000.0)
rp.ack([t["key"] for t in taken], now=1000.0)
rp.poll_once(now=1100.0)
st = rp.stalled.get("board-ui:12345678-0000") or {}
check("叫滿歸到暫時還沒解決時記下原寄件人、還沒通知", st.get("from_raw") == "codex-pc" and st.get("notified") is False)
sent.clear()
check("然後寄給原寄件人", rp.dropped_check(now=1100.0) == 1 and sent[0][1]["to"] == "codex-pc")
check("叫醒員要的轉送站版本（1.3.0 起）", tuple(map(int, R.VERSION.split("."))) >= (1, 3, 0))

# 交滿 MAX_ATTEMPTS 那條路也記原寄件人（佇列項目本來就帶 from_raw）
rp = relay_for("d5", MAX_ATTEMPTS="1", LEASE_SECONDS="1")
R.call_inbox = lambda url, tok, session, projects: [
    {"id": "22222222-0000", "from": "codex-max", "from_session": "s1", "subject": "請動手", "text": "x", "needs_action": True,
     "project": "mcp"}]
rp.poll_once(now=1000.0)
rp.take(now=1000.0)
rp.take(now=1002.0)
st = rp.stalled.get("board-ui:22222222-0000") or {}
check("交太多次沒送達：也記原寄件人、寄回那一串", st.get("why") == "交太多次沒送達" and st.get("from_raw") == "codex-max"
      and rp.dropped_target(st) == "codex-max:s1")

# 很多封：內文不超過 1000 字、結尾寫另外幾封
rp = relay_for("d6")
for i in range(40):
    drop(rp, f"board-ui:{i:08d}-x", subject="很長的主旨" * 10)
sent.clear()
rp.dropped_check(now=200.0)
b = sent[0][1]["body"]
check("40 封併一封：不超過 1000 字、前面先講怎麼辦、最後寫另外幾封", len(b) <= 1000 and b.index("to=auto") < b.index("- 給")
      and "…另外" in b.splitlines()[-1])

# 都寄不到：5 分鐘內不重打
rp = relay_for("d7")
drop(rp, "board-ui:77777777-x", frm="codex-laptop", sess="")
fail_to.update({"codex-laptop", "user"})
rp.dropped_check(now=200.0)
n_calls = len(rpc_calls)
check("寄不到：5 分鐘內不重試（連打都不打）", rp.dropped_check(now=300.0) == 0 and rp.dropped_check(now=490.0) == 0
      and len(rpc_calls) == n_calls)
fail_to.clear()
check("5 分鐘後再試", rp.dropped_check(now=520.0) == 1)

# /wait limit、/extend
rp = relay_for("d8", MAX_PER_HOUR="20", LEASE_SECONDS="300", MAX_ATTEMPTS="2")
R.call_inbox = lambda url, tok, session, projects: [
    {"id": f"3333333{i}-0000", "from": "codex-pc", "subject": f"第 {i}", "text": "x", "needs_action": True, "project": "mcp"}
    for i in range(5)]
rp.poll_once(now=1000.0)
got = rp.take(now=1000.0, limit=2)
check("limit：只交 2 封，其他沒算交過", len(got) == 2 and sorted(it.get("attempts", 0) for it in rp.queue) == [0, 0, 0, 1, 1])
rp.take(now=2000.0, limit=2)
never = [it for it in rp.queue if not it.get("attempts")]
check("排在後面、沒被拿的信不會因為排隊被算成交過", len(never) == 3 and not rp.stalled)
rp2 = relay_for("d9", LEASE_SECONDS="300")
rp2.poll_once(now=1000.0)
k = rp2.take(now=1000.0, limit=1)[0]["key"]
check("extend：延長租約，租約內不再交", rp2.extend([k], 3600, now=1000.0) == 1 and all(it["key"] != k for it in rp2.take(now=2000.0)))
check("extend 上限 6 小時、沒租出去的不動", rp2.extend([k], 99999, now=1000.0) == 1
      and [it for it in rp2.queue if it["key"] == k][0]["lease_until"] == 1000.0 + 6 * 3600
      and rp2.extend(["nope"], 10, now=1000.0) == 0)


# ---------- 2. 叫醒員 ----------
def script(name, body):
    p = tmp / name
    p.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


seen_prompt = tmp / "prompts.txt"
ok_eng = script("ok.sh", f'cat >> "{seen_prompt}"; echo "---END---" >> "{seen_prompt}"; '
                         'test -z "$RELAY_TOKEN" || echo LEAK >> "' + str(seen_prompt) + '"; echo 做完了\n')
quota_eng = script("quota.sh", 'cat > /dev/null; echo "Working on step 2 of 5"; echo "Claude AI usage limit reached|1765000000" >&2; exit 1\n')
fail_eng = script("fail.sh", 'cat > /dev/null; echo "segfault"; exit 3\n')
quota_ok_text = script("okquota.sh", 'cat > /dev/null; echo "我修好了額度頁的 quota 顯示"; exit 0\n')


class FakeRelay(BaseHTTPRequestHandler):
    items: list = []
    acks: list = []
    extends: list = []
    waits = 0
    old = False

    def log_message(self, *a):
        pass

    def _send(self, obj):
        b = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        FakeRelay.waits += 1
        FakeRelay.last_path = self.path
        FakeRelay.auth = self.headers.get("Authorization")
        out, FakeRelay.items = FakeRelay.items, []
        self._send({"ok": True, "items": out})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n))
        if self.path.endswith("/extend"):
            FakeRelay.extends.append(body)
            return self._send({"ok": True, "extended": 0 if FakeRelay.old else len(body["keys"])})
        FakeRelay.acks.append(body)
        self._send({"ok": True})


srv = HTTPServer(("127.0.0.1", 0), FakeRelay)
threading.Thread(target=srv.serve_forever, daemon=True).start()
RURL = f"http://127.0.0.1:{srv.server_port}"


def item(i, **kw):
    return {"key": f"board-ui:id{i}", "label": "board-ui", "session": "board-ui", "id": f"id{i}-0000",
            "subject": f"第 {i} 件", "from": "codex-pc", "reason": "要動手", "project": "mcp", "needs_action": True,
            "text": f"請處理第 {i} 件，token=abcdef1234567890", **kw}


def disp(name, engines, **over):
    env = {"RELAY_URL": RURL, "RELAY_TOKEN": "relay-secret-123", "DISPATCH_ENGINES": ",".join(engines),
           "DISPATCH_STATE": str(tmp / name / "state.json"), "DISPATCH_WORKDIR": str(tmp / name / "work"), **over}
    for k, v in {"claude": ok_eng}.items():
        env.setdefault("ENGINE_" + k.upper(), v)
    return D.Dispatcher(D.Config(env))


os.environ["RELAY_TOKEN"] = "relay-secret-123"  # 確認不會傳給 AI

# 2a 沒信：不起任何 AI
d = disp("e0", ["claude"])
FakeRelay.items = []
check("沒信：什麼都不做、不花額度", d.once() == 0 and not seen_prompt.exists())
check("只看一眼不長輪詢、帶分流與權杖", "max_wait=0" in FakeRelay.last_path and "only=claude" in FakeRelay.last_path
      and FakeRelay.auth == "Bearer relay-secret-123")

# 2b 有信：第一家做完
FakeRelay.items, FakeRelay.acks = [item(1)], []
d = disp("e1", ["claude"])
check("有信：交給第一家、做完", d.once() == 1)
txt = seen_prompt.read_text(encoding="utf-8")
check("先延長租約（做的時候不交給別台），跑完才回報送達", FakeRelay.extends[0]["keys"] == ["board-ui:id1"]
      and FakeRelay.extends[0]["seconds"] >= 1800 and FakeRelay.acks == [{"keys": ["board-ui:id1"]}])
check("領信時只拿要做的幾封", "limit=3" in FakeRelay.last_path)
check("交辦單有信件編號、主旨、回覆方法（帶串名）、簽收、做到哪要寫進度卡、先看有沒有人回過", "id1-0000" in txt and "第 1 件" in txt
      and 'reply_to="id1-0000", session="board-ui"' in txt and 'message_ack(message_id="id1-0000", session="board-ui")' in txt
      and "project_set_status" in txt and 'project_status("mcp")' in txt and "已經有人回過" in txt)
check("無頭身分的交辦單不帶 session", 'session=' not in D.handoff(item(1, label="codex-pc", is_codex=True), []))
check("交辦單裡的祕密被遮掉", "abcdef1234567890" not in txt)
check("叫醒員的權杖沒交給 AI", "LEAK" not in txt)
st = D.load_state(tmp / "e1" / "state.json")
check("紀錄寫下誰跑完", st["history"][-1]["result"] == "claude 跑完")

# 2c 第一家額度用完：換下一家，附前一家做到哪，第一家進冷卻
seen_prompt.unlink()
FakeRelay.items = [item(2)]
d = disp("e2", ["claude", "codex"], ENGINE_CLAUDE=quota_eng, ENGINE_CODEX=ok_eng)
d.once()
txt = seen_prompt.read_text(encoding="utf-8")
st = D.load_state(tmp / "e2" / "state.json")
check("額度用完：同一封立刻換下一家跑完", st["history"][-1]["result"] == "codex 跑完"
      and [t["kind"] for t in st["history"][-1]["tries"]] == ["quota", "ok"])
check("下一家拿到前一家做到哪", "Working on step 2 of 5" in txt and "額度用完" in txt)
check("第一家冷卻到 CLI 給的重置時間（太早的不採用，改冷卻 60 分鐘）",
      float(st["cooldown"]["claude"]["until"]) > __import__("time").time() + 3000)
check("--status 看得到冷卻", "claude：冷卻到" in D.status(d.cfg) and "codex：可用" in D.status(d.cfg))

# 2d 冷卻中：直接跳過那家
seen_prompt.unlink()
FakeRelay.items = [item(3)]
d.once()
st = D.load_state(tmp / "e2" / "state.json")
check("冷卻中的那家直接跳過", [t["engine"] for t in st["history"][-1]["tries"]] == ["codex"])

# 2e 全部冷卻：不去領信
d = disp("e3", ["claude"], ENGINE_CLAUDE=quota_eng)
FakeRelay.items = [item(4)]
d.once()
FakeRelay.items = [item(5)]
w = FakeRelay.waits
check("全部冷卻：不去領信（信留在轉送站）", d.once() == 0 and FakeRelay.waits == w and FakeRelay.items)
FakeRelay.items = []

# 2f 其他失敗：換下一家但不冷卻；每一家都失敗：記「沒人接」、不回報送達、租約改短讓轉送站晚點再交
FakeRelay.items, FakeRelay.acks, FakeRelay.extends = [item(6)], [], []
d = disp("e4", ["claude", "codex"], ENGINE_CLAUDE=fail_eng, ENGINE_CODEX=fail_eng)
d.once()
st = D.load_state(tmp / "e4" / "state.json")
check("一般失敗不冷卻、兩家都失敗記沒人接", st["cooldown"] == {} and st["history"][-1]["result"] == "沒人接"
      and [t["kind"] for t in st["history"][-1]["tries"]] == ["fail", "fail"])
check("沒做完：不回報送達、租約改成 RETRY_SECONDS", FakeRelay.acks == [] and FakeRelay.extends[-1] == {"keys": ["board-ui:id6"], "seconds": 600.0})

# 2g 結束碼 0 就算做完，輸出提到 quota 也不誤判
FakeRelay.items = [item(7)]
d = disp("e5", ["claude"], ENGINE_CLAUDE=quota_ok_text)
d.once()
st = D.load_state(tmp / "e5" / "state.json")
check("做完的輸出剛好提到 quota：不誤判成額度用完", st["history"][-1]["result"] == "claude 跑完" and st["cooldown"] == {})

# 2h 一次最多做幾封
FakeRelay.items, FakeRelay.acks = [item(i) for i in range(10, 15)], []
d = disp("e6", ["claude"], DISPATCH_MAX_ITEMS="2")
check("一次最多做 DISPATCH_MAX_ITEMS 封、只回報做完的", d.once() == 2 and FakeRelay.acks[-2:] == [{"keys": ["board-ui:id10"]}, {"keys": ["board-ui:id11"]}]
      and "limit=2" in FakeRelay.last_path)

# 2h2 上一次還在跑：這次跳過
d = disp("e7", ["claude"])
held = D.acquire_lock(d.cfg.state.with_suffix(".lock"))
FakeRelay.items = [item(20)]
w = FakeRelay.waits
check("上一次還在跑：這次跳過、不領信", held and d.once() == 0 and FakeRelay.waits == w)
held.close()
check("上一次跑完：照常做", d.once() == 1)

# 2h3 同一封做了 DISPATCH_MAX_TRIES 輪都沒做完：不再起 AI，回報送達交給轉送站放棄
d = disp("e8", ["claude"], ENGINE_CLAUDE=fail_eng, DISPATCH_MAX_TRIES="2")
for _ in range(2):
    FakeRelay.items = [item(30)]
    d.once()
FakeRelay.items, FakeRelay.acks = [item(30)], []
d.once()
st = D.load_state(tmp / "e8" / "state.json")
check("做滿 2 輪沒做完：第 3 次不起 AI、回報送達", st["history"][-1]["tries"] == [] and "不再起 AI" in st["history"][-1]["result"]
      and FakeRelay.acks == [{"keys": ["board-ui:id30"]}])

# 2h4 轉送站太舊（延不了租約）：這批不做
FakeRelay.old = True
seen_prompt.unlink(missing_ok=True)
FakeRelay.items, FakeRelay.acks = [item(31)], []
check("延長租約失敗：不做、不回報", disp("e9", ["claude"]).once() == 0 and not seen_prompt.exists() and FakeRelay.acks == [])
FakeRelay.old = False
check("延不了也把租約改短（不卡在長租約）", FakeRelay.extends[-1]["seconds"] == 60)

# 處理到一半出錯：不崩潰、那封租約改短
d = disp("e10", ["claude"])
d.handle = lambda it, st, now: (_ for _ in ()).throw(ValueError("embedded null byte"))
FakeRelay.items, FakeRelay.acks = [item(34)], []
check("一封出錯：不崩潰、不回報、租約改短", d.once() == 1 and FakeRelay.acks == [] and FakeRelay.extends[-1] == {"keys": ["board-ui:id34"], "seconds": 600.0})

# 2h5 不用動手的信：交辦單叫它只簽收、不要回
t = D.handoff(item(32, needs_action=False, reason="使用者寄的"), [], "claude")
check("不用動手的信：只簽收、明講不要回收到", "不要回「收到」" in t and "reply_to=" not in t and "message_ack" in t)
t = D.handoff(item(33), [], "codex")
check("要動手的信：回信註明哪家代回、不要亂設 needs_action", "由叫醒員經 codex 代回" in t and "不要設 needs_action" in t)

# 2i 設定檢查
check("設定不完整會說", D.Config({}).problems() and any("RELAY_URL" in p for p in D.Config({}).problems()))
check("引擎沒指令會說", any("ENGINE_GEMINI" in p for p in D.Config({"RELAY_URL": "x", "RELAY_TOKEN": "y",
                                                               "DISPATCH_ENGINES": "claude,gemini"}).problems()))
check("撤回的信：交辦單叫它停手", "已撤回" in D.handoff(item(9, recall=True), []))
real_which = D.shutil.which
D.shutil.which = lambda x: "/usr/bin/" + x
base = {"RELAY_URL": "x", "RELAY_TOKEN": "y", "DISPATCH_ENGINES": "claude"}
check("claude -p 沒給工具權限：拒絕啟動", any("--allowedTools" in p for p in D.Config(base).problems()))
check("給了 --allowedTools mcp__… 就可以", not D.Config({**base, "ENGINE_CLAUDE": "claude -p --allowedTools mcp__rt"}).problems())
check("--disallowedTools mcp__x 不算給權限", any("--allowedTools" in p for p in D.Config({**base, "ENGINE_CLAUDE": "claude -p --disallowedTools mcp__x"}).problems()))
check("--allowedTools=mcp__rt__inbox 寫法也認", not D.Config({**base, "ENGINE_CLAUDE": "claude -p --allowedTools=mcp__rt__inbox"}).problems())
check("數字是 nan/inf：說出來、用預設", any("DISPATCH_MAX_TRIES" in p for p in D.Config({**base, "DISPATCH_MAX_TRIES": "inf", "DISPATCH_ALLOW_BARE_CLAUDE": "1"}).problems())
      and D.Config({"COOLDOWN_MINUTES": "nan"}).cooldown == 3600)
check("整批（封數×引擎×逾時）超過 6 小時：擋下", any("6 小時" in p for p in D.Config({**base, "DISPATCH_MAX_ITEMS": "13", "DISPATCH_ALLOW_BARE_CLAUDE": "1"}).problems()))
check("只給 --permission-mode default 不算", any("--allowedTools" in p for p in D.Config({**base, "ENGINE_CLAUDE": "claude -p --permission-mode default"}).problems()))
check("數字設錯：說出來、不崩潰", any("COOLDOWN_MINUTES" in p for p in D.Config({**base, "COOLDOWN_MINUTES": "1h", "DISPATCH_ALLOW_BARE_CLAUDE": "1"}).problems()))
check("ENGINE_TIMEOUT×引擎數超過 6 小時：擋下", any("6 小時" in p for p in D.Config({**base, "ENGINE_TIMEOUT": "30000", "DISPATCH_ALLOW_BARE_CLAUDE": "1"}).problems()))
check("明說不用：DISPATCH_ALLOW_BARE_CLAUDE=1", not D.Config({**base, "DISPATCH_ALLOW_BARE_CLAUDE": "1"}).problems())
D.shutil.which = lambda x: None
check("CLI 找不到：啟動前就說", any("找不到 claude" in p for p in D.Config({**base, "DISPATCH_ALLOW_BARE_CLAUDE": "1"}).problems()))
D.shutil.which = real_which
check("正規式寫錯：說出來", any("QUOTA_PATTERNS" in p for p in D.Config({"QUOTA_PATTERNS": "("}).problems()))

# 判斷額度用完／限流／一般失敗
cl = D.Dispatcher(D.Config({"RELAY_URL": "x", "RELAY_TOKEN": "y"}))
check("額度用完", cl.classify(1, "...\nClaude AI usage limit reached|1765000000") == "quota"
      and cl.classify(1, "You've hit your usage limit. Upgrade to Pro") == "quota")
check("暫時限流只算 rate", cl.classify(1, "API Error: 429 rate_limit_error") == "rate" and cl.classify(1, "Overloaded") == "rate")
check("輸出中間提到 quota、最後是別的錯：不算", cl.classify(1, "修 quota 頁" + "x" * 3000 + "\nTypeError: boom") == "fail")
check("逾時、起不來：不看字眼", cl.classify(124, "usage limit reached") == "fail" and cl.classify(127, "rate limit") == "fail")
check("單獨一個 429 數字不算", cl.classify(1, "error on line 429") == "fail")
check("「Rate limit reached」是限流不是額度", cl.classify(1, "Rate limit reached for gpt in organization") == "rate")
check("結束碼 0 但只印 CLI 固定格式的額度訊息：算額度用完", cl.classify(0, "Claude AI usage limit reached|1765000000") == "quota")
check("結束碼 0、短回覆剛好談到 usage limit / quota exceeded：還是跑完", cl.classify(0, "已回信：usage limit 頁的 quota exceeded 顯示修好了") == "ok")
import time as _t
nowt = _t.time()
check("Claude 給的重置時間合理就照它", cl.cool_until("quota", f"usage limit reached|{int(nowt + 7200)}", nowt) == int(nowt + 7200))
check("重置時間不合理（已過、太遠）就用預設", cl.cool_until("quota", "limit reached|1000000000", nowt) == nowt + 3600
      and cl.cool_until("rate", "", nowt) == nowt + 300)

# 狀態檔壞掉不會停擺
bad = tmp / "bad.json"
bad.write_text('{"cooldown": {"claude": {"until": "abc"}, "codex": 5}, "history": "x"}', encoding="utf-8")
stb = D.load_state(bad)
check("狀態檔欄位壞掉：重設、照常可用", stb["history"] == [] and "codex" not in stb["cooldown"]
      and D.ready_engines(D.Config({"DISPATCH_ENGINES": "claude,codex"}), stb, 0) == ["claude", "codex"])
bad.write_text("[1,2]", encoding="utf-8")
check("狀態檔整個壞掉：重設", D.load_state(bad) == {"cooldown": {}, "history": [], "tries": {}, "done": {}})
bad.write_text('{"tries": {"a": "abc", "b": 2, "c": true}}', encoding="utf-8")
check("tries 怪值丟掉", D.load_state(bad)["tries"] == {"b": 2})
bad.write_text('{"history": [{"tries": "x", "at": 1}], "cooldown": {"claude": {"until": 9e12, "why": 5}}}', encoding="utf-8")
check("--status 遇到怪欄位不崩潰", "claude：冷卻到" in D.status(D.Config({"DISPATCH_STATE": str(bad)})))

# 轉送站：讀過、只因逾期冒回收件匣的信不再叫醒
rp = relay_for("d10")
R.call_inbox = lambda url, tok, session, projects: [
    {"id": "44444444-0000", "from": "codex-pc", "subject": "逾期", "text": "x", "needs_action": True, "project": "mcp",
     "read": True, "overdue": {"late_hours": 3, "escalated": {"level": 1}}},
    {"id": "66666666-0000", "from": "codex-pc", "subject": "讀過逾期但沒人升級", "text": "x", "needs_action": True,
     "project": "mcp", "read": True, "overdue": {"late_hours": 3}},
    {"id": "55555555-0000", "from": "codex-pc", "subject": "沒讀過也逾期", "text": "x", "needs_action": True, "project": "mcp",
     "read": False, "overdue": {"late_hours": 3}}]
rp.poll_once(now=1000.0)
check("讀過、逾期、已升級過的不叫；沒讀過的、沒人升級過的照叫（不會默默掉）",
      sorted(it["id"] for it in rp.queue) == ["55555555-0000", "66666666-0000"])
srv.shutdown()


def test_all():
    bad = [n for n, ok in results if not ok]
    assert not bad, bad


if __name__ == "__main__":
    for n, ok in results:
        print(("通過 " if ok else "失敗 ") + n)
    bad = sum(1 for _, ok in results if not ok)
    print(f"共 {len(results)} 項，失敗 {bad} 項")
    sys.exit(1 if bad else 0)
