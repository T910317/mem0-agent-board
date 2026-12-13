"""金魚審查員離線測試：真的轉送站物件（不連圓桌）＋假的圓桌 rpc＋假的引擎指令。
跑法：python -X utf8 tests/test_goldfish.py"""
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "relay"))
import relay as R  # noqa: E402
import goldfish as G  # noqa: E402

R.log = lambda msg: None
G.log = lambda msg: None
results = []


def check(name, ok):
    results.append((name, bool(ok)))


rpc_calls = []


def fake_rpc(url, tok, name, args, timeout=20.0):
    rpc_calls.append((tok, name, args))
    if name == "memory_get":
        return [{"id": "abcdef1234", "text": "大象整理的設計說明：登入改用一次性代碼"}]
    return [{"id": "new-msg"}]


G.R.rpc = fake_rpc

tmp = Path(tempfile.mkdtemp(prefix="goldfish-test-"))
routes = tmp / "routes.json"
routes.write_text(json.dumps({"a": {"label": "board-ui", "projects": []}}), encoding="utf-8")
relay = R.Relay(R.Config({"RT_URL": "http://fake/mcp", "RT_TOKEN": "t", "RELAY_TOKEN": "relay-secret",
                          "ROUTES_FILE": str(routes), "RELAY_DATA": str(tmp / "relay"), "LEASE_SECONDS": "0.5"}))
srv = R.serve(relay, "127.0.0.1", 0)
url = f"http://127.0.0.1:{srv.server_address[1]}"

# 無頭身分判定
cfg_r = R.Config({"RT_URL": "x", "RT_TOKEN": "t", "RELAY_TOKEN": "r", "RT_EXTRA_TOKENS": "codex-pve=a,gemini-pve=b,hermes=c",
                  "ROUTES_FILE": str(routes)})
heads = {t["label"]: t["is_codex"] for t in R.targets(cfg_r) if not t["session"]}
check("codex、gemini 開頭是無頭身分，其他不是", heads == {"codex-pve": True, "gemini-pve": True, "hermes": False})

# 假引擎：記下參數、工作目錄內容、環境變數、收到的包裹
calls = tmp / "calls"
calls.mkdir()
fake = tmp / "engine"
fake.write_text("#!/usr/bin/env python3\nimport sys, os, json, time, uuid, pathlib\n"
                f"d = pathlib.Path({str(calls)!r})\n"
                "args = sys.argv[1:]\n"
                "prompt = sys.stdin.read() if '--stdin' in args else args[-1]\n"
                "(d / (str(time.time()) + uuid.uuid4().hex)).write_text(json.dumps({'argv': args, 'cwd_files': os.listdir('.'), "
                "'env': sorted(os.environ), 'prompt': prompt}, ensure_ascii=False), encoding='utf-8')\n"
                "out = [a for a in args if a.endswith('.answer.txt')]\n"
                "ans = '判定：有條件通過\\n理由：一次性代碼合理\\n待改：補逾時說明'\n"
                "open(out[0], 'w', encoding='utf-8').write(ans) if out else print(ans)\n", encoding="utf-8")
fake.chmod(fake.stat().st_mode | stat.S_IEXEC)

os.environ["RELAY_TOKEN"] = "relay-secret"  # 確認不會傳給金魚
env = {"RELAY_URL": url, "RELAY_TOKEN": "relay-secret", "RT_URL": "http://fake/mcp",
       "GOLDFISH_TOKENS": "codex-pve=tok-codex,gemini-pve=tok-gem", "WAIT_SECONDS": "0.3",
       "ENGINE_CODEX": f"{fake} --stdin -o {{out}}", "ENGINE_GEMINI": f"{fake} -p {{prompt}}",
       "GOLDFISH_ALLOW_SHARED_LOGIN": "1"}  # 這一段測兩種引擎都跑；預設只服務一種，見最後面
cfg = G.Config(env)
check("設定齊全沒有問題", cfg.problems() == [])
check("缺東西會講", len(G.Config({}).problems()) == 4)
check("身分清單取自權杖", cfg.labels == ["codex-pve", "gemini-pve"])
r = G.Runner(cfg)
check("wait 網址帶 only=headless 和 labels", "only=headless" in r.wait_url() and "codex-pve" in r.wait_url())


def item(key, label, is_codex=True, **kw):
    _, mid = key.split(":")
    return dict({"key": key, "label": label, "id": mid, "is_codex": is_codex, "queued_at": time.time(),
                 "subject": f"請審查 {mid}", "from": "claude-demo:設計串", "project": "demo",
                 "text": "請盲審這個設計。內網 192.168.1.5，token=abcdefghijkl", "reason": "要動手",
                 "needs_action": True}, **kw)


relay.queue = [item("board-ui:c1", "board-ui", False), item("codex-pve:x1", "codex-pve", ref="mem:abcdef12"),
               item("gemini-pve:g1", "gemini-pve"), item("codex-other:o1", "codex-other")]
n = r.once()
r.drain()
got = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(calls.iterdir())]
check("只領到自己管的兩封", n == 2 and len(got) == 2)
left = sorted(it["key"] for it in relay.queue)
check("收下就 ack，別人的信還在", left == ["board-ui:c1", "codex-other:o1"])
by = {("stdin" if "--stdin" in g["argv"] else "arg"): g for g in got}
pc = by.get("stdin", {}).get("prompt", "")
check("Codex 從 stdin 拿包裹、Gemini 從參數拿", "stdin" in by and "arg" in by and "請盲審" in by["arg"]["prompt"])
check("包裹有盲審規矩與判定格式", "不要讀檔" in pc and "不要上網" in pc and "判定：通過" in pc)
check("mem: 材料由跑腿抓好放進包裹", "一次性代碼" in pc and any(c[1] == "memory_get" and c[0] == "tok-codex" for c in rpc_calls))
check("內網位址和權杖被遮掉", "192.168.1.5" not in pc and "abcdefghijkl" not in pc and "[內網位址]" in pc)
check("金魚在空資料夾跑", all(g["cwd_files"] in ([], [".answer.txt"]) for g in got))
check("金魚拿不到任何權杖環境變數", all("RELAY_TOKEN" not in g["env"] and "GOLDFISH_TOKENS" not in g["env"] for g in got))
sends = [c for c in rpc_calls if c[1] == "message_send"]
acks = [c for c in rpc_calls if c[1] == "message_ack"]
s_codex = next((c for c in sends if c[0] == "tok-codex"), None)
check("用該身分權杖回信給送審者、reply_to 原信", s_codex and s_codex[2]["to"] == "claude-demo:設計串"
      and s_codex[2]["reply_to"] == "x1" and s_codex[2]["project"] == "demo")
check("回信主旨帶判定", s_codex and "有條件通過" in s_codex[2]["subject"] and len(s_codex[2]["subject"]) <= 80)
check("兩封都標已讀", sorted(c[2]["message_id"] for c in acks) == ["g1", "x1"])

# 引擎起不來：還是回信說失敗，不默默吞掉
rpc_calls.clear()
relay.queue.append(item("codex-pve:x2", "codex-pve"))
bad = G.Runner(G.Config(dict(env, ENGINE_CODEX=str(tmp / "沒有這個"))))
bad.once()
bad.drain()
fail_send = [c for c in rpc_calls if c[1] == "message_send"]
check("引擎起不來會回信說審查失敗", fail_send and "審查失敗" in fail_send[0][2]["subject"])

# 撤回的信：不審、只標已讀
rpc_calls.clear()
relay.queue.append(item("codex-pve:x3", "codex-pve", recall=True))
before = len(list(calls.iterdir()))
r.once()
r.drain()
check("撤回的信不審，只標已讀", len(list(calls.iterdir())) == before
      and [c[1] for c in rpc_calls] == ["message_ack"])

# 材料規則
check("GitHub PR 網址換成 .diff", G.github_raw("https://github.com/a/b/pull/13") == "https://github.com/a/b/pull/13.diff")
check("GitHub blob 換成 raw", G.github_raw("https://github.com/a/b/blob/main/x.py")
      == "https://raw.githubusercontent.com/a/b/main/x.py")
check("不在清單的網站不抓", "不在允許" in G.fetch_url(cfg, "https://evil.example.com/x"))
check("本機路徑不抓、請大象改", "本機路徑" in G.materials(cfg, "t", "F:\\x\\y.md")[0][1])
check("判定解析", G.verdict_of("判定：退回\n…") == "退回" and G.verdict_of("判定：有條件通過") == "有條件通過"
      and G.verdict_of("亂寫") == "無法判斷")
_leak = [
    "RELAY_TOKEN=s3cr3tvalue99", "DB_PASSWORD=hunter2hunter2", '{"token": "abcdefghijklmnop"}', "api_key: 'qwertyuiopasdf'",
    "glpat-ABCDEFGHIJKLMNOPQRST", "AKIAABCDEFGHIJKLMNOP", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop",
    "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAB3Nza\n-----END OPENSSH PRIVATE KEY-----", "postgres://u:pw1234@db/x",
]
_red = [G.redact(x) for x in _leak]
check("遮罩：帶前綴的鍵名、JSON、AWS、JWT、PEM、glpat、網址帳密都遮掉",
      all(sec not in r for sec, r in zip(["s3cr3tvalue99", "hunter2hunter2", "abcdefghijklmnop", "qwertyuiopasdf", "ABCDEFGHIJKLMNOPQRST",
                                           "AKIAABCDEFGHIJKLMNOP", "eyJzdWIiOiIxMjM0NTY3ODkwIn0", "AAAAB3Nza", "pw1234"], _red)))
check("遮罩：私有網段（127、169.254、100.64、IPv6、.lan）",
      all("[內網" in G.redact(x) for x in ["127.0.0.1", "169.254.1.2", "100.64.3.4", "fd12:3456::1", "nas.lan"]))
G.add_secrets("weird-tok_value!")
check("遮罩：跑腿手上的權杖原文不管長怎樣都遮", "weird-tok_value!" not in G.redact("x weird-tok_value! y"))
check("判定只認開頭：退回（不是通過）不會被當成通過", G.verdict_of("判定：退回（不是通過）") == "退回"
      and G.verdict_of("判定：有條件通過") == "有條件通過" and G.verdict_of("我覺得通過") == "無法判斷")
check("遮罩：Bearer、金鑰前綴", "xyz12345678" not in G.redact("Authorization: Bearer xyz12345678")
      and "ghp_" not in G.redact("ghp_ABCDEFGHIJKLMNOP"))

# 審查單：ref=ticket:單號 → packet 當材料、判定寫回 review_verdict
all_calls = []
ticket_fail = {"on": False}


def fake_rpc_all(url, tok, name, args, timeout=20.0):
    all_calls.append((tok, name, args))
    if name == "review_list":
        return [{"ticket_id": args["ticket_id"], "state": "recheck", "mode": "goldfish", "open_items": 1,
                 "packet": "送審：登入改版第二輪\n【上一輪留下的待改項】\n1. 補逾時說明",
                 "items": [{"n": 1, "text": "補逾時說明", "done": False}]}]
    if name == "review_verdict" and ticket_fail["on"]:
        raise RuntimeError("同一輪已判過")
    return [{"ok": True}]


G.rpc_all = fake_rpc_all
rpc_calls.clear()
relay.queue.append(item("codex-pve:t1", "codex-pve", ref="ticket:RV-7"))
r.once()
r.drain()
pt = json.loads(sorted(calls.iterdir(), key=lambda p: p.stat().st_mtime)[-1].read_text(encoding="utf-8"))["prompt"]
check("ticket: 用該身分讀審查單，packet 放進包裹", "上一輪留下的待改項" in pt and "已修好" in pt
      and any(c[1] == "review_list" and c[0] == "tok-codex" and c[2]["ticket_id"] == "RV-7" for c in all_calls))
vd = [c for c in all_calls if c[1] == "review_verdict"]
check("判定寫回審查單：有條件通過→conditional、blind、待改一行一項", vd and vd[0][2]["verdict"] == "conditional"
      and vd[0][2]["blind"] is True and vd[0][2]["items"] == "補逾時說明" and vd[0][2]["ticket_id"] == "RV-7")
check("寫進審查單就不另寄一般回信，但有標已讀", not [c for c in rpc_calls if c[1] == "message_send"]
      and [c[2]["message_id"] for c in rpc_calls if c[1] == "message_ack"] == ["t1"])
ticket_fail["on"] = True
rpc_calls.clear()
relay.queue.append(item("codex-pve:t2", "codex-pve", ref="ticket:RV-7"))
r.once()
r.drain()
check("審查單寫不進去就改回一般信", [c for c in rpc_calls if c[1] == "message_send"])
check("解析待改與已修好", G.parse_lists("判定：退回\n理由：x\n待改：\n1. 補說明\n- 改訊息\n已修好：1, 3")
      == (["補說明", "改訊息"], [1, 3]))

srv.shutdown()

# 一個金魚審查員只管一種引擎（12/13 資安審查：gemini 引擎沒有隔離，讀得到同一個容器裡 Codex 的登入資料）
check("gemini 預設指令帶 --sandbox", "--sandbox" in G.DEFAULT_ENGINES["gemini"].split())
env_two = {k: v for k, v in env.items() if k != "GOLDFISH_ALLOW_SHARED_LOGIN"}
cfg_two = G.Config(env_two)
check("兩種引擎放一起：預設只服務 codex", cfg_two.primary == "codex" and cfg_two.blocked == {"gemini"})
before = len(list(calls.iterdir()))
code_b, ans_b = G.Runner(cfg_two).run_goldfish("gemini-pve", "x")
check("被擋的引擎不會被啟動，回覆講原因和做法", code_b == 126 and len(list(calls.iterdir())) == before
      and "goldfish-gemini" in ans_b and "GOLDFISH_ALLOW_SHARED_LOGIN" in ans_b)
code_c, _ = G.Runner(cfg_two).run_goldfish("codex-pve", "x")
check("同一個審查員的 codex 照常跑", code_c == 0 and len(list(calls.iterdir())) == before + 1)
cfg_gem = G.Config(dict(env_two, GOLDFISH_TOKENS="gemini-pve=tok-gem"))
check("只有 gemini 身分的審查員就服務 gemini", cfg_gem.primary == "gemini" and not cfg_gem.blocked
      and G.Runner(cfg_gem).run_goldfish("gemini-pve", "x")[0] == 0)
check("明講接受風險才兩種一起", not cfg.blocked)

# 抓材料的轉址：只跟到允許的網站、換主機不帶權杖
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402
sr = G._SafeRedirect(("github.com", "raw.githubusercontent.com"))
req0 = urllib.request.Request("https://github.com/a/b/pull/1.diff", headers={"Authorization": "Bearer tok-gh", "User-Agent": "x"})


def redirect_to(target):
    try:
        return sr.redirect_request(req0, None, 302, "Found", {}, target)
    except urllib.error.HTTPError:
        return "refused"


same = redirect_to("https://github.com/a/b/pull/1.patch")
other = redirect_to("https://patch-diff.githubusercontent.com/raw/a/b/pull/1.diff")
check("同一台主機的轉址照帶權杖", same != "refused" and same.get_header("Authorization") == "Bearer tok-gh")
check("轉到 GitHub 放檔案的主機：跟過去但不帶權杖", other != "refused" and other.get_header("Authorization") is None
      and other.get_header("User-agent") == "x")
check("轉到清單外、內網、非 https、怪連接埠：不跟", all(redirect_to(u) == "refused" for u in (
    "https://evil.example.com/x", "http://github.com/x", "https://169.254.169.254/latest/meta-data",
    "https://github.com:8443/x", "https://githubusercontent.com.evil.example/x")))

fail = [n for n, ok in results if not ok]
for n, ok in results:
    print(("通過 " if ok else "失敗 ") + n)
print(f"共 {len(results)} 項，失敗 {len(fail)} 項")
sys.exit(1 if fail else 0)
