"""Codex 收信小幫手離線測試：真的轉送站物件（不連圓桌）＋假的 codex 指令。
跑法：python -X utf8 tests/test_codex_lastmile.py"""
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
import codex_lastmile as L  # noqa: E402

R.log = lambda msg: None
L.log = lambda msg: None
results = []


def check(name, ok):
    results.append((name, bool(ok)))


tmp = Path(tempfile.mkdtemp(prefix="lastmile-test-"))
routes = tmp / "routes.json"
routes.write_text(json.dumps({"a": {"label": "board-ui", "projects": []}}), encoding="utf-8")
relay = R.Relay(R.Config({"RT_URL": "http://fake/mcp", "RT_TOKEN": "t", "RELAY_TOKEN": "relay-secret",
                          "ROUTES_FILE": str(routes), "RELAY_DATA": str(tmp / "relay"), "LEASE_SECONDS": "0.5"}))
srv = R.serve(relay, "127.0.0.1", 0)
url = f"http://127.0.0.1:{srv.server_address[1]}"

# 假 codex：把參數和派工單寫到檔案
calls = tmp / "calls"
calls.mkdir()
fake = tmp / "codex"
fake.write_text("#!/usr/bin/env python3\nimport sys, json, time, uuid, pathlib\n"
                f"d = pathlib.Path({str(calls)!r})\n"
                "(d / (str(time.time()) + uuid.uuid4().hex)).write_text(json.dumps({'argv': sys.argv[1:], "
                "'stdin': sys.stdin.read()}, ensure_ascii=False), encoding='utf-8')\nprint('回信完成')\n",
                encoding="utf-8")
fake.chmod(fake.stat().st_mode | stat.S_IEXEC)


def item(key, label, is_codex, **kw):
    lab, mid = key.split(":")
    return dict({"key": key, "label": label, "id": mid, "is_codex": is_codex, "queued_at": time.time(),
                 "subject": f"主旨 {mid}", "from": "claude-demo:審查串", "project": "demo", "text": "請審查",
                 "reason": "要動手", "needs_action": True}, **kw)


relay.queue = [item("board-ui:c1", "board-ui", False), item("codex-pve:x1", "codex-pve", True),
               item("codex-other:x2", "codex-other", True)]

env = {"RELAY_URL": url, "RELAY_TOKEN": "relay-secret", "CODEX_BIN": str(fake), "CODEX_WORKDIR": str(tmp),
       "CODEX_LABELS": "codex-pve", "WAIT_SECONDS": "0.3"}
cfg = L.Config(env)
check("設定齊全沒有問題", cfg.problems() == [])
check("缺網址和權杖會講", len(L.Config({}).problems()) == 2)
check("預設唯讀沙盒", "read-only" in cfg.codex_args)
check("wait 網址帶 only=codex 和 labels", "only=codex" in L.wait_url(cfg) and "labels=codex-pve" in L.wait_url(cfg))

r = L.Runner(cfg)
n = r.once()
for _ in range(cfg.max_parallel):
    r.slots.acquire()
got = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(calls.iterdir())]
check("只領到指定的 Codex 身分那一封", n == 1 and len(got) == 1)
check("用 codex exec 跑、從 stdin 給派工單", got and got[0]["argv"][0] == "exec" and got[0]["argv"][-1] == "-")
job = got[0]["stdin"] if got else ""
check("派工單有身分、信編號、回信方式", "codex-pve" in job and "x1" in job and "message_send" in job
      and "reply_to" in job and "message_ack" in job)
check("派工單把信件標成資料、不准不可逆", "資料" in job and "不可逆" in job)
left = sorted(it["key"] for it in relay.queue)
check("起得來就 ack：那封離開佇列，別人的信還在", left == ["board-ui:c1", "codex-other:x2"])

# codex 起不來：不 ack，留在佇列等租約到期再交
relay.queue.append(item("codex-pve:x3", "codex-pve", True))
bad = L.Runner(L.Config(dict(env, CODEX_BIN=str(tmp / "沒有這個"))))
bad.once()
check("codex 起不來不 ack，信還在佇列", any(it["key"] == "codex-pve:x3" for it in relay.queue))

# 長本文截斷
long_job = L.job_prompt(item("codex-pve:x4", "codex-pve", True, text="字" * 5000))
check("長本文截斷並提示用 inbox 讀全文", len(long_job) < 4500 and "全文請用 inbox 讀" in long_job)

# 轉送站連不到：once 丟出連線錯誤（loop 會退避重試）
try:
    L.Runner(L.Config(dict(env, RELAY_URL="http://127.0.0.1:1"))).once()
    check("連不到轉送站會丟錯給 loop 退避", False)
except OSError:
    check("連不到轉送站會丟錯給 loop 退避", True)

srv.shutdown()
fail = [n for n, ok in results if not ok]
for n, ok in results:
    print(("通過 " if ok else "失敗 ") + n)
print(f"共 {len(results)} 項，失敗 {len(fail)} 項")
sys.exit(1 if fail else 0)
