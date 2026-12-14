#!/usr/bin/env python3
"""每日 AI 對帳單的收集程式：用開源的 tokscale（https://github.com/junhoyeo/tokscale，tokens.ci 背後那支）
讀這台電腦上各家 AI（Codex CLI、Claude Code、Antigravity、LM Studio、Grok…）的本機紀錄，
把「用戶端 × 模型」的用量和 API 等值費用，每天一份送進圓桌（usage_receipt_report）。只用 Python 標準函式庫。

  python3 collect_tokscale.py                       送今天和昨天（昨天補齊跨午夜的）
  python3 collect_tokscale.py --days 30             第一次跑：補最近 30 天
  python3 collect_tokscale.py --machine mini --dry-run

定時跑（例如每 30 分鐘）就好；同一天同一台重送會覆蓋，不會重複算。每台電腦各跑各的，--machine 取不同名字，圓桌會加總。

設定：
  --tokscale "bunx tokscale@latest"   tokscale 怎麼叫（預設 tokscale；沒裝可以用 bunx／npx）
  --machine 名字                       這台電腦在對帳單上的名字（預設主機名稱，小寫英數、_、-）
  RT_URL／RT_TOKEN                     圓桌連線，同 rt_client.py
日期以這台電腦的本地時間切（tokscale 也是）；圓桌那邊以台北時間（UTC+8）當「今天」，電腦不在 UTC+8 時日界會差幾小時。
tokscale 只在本機讀檔，這支不會把對話內容送出去，只送每個模型的 token 數、訊息數和費用。
"""
import argparse
import datetime as dt
import json
import os
import re
import shlex
import socket
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rt_client  # noqa: E402

KEEP = ("client", "model", "input", "output", "cacheRead", "cacheWrite", "messageCount", "cost")


def machine_name(v: str = "") -> str:
    s = re.sub(r"[^a-z0-9_-]+", "-", (v or socket.gethostname() or "default").lower()).strip("-_")
    return (s or "default")[:32]


def run_tokscale(cmd: str, day: str, timeout: float = 300) -> list:
    args = shlex.split(cmd) + ["models", "--json", "--group-by", "client,model", "--since", day, "--until", day]
    p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"tokscale 結束碼 {p.returncode}")
    out = p.stdout.strip()
    start = out.find("{")  # 前面可能有 bunx／npx 的安裝訊息
    data = json.loads(out[start:] if start >= 0 else out)
    ents = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(ents, list):
        raise ValueError("tokscale 的 JSON 沒有 entries")
    return [{k: e.get(k) for k in KEEP} for e in ents if isinstance(e, dict)]


def main() -> int:
    ap = argparse.ArgumentParser(description="tokscale → 圓桌每日對帳單")
    ap.add_argument("--days", type=int, default=2)
    ap.add_argument("--machine", default="")
    ap.add_argument("--tokscale", default=os.environ.get("TOKSCALE_CMD", "tokscale"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    machine = machine_name(a.machine)
    ep = None if a.dry_run else rt_client.endpoint()
    if ep is not None and not ep[1]:
        print("找不到圓桌權杖（設 RT_TOKEN）", file=sys.stderr)
        return 2
    today = dt.date.today()
    bad = 0
    for i in range(max(1, min(a.days, 400)) - 1, -1, -1):
        day = (today - dt.timedelta(days=i)).isoformat()
        try:
            ents = run_tokscale(a.tokscale, day)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as e:
            print(f"{day}：tokscale 失敗（{type(e).__name__}）", file=sys.stderr)
            bad += 1
            continue
        rep = {"day": day, "machine": machine, "source": "tokscale", "entries": ents}
        if a.dry_run:
            print(json.dumps(rep, ensure_ascii=False))
            continue
        try:
            res = rt_client.call(ep, "usage_receipt_report", {"receipt": rep})
        except Exception as e:  # noqa: BLE001
            print(f"{day}：送圓桌失敗（{type(e).__name__}）", file=sys.stderr)
            bad += 1
            continue
        r = res[0] if res and isinstance(res[0], dict) else {}
        if not r.get("ok"):  # 沒明確收到 ok 就當失敗（Codex 審查：JSON-RPC 錯誤會回空的）
            print(f"{day}：圓桌沒收（{r.get('error') or '沒有回應'}）", file=sys.stderr)
            bad += 1
        else:
            print(f"{day}：{machine} 送了 {r.get('entries', 0)} 筆")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
