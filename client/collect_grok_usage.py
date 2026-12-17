#!/usr/bin/env python3
"""把 Grok 的額度送進圓桌額度看板。只用 Python 標準函式庫；定時跑（例如每 30 分鐘）即可。

兩種來源，自動選（也可用 --source 指定）：

1. SuperGrok 訂閱（--source supergrok；有 ~/.grok/auth.json 就用這個）
   讀「每週用量池」用了幾 %、幾時重置。做法跟官方 Grok Build CLI（`grok`）的 /usage 一樣：
   拿 `grok login` 存在 ~/.grok/auth.json 的登入權杖，問 https://cli-chat-proxy.grok.com/v1/billing?format=credits。
   ⚠ 這不是公開 API：xAI 只在 grok-build 的 README 說過「可以拿 auth.json 的權杖直接打 cli-chat-proxy」，
   用量欄位沒有正式文件（CodexBar、9router 等開源工具都這樣讀），xAI 改版就可能壞，壞了會印錯誤、不送假數字。
   權杖只送 cli-chat-proxy.grok.com、不跟轉址、不印、不存；也不幫你續期（續期會用掉 CLI 的 refresh token，
   害 CLI 被登出），過期了請在那台電腦跑一次 `grok login`（權杖大約 7 天一換，平常用 grok 會自己續）。
   GROK_HOME 有設就讀 $GROK_HOME/auth.json。權杖格子：舊版 "https://accounts.x.ai/sign-in"，
   Grok CLI 2.x 新版 "cursor::session"（字串或含 key／access_token 的物件都認），別的格子一律不碰。

2. xAI API 預付餘額（--source api；有 XAI_MANAGEMENT_KEY 就用這個）
   官方管理 API：GET /v1/billing/teams/{team_id}/prepaid/balance。
   XAI_MANAGEMENT_KEY  主控台建立的「管理金鑰」（不是一般 API 金鑰）；只送到 management-api.x.ai
   XAI_TEAM_ID         xAI 團隊編號
   xAI 的帳目「買點數是負數、花掉是正數」，所以 total 是負的＝還有餘額；這裡換成正的美元數字送出。

  python3 collect_grok_usage.py            自動選來源、送 usage_report，印一行結果
  python3 collect_grok_usage.py --dry-run  只讀、印出要送的內容，不送

其他設定：RT_URL／RT_TOKEN（圓桌連線，同 rt_client.py）、GROK_PLAN（選填，看板上顯示的方案文字）。
token 用量（每天各模型用了多少）不在這支：Grok Build CLI 的紀錄由 collect_tokscale.py 收進每日對帳單。
"""
import argparse
import datetime as dt
import json
import math
import os
import re
import sys
import time
import http.client
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rt_client  # noqa: E402

API = "https://management-api.x.ai"
SG_BILLING = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
SG_SIGNIN = "https://accounts.x.ai/sign-in"  # auth.json 裡登入權杖那一格的名字（grok-build README）
SG_SESSION = "cursor::session"  # Grok CLI 2.x 新版 auth.json 只剩這一格（VM213 實測 2.0.21，12/17）
SG_SLOTS = (SG_SIGNIN, SG_SESSION)  # 只認 Grok CLI 自己寫的這兩格，不拿別家的權杖去試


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


# ---------------------------------------------------------------- SuperGrok 訂閱
def auth_path() -> str:
    home = os.environ.get("GROK_HOME", "").strip() or os.path.join(os.path.expanduser("~"), ".grok")
    return os.path.join(home, "auth.json")


def _jwt_exp(tok: str):
    try:
        seg = tok.split(".")[1]
        import base64
        pl = json.loads(base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)))
        e = float(pl.get("exp"))
        return e if math.isfinite(e) else None
    except Exception:  # noqa: BLE001 不是 JWT 就不知道幾時過期，交給伺服器判
        return None


def read_token(path: str = None, now: float = None) -> str:
    """從 grok login 的 auth.json 拿登入權杖。過期或找不到就丟 ValueError（不續期）。"""
    now = time.time() if now is None else now
    with open(path or auth_path(), encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("auth.json 格式不對")
    tok, ent = None, {}
    for slot in SG_SLOTS:  # 舊版 accounts.x.ai 優先，新版 cursor::session 其次
        e = data.get(slot)
        if isinstance(e, str):
            cand, e = e, {}
        elif isinstance(e, dict):
            cand = next((e[k] for k in ("key", "access_token", "accessToken", "token")
                         if isinstance(e.get(k), str) and re.fullmatch(r"[\x21-\x7e]{10,8192}", e[k])), None)
        else:
            continue
        if isinstance(cand, str) and re.fullmatch(r"[\x21-\x7e]{10,8192}", cand):
            tok, ent = cand, e
            break
    if tok is None:
        raise ValueError("auth.json 裡找不到登入權杖（先在這台電腦跑 grok login）")
    exp = _jwt_exp(tok)
    for k in ("expires_at", "expiresAt"):
        v = ent.get(k)
        if exp is None and isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            exp = v / 1000 if v > 1e11 else float(v)
    if exp is not None and exp < now:
        raise ValueError("Grok 登入權杖過期了（在這台電腦跑一次 grok login，或開一下 grok 讓它自己續）")
    return tok


def _val(v):
    """protobuf-json 的 {"val": n} 或直接數字 → float；拿不到回 None。"""
    if isinstance(v, dict):
        v = v.get("val")
    if isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _when(v):
    """ISO 字串、epoch 秒／毫秒、{"seconds": n} → ISO 字串（UTC）；看不懂回 None。"""
    if isinstance(v, dict):
        v = v.get("seconds", v.get("val"))
    if isinstance(v, str) and not re.fullmatch(r"\d+(\.\d+)?", v.strip()):
        try:
            t = dt.datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return (t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)).astimezone(dt.timezone.utc).isoformat()
    x = _val(v)
    if x is None:
        return None
    x = x / 1000 if x > 1e11 else x
    if not 1e9 <= x <= 1e10:
        return None
    return dt.datetime.fromtimestamp(x, dt.timezone.utc).isoformat()


def parse_billing(data) -> dict:
    """cli-chat-proxy 的 billing?format=credits → {used, resets_at, minutes, period}。拿不到用了幾 % 就丟 ValueError（不送假數字）。"""
    if not isinstance(data, dict):
        raise ValueError("回應不是物件")
    cfg = data.get("config") if isinstance(data.get("config"), dict) else data
    used = _val(cfg.get("creditUsagePercent", cfg.get("credit_usage_percent")))
    if used is None:
        cap, spent = _val(cfg.get("onDemandCap")), _val(cfg.get("onDemandUsed"))
        if cap and cap > 0:
            if spent is None and cfg.get("onDemandUsed") is not None:
                raise ValueError("onDemandUsed 看不懂（先不送）")  # 有給但壞掉≠0（Codex 審查）
            used = (spent or 0.0) / cap * 100  # proto3 的 JSON 會省略 0，完全沒給＝用了 0
    per = cfg.get("currentPeriod") if isinstance(cfg.get("currentPeriod"), dict) else {}
    if used is None:
        raise ValueError("回應裡沒有「用了幾 %」（本週可能還沒用過、或 xAI 改了格式；先不送）")
    used = max(0.0, min(100.0, used))
    ptype = str(per.get("type") or "")
    end, start = _when(per.get("end")), _when(per.get("start"))
    minutes = 0
    if end and start:
        m = (dt.datetime.fromisoformat(end) - dt.datetime.fromisoformat(start)).total_seconds() / 60
        minutes = int(m) if 0 < m <= 45 * 24 * 60 else 0
    weekly = "WEEK" in ptype.upper() or (not ptype and minutes == 7 * 24 * 60)
    if weekly and not minutes:
        minutes = 7 * 24 * 60
    return {"used": round(used, 1), "resets_at": end or _when(cfg.get("billingPeriodEnd")),
            "minutes": minutes, "period": "weekly" if weekly else (ptype.lower()[:30] or "period")}


def supergrok_usage(token: str, timeout: float = 20) -> dict:
    req = urllib.request.Request(SG_BILLING, headers={
        "Authorization": f"Bearer {token}", "X-XAI-Token-Auth": "xai-grok-cli", "Accept": "application/json",
        "x-grok-client-mode": "headless"})
    with urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout) as r:
        data = json.loads(r.read(1 << 20).decode("utf-8", errors="replace"))
    return parse_billing(data)


def report_supergrok(u: dict) -> dict:
    label = "每週" if u["period"] == "weekly" else "本期"
    return {"source": "grok-collector", "providers": [{
        "id": "grok", "name": "Grok", "plan": os.environ.get("GROK_PLAN", "SuperGrok 訂閱"), "billing": "訂閱",
        # 明確清掉以前 API 模式留下的預付餘額，免得訂閱卡片一直掛著舊的錢（Codex 審查）
        "credits": {"balance": None},
        "windows": [{"key": "7d" if u["period"] == "weekly" else "period", "label": label, "used": u["used"],
                     "resets_at": u["resets_at"], "minutes": u["minutes"]}]}]}


def _pick(src: str) -> str:
    if src != "auto":
        return src
    if os.path.exists(auth_path()):
        return "supergrok"
    if os.environ.get("XAI_MANAGEMENT_KEY", "").strip():
        return "api"
    return ""


def _supergrok():
    """回 (報告, 一行結果) 或 (None, 錯誤訊息)。訊息裡不會有權杖。"""
    try:
        u = supergrok_usage(read_token())
    except urllib.error.HTTPError as e:
        hint = "（登入過期？在這台電腦跑 grok login）" if e.code in (401, 403) else ""
        return None, f"讀 SuperGrok 用量失敗：HTTP {e.code}{hint}"
    except ValueError as e:
        return None, f"讀 SuperGrok 用量失敗：{e}"
    except (urllib.error.URLError, OSError, TypeError, AttributeError, http.client.HTTPException, RecursionError) as e:
        return None, f"讀 SuperGrok 用量失敗：{type(e).__name__}"
    return report_supergrok(u), f"SuperGrok 每週用了 {u['used']}%（重置 {u['resets_at'] or '不明'}）"


def main() -> int:
    ap = argparse.ArgumentParser(description="Grok 額度 → 圓桌")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--source", choices=("auto", "supergrok", "api"), default="auto",
                    help="supergrok＝訂閱的每週用量（讀 grok login）；api＝xAI API 預付餘額（管理金鑰）")
    a = ap.parse_args()
    src = _pick(a.source)
    if src == "supergrok":
        rep, done = _supergrok()
        if rep is None:
            print(done, file=sys.stderr)
            # 自動模式：訂閱讀不到、又有設管理金鑰，就退回 API 預付餘額（金魚 12/15：別讓裝了 CLI 的 API 用戶整個斷掉）
            if a.source == "auto" and os.environ.get("XAI_MANAGEMENT_KEY", "").strip():
                src = "api"
            else:
                return 1
    if src == "api":
        key, team = os.environ.get("XAI_MANAGEMENT_KEY", "").strip(), os.environ.get("XAI_TEAM_ID", "").strip()
        if not key or not team:
            print("沒設 XAI_MANAGEMENT_KEY 或 XAI_TEAM_ID", file=sys.stderr)
            return 2
        try:
            usd = balance_usd(key, team)
        except (urllib.error.URLError, OSError, ValueError, TypeError, AttributeError) as e:
            print(f"讀 xAI 餘額失敗：{type(e).__name__}", file=sys.stderr)
            return 1
        rep, done = report(usd), f"Grok 餘額 ${usd:.2f}"
    elif src != "supergrok":
        print("找不到 Grok 登入：SuperGrok 訂閱請先在這台電腦跑 grok login（裝 Grok Build CLI）；"
              "API 預付請設 XAI_MANAGEMENT_KEY＋XAI_TEAM_ID", file=sys.stderr)
        return 2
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
    r = res[0] if res and isinstance(res[0], dict) else {}
    if r.get("error") or not r.get("providers"):
        print(f"圓桌沒收：{r.get('error') or r.get('skipped') or '沒有回應'}", file=sys.stderr)
        return 1
    print(f"{done} 已送圓桌")
    return 0


if __name__ == "__main__":
    sys.exit(main())
