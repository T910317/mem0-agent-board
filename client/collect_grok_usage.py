#!/usr/bin/env python3
"""把 Grok（xAI API）的預付餘額送進圓桌額度看板。只用 Python 標準函式庫；定時跑（例如每 30 分鐘）即可。

  python3 collect_grok_usage.py            讀餘額、送 usage_report，印一行結果
  python3 collect_grok_usage.py --dry-run  只讀餘額、印出要送的內容，不送

設定（環境變數）：
  XAI_MANAGEMENT_KEY   xAI 主控台建立的「管理金鑰」（不是一般 API 金鑰）；只送到 management-api.x.ai，不印、不存檔
  XAI_TEAM_ID          xAI 團隊編號（主控台網址或設定頁可以看到）
  RT_URL／RT_TOKEN     圓桌連線，同 rt_client.py（也讀 ~/.config/roundtable/client.json）
  GROK_PLAN            選填，看板上顯示的方案文字（例如 API 預付）

只支援 xAI API 的預付餘額（官方管理 API：GET /v1/billing/teams/{team_id}/prepaid/balance）。
SuperGrok／X Premium 這類訂閱沒有官方查詢方式，不支援。
xAI 的帳目「買點數是負數、花掉是正數」，所以 total 是負的＝還有餘額；這裡換成正的美元數字送出。
"""
import argparse
import json
import math
import os
import re
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rt_client  # noqa: E402

API = "https://management-api.x.ai"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # 管理金鑰只送 management-api.x.ai，不跟著轉址送去別處


def balance_usd(key: str, team: str, timeout: float = 20) -> float:
    """回傳剩餘預付餘額（美元，正數＝還有錢）。"""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", team):
        raise ValueError("XAI_TEAM_ID 格式不對")
    req = urllib.request.Request(f"{API}/v1/billing/teams/{team}/prepaid/balance",
                                 headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
    with urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout) as r:
        data = json.loads(r.read(1 << 20).decode("utf-8", errors="replace"))
    cents = float(((data or {}).get("total") or {}).get("val"))
    if not math.isfinite(cents):
        raise ValueError("餘額不是有限數字")
    return round(-cents / 100, 2)


def report(usd: float) -> dict:
    return {"source": "grok-collector", "providers": [{
        "id": "grok", "name": "Grok", "plan": os.environ.get("GROK_PLAN", "xAI API 預付"), "billing": "預付",
        "credits": {"balance": usd, "has_credits": usd > 0}}]}


def main() -> int:
    ap = argparse.ArgumentParser(description="Grok 額度 → 圓桌")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    key, team = os.environ.get("XAI_MANAGEMENT_KEY", "").strip(), os.environ.get("XAI_TEAM_ID", "").strip()
    if not key or not team:
        print("沒設 XAI_MANAGEMENT_KEY 或 XAI_TEAM_ID", file=sys.stderr)
        return 2
    try:
        usd = balance_usd(key, team)
    except (urllib.error.URLError, OSError, ValueError, TypeError, AttributeError) as e:
        print(f"讀 xAI 餘額失敗：{type(e).__name__}", file=sys.stderr)
        return 1
    rep = report(usd)
    if a.dry_run:
        print(json.dumps(rep, ensure_ascii=False))
        return 0
    ep = rt_client.endpoint()
    if not ep[1]:
        print("找不到圓桌權杖（設 RT_TOKEN）", file=sys.stderr)
        return 2
    try:
        res = rt_client.call(ep, "usage_report", {"report": rep})
    except (urllib.error.URLError, OSError, RuntimeError) as e:
        print(f"送圓桌失敗：{type(e).__name__}", file=sys.stderr)
        return 1
    r = res[0] if res else {}
    if r.get("error") or not r.get("providers"):
        print(f"圓桌沒收：{r.get('error') or r.get('skipped') or '沒有回應'}", file=sys.stderr)
        return 1
    print(f"Grok 餘額 ${usd:.2f} 已送圓桌")
    return 0


if __name__ == "__main__":
    sys.exit(main())
