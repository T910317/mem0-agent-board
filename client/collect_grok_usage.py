#!/usr/bin/env python3
"""把 Grok 的額度送進圓桌額度看板。只用 Python 標準函式庫；定時跑（例如每 30 分鐘）即可。

兩種來源，自動選（也可用 --source 指定）：

1. SuperGrok 訂閱（--source supergrok；這台有 grok 指令或 ~/.grok/auth.json 就用這個）
   讀「每週用量池」用了幾 %、幾時重置。
   首選：直接叫官方 Grok Build CLI 的 `grok usage --json`（CLI 自己管登入跟續期；找 grok 的順序：GROK_BIN、PATH、
   ~/.grok/bin、~/.local/bin）。CLI 2.x 改借 Cursor 的登入，下面讀權杖那條路對新版可能不通，所以只當備援。
   備援：跟官方 CLI 的 /usage 一樣問伺服器：
   拿 `grok login` 存在 ~/.grok/auth.json 的登入權杖，問 https://cli-chat-proxy.grok.com/v1/billing?format=credits。
   ⚠ 這不是公開 API：xAI 只在 grok-build 的 README 說過「可以拿 auth.json 的權杖直接打 cli-chat-proxy」，
   用量欄位沒有正式文件（CodexBar、9router 等開源工具都這樣讀），xAI 改版就可能壞，壞了會印錯誤、不送假數字。
   權杖只送 cli-chat-proxy.grok.com、不跟轉址、不印、不存；也不幫你續期（續期會用掉 CLI 的 refresh token，
   害 CLI 被登出），過期了請在那台電腦跑一次 `grok login`（權杖大約 7 天一換，平常用 grok 會自己續）。
   GROK_HOME 有設就讀 $GROK_HOME/auth.json。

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
import shutil
import subprocess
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
    ent = data.get(SG_SIGNIN)  # 只認 x.ai 登入那一格，不拿別家的權杖去試
    tok = (ent.get("key") or ent.get("access_token")) if isinstance(ent, dict) else None
    if not isinstance(tok, str) or not re.fullmatch(r"[\x21-\x7e]{10,8192}", tok):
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


# ---------------------------------------------------------------- 官方 CLI：grok usage --json（首選）
# 2026-12-17：Grok Build CLI 2.x 改借 Cursor 的登入，auth.json 不再是 x.ai 那一格，讀權杖那條路失效；
# 直接叫官方 CLI 自己報用量最不怕它換格式（CLI 自己負責登入、續期）。
CLI_TIMEOUT = 20
CLI_MAX_OUT = 256 * 1024


def grok_bin():
    """找 grok 執行檔：GROK_BIN → PATH → 安裝器常放的位置。找不到回 None。"""
    env = os.environ.get("GROK_BIN", "").strip()
    if env:
        return env if os.path.isfile(env) and os.access(env, os.X_OK) else None
    w = shutil.which("grok")
    if w:
        return w
    home = os.path.expanduser("~")
    for c in (os.path.join(home, ".grok", "bin", "grok"), os.path.join(home, ".local", "bin", "grok")):
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def parse_cli(data) -> dict:
    """grok usage --json 的輸出 → {used, resets_at, minutes, period}。看不懂就丟 ValueError（不送假數字）。"""
    if not isinstance(data, dict):
        raise ValueError("grok usage 回的不是物件")
    st = data.get("status")  # 不管哪種格式，先看有沒有報錯（Codex 審查）
    if st is not None and str(st).lower() != "ok":
        raise ValueError(f"grok usage 狀態不是 ok（{str(st)[:40]}）")
    if data.get("partialFailure") not in (None, False):
        raise ValueError("grok usage 只拿到部分資料（partialFailure），先不送")
    if "usedPercent" in data:
        used = _val(data.get("usedPercent"))
        if used is None or not 0 <= used <= 100:
            raise ValueError("grok usage 的 usedPercent 不是 0～100 的數字")
        per = str(data.get("period") or "").lower()
        weekly = per.startswith("week")
        return {"used": round(used, 1), "resets_at": _when(data.get("resetsAt") or data.get("resets_at")),
                "minutes": 7 * 24 * 60 if weekly else 0, "period": "weekly" if weekly else (per[:30] or "period")}
    for k in ("billing", "credits"):  # 有的版本把 billing 原樣包在裡面
        if isinstance(data.get(k), dict):
            return parse_billing(data[k])
    if isinstance(data.get("config"), dict):
        return parse_billing(data)
    raise ValueError("看不懂 grok usage 的格式（欄位：" + ", ".join(sorted(str(k)[:30] for k in data)[:12]) + "）")


def cli_usage(binpath: str) -> dict:
    """跑 grok usage --json（關掉 stdin、限時、限輸出大小），回 parse_cli 的結果。
    開新的行程群組，逾時就連同 grok 叫出來的小幫手一起收掉，免得每 30 分鐘留一隻孤兒（金魚 12/17）。"""
    import signal
    import select
    p = subprocess.Popen([binpath, "usage", "--json"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, start_new_session=True)

    def kill():
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            p.kill()
        p.wait()
    buf, end = bytearray(), time.monotonic() + CLI_TIMEOUT
    try:
        while True:  # 邊讀邊限大小，不讓吵鬧的 CLI 把記憶體吃光（Codex 審查）
            left = end - time.monotonic()
            if left <= 0:
                kill()
                raise ValueError(f"grok usage 超過 {CLI_TIMEOUT} 秒沒回")
            r, _, _ = select.select([p.stdout], [], [], min(left, 1.0))
            if not r:
                continue
            chunk = os.read(p.stdout.fileno(), 65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > CLI_MAX_OUT:
                kill()
                raise ValueError("grok usage 輸出太大，先不送")
        try:
            p.wait(timeout=max(0.1, end - time.monotonic()))
        except subprocess.TimeoutExpired:
            kill()
            raise ValueError(f"grok usage 超過 {CLI_TIMEOUT} 秒沒回")
    finally:
        p.stdout.close()
    raw = bytes(buf)
    if p.returncode != 0:
        raise ValueError(f"grok usage 結束碼 {p.returncode}（沒登入？在這台跑 grok login）")
    out = raw[:CLI_MAX_OUT].decode("utf-8", errors="replace")
    dec, i, broke, last, other = json.JSONDecoder(), out.find("{"), False, None, None
    while i >= 0:  # 前面若有帶大括號的訊息行，往後找下一個能解的 JSON
        try:
            data, end = dec.raw_decode(out, i)
        except ValueError:
            broke, i = True, out.find("{", i + 1)
            continue
        if isinstance(data, dict):
            try:
                return parse_cli(data)
            except ValueError as e:  # 前面訊息裡夾的小 JSON 不算，往後找；都不行就報第一個看起來像用量的錯
                last = last or (e if ("status" in data or "usedPercent" in data) else None)
                other = other or e
        i = out.find("{", end)  # 從這個物件後面找：鑽進被拒的物件裡面，會把它夾帶的舊數字當成現在的
    if last or other:
        raise last or other
    raise ValueError("grok usage 的 JSON 壞掉" if broke else "grok usage 沒有輸出 JSON（這版 CLI 可能沒有 --json）")


def _pick(src: str) -> str:
    if src != "auto":
        return src
    if grok_bin() or os.path.exists(auth_path()):
        return "supergrok"
    if os.environ.get("XAI_MANAGEMENT_KEY", "").strip():
        return "api"
    return ""


def _supergrok():
    """回 (報告, 一行結果) 或 (None, 錯誤訊息)。先問官方 CLI（grok usage --json），不行再走 auth.json 權杖。訊息裡不會有權杖。"""
    errs = []
    b = grok_bin()
    if b:
        try:
            u = cli_usage(b)
            return report_supergrok(u), f"SuperGrok 每週用了 {u['used']}%（重置 {u['resets_at'] or '不明'}；來源 grok usage）"
        except (ValueError, OSError, RecursionError) as e:
            errs.append(f"grok usage：{e if isinstance(e, ValueError) else type(e).__name__}")
        if not os.path.exists(auth_path()):
            return None, "讀 SuperGrok 用量失敗：" + "；".join(errs)
    pre = ("；".join(errs) + "；") if errs else ""
    try:
        u = supergrok_usage(read_token())
    except urllib.error.HTTPError as e:
        hint = "（登入過期？在這台電腦跑 grok login）" if e.code in (401, 403) else ""
        return None, f"讀 SuperGrok 用量失敗：{pre}HTTP {e.code}{hint}"
    except ValueError as e:
        return None, f"讀 SuperGrok 用量失敗：{pre}{e}"
    except (urllib.error.URLError, OSError, TypeError, AttributeError, http.client.HTTPException, RecursionError) as e:
        return None, f"讀 SuperGrok 用量失敗：{pre}{type(e).__name__}"
    return report_supergrok(u), f"SuperGrok 每週用了 {u['used']}%（重置 {u['resets_at'] or '不明'}）"


def main() -> int:
    ap = argparse.ArgumentParser(description="Grok 額度 → 圓桌")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--source", choices=("auto", "supergrok", "api"), default="auto",
                    help="supergrok＝訂閱的每週用量（先問 grok usage --json，再讀 grok login 的權杖）；api＝xAI API 預付餘額（管理金鑰）")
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
        print("找不到 Grok（沒有 grok 指令、也沒有登入檔）：SuperGrok 訂閱請先在這台電腦跑 grok login（裝 Grok Build CLI）；"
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
