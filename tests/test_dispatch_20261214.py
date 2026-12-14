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


def fake_rpc(url, tok, name, args, timeout=20.0):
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
check("恢復後補寄", rp.dropped_check(now=260.0) == 1)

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
check("版號 1.2.0", R.VERSION == "1.2.0")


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
    waits = 0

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
        FakeRelay.acks.append(json.loads(self.rfile.read(n)))
        self._send({"ok": True})


srv = HTTPServer(("127.0.0.1", 0), FakeRelay)
threading.Thread(target=srv.serve_forever, daemon=True).start()
RURL = f"http://127.0.0.1:{srv.server_port}"


def item(i, **kw):
    return {"key": f"board-ui:id{i}", "label": "board-ui", "session": "board-ui", "id": f"id{i}-0000",
            "subject": f"第 {i} 件", "from": "codex-pc", "reason": "要動手", "project": "mcp",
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
check("收下就回報送達", FakeRelay.acks == [{"keys": ["board-ui:id1"]}])
check("交辦單有信件編號、主旨、回覆方法、做到哪要寫進度卡", "id1-0000" in txt and "第 1 件" in txt
      and 'reply_to="id1-0000"' in txt and "project_set_status" in txt and 'project_status("mcp")' in txt)
check("交辦單裡的祕密被遮掉", "abcdef1234567890" not in txt)
check("叫醒員的權杖沒交給 AI", "LEAK" not in txt)
st = D.load_state(tmp / "e1" / "state.json")
check("紀錄寫下誰做完", st["history"][-1]["result"] == "claude 做完")

# 2c 第一家額度用完：換下一家，附前一家做到哪，第一家進冷卻
seen_prompt.unlink()
FakeRelay.items = [item(2)]
d = disp("e2", ["claude", "codex"], ENGINE_CLAUDE=quota_eng, ENGINE_CODEX=ok_eng)
d.once()
txt = seen_prompt.read_text(encoding="utf-8")
st = D.load_state(tmp / "e2" / "state.json")
check("額度用完：同一封立刻換下一家做完", st["history"][-1]["result"] == "codex 做完"
      and [t["kind"] for t in st["history"][-1]["tries"]] == ["quota", "ok"])
check("下一家拿到前一家做到哪", "Working on step 2 of 5" in txt and "額度用完" in txt)
check("第一家進冷卻", float(st["cooldown"]["claude"]["until"]) > __import__("time").time() + 3000)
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

# 2f 其他失敗：換下一家但不冷卻；每一家都失敗：記「沒人接」
FakeRelay.items = [item(6)]
d = disp("e4", ["claude", "codex"], ENGINE_CLAUDE=fail_eng, ENGINE_CODEX=fail_eng)
d.once()
st = D.load_state(tmp / "e4" / "state.json")
check("一般失敗不冷卻、兩家都失敗記沒人接", st["cooldown"] == {} and st["history"][-1]["result"] == "沒人接"
      and [t["kind"] for t in st["history"][-1]["tries"]] == ["fail", "fail"])

# 2g 結束碼 0 就算做完，輸出提到 quota 也不誤判
FakeRelay.items = [item(7)]
d = disp("e5", ["claude"], ENGINE_CLAUDE=quota_ok_text)
d.once()
st = D.load_state(tmp / "e5" / "state.json")
check("做完的輸出剛好提到 quota：不誤判成額度用完", st["history"][-1]["result"] == "claude 做完" and st["cooldown"] == {})

# 2h 一次最多做幾封
FakeRelay.items, FakeRelay.acks = [item(i) for i in range(10, 15)], []
d = disp("e6", ["claude"], DISPATCH_MAX_ITEMS="2")
check("一次最多做 DISPATCH_MAX_ITEMS 封、只回報收下的", d.once() == 2 and FakeRelay.acks[-1] == {"keys": ["board-ui:id10", "board-ui:id11"]})

# 2h2 上一次還在跑：這次跳過
d = disp("e7", ["claude"])
held = D.acquire_lock(d.cfg.state.with_suffix(".lock"))
FakeRelay.items = [item(20)]
w = FakeRelay.waits
check("上一次還在跑：這次跳過、不領信", held and d.once() == 0 and FakeRelay.waits == w)
held.close()
check("上一次跑完：照常做", d.once() == 1)

# 2i 設定檢查
check("設定不完整會說", D.Config({}).problems() and any("RELAY_URL" in p for p in D.Config({}).problems()))
check("引擎沒指令會說", any("ENGINE_GEMINI" in p for p in D.Config({"RELAY_URL": "x", "RELAY_TOKEN": "y",
                                                               "DISPATCH_ENGINES": "claude,gemini"}).problems()))
check("撤回的信：交辦單叫它停手", "已撤回" in D.handoff(item(9, recall=True), []))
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
