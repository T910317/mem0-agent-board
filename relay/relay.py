"""圓桌轉送站（大腦）。

替路由表上的每一串（以及另外給權杖的身分，例如 codex-laptop）定時看圓桌收件匣，
把該叫醒的信排進佇列；最後一哩（收信那台電腦的 wake/inbox_wait.py --relay）長輪詢 /wait 拿走一批，
去叫醒對應的 Claude 串或起一條 Codex。轉送站自己不 ack 圓桌的信、不回信、不做事。
唯一例外（1.2.0）：要求查收（receipt）的信，最後一哩回報送達後，轉送站用收件人的身分替那一串蓋「已投遞」章
（message_mark_delivered）。投遞章不算已讀，收件匣照樣列出，收件串自己讀完還是要簽收。

只用標準函式庫；裝了 httpx（容器裡有）就用 httpx 連圓桌，沒裝就用 urllib。

環境變數
  RT_URL           圓桌 MCP 網址，例 http://roundtable:8890/mcp
  RT_TOKEN         路由表那個身分（例 claude-laptop）的權杖；用它帶 session=串名 逐串收信
  RT_TOKEN_<名字>  其他身分的權杖，名字寫法同伺服器的 MCP_TOKEN_<名字>（RT_TOKEN_CODEX_LAPTOP → codex-laptop）
  RT_EXTRA_TOKENS  同上的另一種寫法，給 docker compose 用：codex-laptop=權杖,hermes=權杖（逗號或分號隔開）
                   這些身分沒分串，整個收件匣一起看，標籤就是身分名；名字 codex、gemini 開頭的視為無頭身分
                   （HEADLESS_PREFIXES 可改），交給金魚審查員（goldfish.py）
  RELAY_TOKEN      最後一哩連 /wait、/ack 要帶的權杖（必填）
  POLL_SECONDS     幾秒看一次圓桌，預設 30
  ROUTES_FILE      路由表 session-routes.json（容器裡掛在 /data/ui/session-routes.json）
  RELAY_DATA       狀態資料夾：seen.json（排過的信）、queue.json（佇列）、wakes.json（每串每小時計數）、pending.json（寬限期）、
                   pings.json（叫了幾次）、stalled.json（暫時還沒解決），預設 ./data/relay
  RELAY_BIND、RELAY_PORT  HTTP 綁的位址和埠，預設 127.0.0.1:8891（容器裡 0.0.0.0）
  MAX_PER_HOUR     每個標籤一小時最多排幾封 AI 寄的信，預設 3；多的留在圓桌下次再排。使用者寄的不受限
  LEASE_SECONDS    交給最後一哩後多久沒 ack 就再交一次，預設 300
  GRACE_SECONDS    路由表上 Claude 串的寬限期（秒），預設 600：信寄出後過了這麼久還留在收件匣（收件串沒處理）才排進佇列，
                   讓有自己等信器的串先醒來處理；另外給權杖的身分（Codex）不等，信一到就排。設 0 就都不等
  MAX_PINGS        路由表上 Claude 串的每封信最多叫幾次，預設 3：叫過之後信還留在收件匣（收件串沒處理）就再叫一次；
                   叫滿還沒人處理就歸到「暫時還沒解決」（stalled.json，看 /stalled），不再叫，寄一封「球掉了」給寄件人（DROPPED_NOTIFY）。Codex 身分只起一次線，不重叫
  REPING_SECONDS   叫過之後隔多久再叫（秒），從最後一哩回報送達算起，預設 600，至少 60
  MAX_ATTEMPTS     同一封信（同一個 key）交給最後一哩幾次還沒回報送達就不再交，歸到「暫時還沒解決」，預設 10
                   （0.3.0，2026-11-02：之前沒上限，租約到期就每 5 分鐘重交，一封信交了 82 次、每次都叫醒值班串）
  WATCHDOG_SECONDS 看門狗（0.5.0）：佇列有信、卻超過這麼多秒沒有最後一哩來 /wait 領，就用圓桌寄一封警報，預設 900；0 = 關掉
  WATCHDOG_REPEAT_SECONDS  同一種警報隔多久才再寄一次，預設 21600（6 小時），至少 600
  WATCHDOG_TO      警報寄給誰（圓桌 message_send 的 to），預設 user
  DELIVERY_STAMP   要求查收的信送達後蓋「已投遞」章（1.2.0），預設 1；0 = 不蓋
  DROPPED_NOTIFY   球掉了通知（1.3.0）：信叫滿 MAX_PINGS 次或交滿 MAX_ATTEMPTS 次還沒人接、歸到「暫時還沒解決」時，
                   寄一封通知給原寄件人（使用者寄的就寄給 WATCHDOG_TO），同一個寄件人同一輪併成一封；預設 1，0 = 不寄
                   （以前叫滿就默默放著，寄件人以為對方在做；這正是「球掉了沒人知道」）
  ROUTES_STALE_HOURS  路由表檔案超過幾小時沒更新就算「可能過期」，/health 會標出來、看門狗也寄一封，預設 48；0 = 不查
                   （2026-12：最後一哩 12/03 停了沒人發現，轉送站堆到 434 封；伺服器的路由表停在 11/29，新開的串收不到信）

收信資格（0.3.0）：路由表上 label 是 unnamed 開頭又沒訂專案（projects 空）的串、或那一列寫了 "archived": true 的串，不看它的收件匣；
收件串從路由表拿掉（找不到）時，佇列裡還沒送達的信直接拿掉，不再交。

挑信規則（同 wake/inbox_wait.py 的 action 模式）：使用者寄的、要動手（needs_action）、徵求意見
（you_owe_opinion／ask_opinion）、被撤回要停手（closed.kind=recall）、要求查收（receipt_requested，1.2.0；
無頭身分只要求查收、沒要動手的不叫）。排進佇列後收件人自己已讀或信被結案，
還沒交出去的就從佇列拿掉。
叫過的信（seen.json 記「標籤:信編號」和上次排進或送達的時間）還留在收件匣，就從最後一哩回報送達起隔 REPING_SECONDS 再叫一次，
最多 MAX_PINGS 次（pings.json 記叫了幾次，第 2 次起 key 後面加 #2、#3；Codex 身分只起一次線）；叫滿還沒人處理就歸到
「暫時還沒解決」（stalled.json），不再叫、通知寄件人一次；收件人處理掉（不在收件匣了）就從那裡拿掉。
Claude 串的信先等 GRACE_SECONDS（pending.json 記第一次看到的時間），寬限期內被收件串處理掉（不在收件匣了）就不排。

HTTP（只給內網，不要對外開；路徑前面可以多一層反向代理的前綴，只看最後一段）
  GET  /wait?max_wait=50    長輪詢：有信就回一批，最多等 max_wait 秒（上限 50）回空批
  GET  /wait?...&limit=3   （1.3.0）最多交幾封；沒拿到的留在佇列、不算交過
  GET  /wait?...&peek=1    只報到、不領信（手上的還沒做完，讓看門狗知道這條線還活著）
  POST /extend {"keys":[...],"seconds":N}  （1.3.0）這幾封的租約改成從現在起 N 秒（最多 6 小時）：還在做就延長，做不完就設短一點讓它晚點再交
  POST /ack  {"keys":[...]} 最後一哩回報已送達，從佇列移除
  GET  /stalled             「暫時還沒解決」的信：標籤、信編號、主旨、寄件人、叫了幾次、歸進來的時間（要權杖）
  GET  /health              不用權杖：只回 ok、版號、佇列長度、寬限期裡等著的封數、暫時還沒解決的封數、上次輪詢時間；
                            帶權杖才多回標籤、租出去的數量、設定與上次錯誤的類別；都不含信件內容
  權杖只收 Authorization: Bearer …（1.0.0 起不再收網址上的 ?token=）
"""
from __future__ import annotations

import datetime as dt
import hmac
import json
import math
import os
import queue
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAX_BODY = 1 << 20  # POST 內容上限 1MB
STAMP_QUEUE_MAX = 1000  # 等著蓋「已投遞」章的信最多排幾封（圓桌卡住時不無限堆積）

try:
    import httpx
except ImportError:  # 本機沒裝也能跑
    httpx = None

VERSION = "1.3.2"
MAX_WAIT = 50.0  # 長輪詢最多等幾秒
TEXT_LIMIT = 4000  # 交出去的本文最多幾字
SEEN_KEEP = 30 * 86400  # 排過的紀錄留幾秒
EXTEND_MAX = 6 * 3600.0  # /extend 一次最多延幾秒


def now_str(ts: float | None = None) -> str:
    return dt.datetime.fromtimestamp(time.time() if ts is None else ts).strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str) -> None:
    print(f"[{now_str()}] {msg}", flush=True)


def err_text(e: BaseException, limit: int = 120) -> str:
    """例外的一行說明，給日誌用：類別名加前幾個字的錯誤文字（換行壓掉），沒文字就只有類別名。"""
    text = " ".join(str(e).split())[:limit]
    return f"{type(e).__name__}：{text}" if text else type(e).__name__


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.url = (env.get("RT_URL") or "").strip()
        self.token = (env.get("RT_TOKEN") or "").strip()
        self.relay_token = (env.get("RELAY_TOKEN") or "").strip()
        self.poll = float(env.get("POLL_SECONDS") or 30)
        self.routes = Path(env.get("ROUTES_FILE") or "./data/ui/session-routes.json")
        self.data = Path(env.get("RELAY_DATA") or "./data/relay")
        self.bind = env.get("RELAY_BIND") or "127.0.0.1"
        self.port = int(env.get("RELAY_PORT") or 8891)
        self.max_per_hour = int(env.get("MAX_PER_HOUR") or 3)
        self.lease = float(env.get("LEASE_SECONDS") or 300)
        self.grace = float(env.get("GRACE_SECONDS") or 600)  # Claude 串的寬限期；0 = 不等
        self.max_pings = int(env.get("MAX_PINGS") or 3)  # 路由表上 Claude 串的每封信最多叫幾次；Codex 身分固定 1
        self.reping = float(env.get("REPING_SECONDS") or 600)  # 叫過之後隔多久再叫（從回報送達算起）
        self.max_attempts = int(env.get("MAX_ATTEMPTS") or 10)  # 同一個 key 最多交幾次（0.3.0）
        self.watchdog = float(env.get("WATCHDOG_SECONDS") or 900) if env.get("WATCHDOG_SECONDS") != "0" else 0.0
        self.watchdog_repeat = float(env.get("WATCHDOG_REPEAT_SECONDS") or 21600)
        self.watchdog_to = (env.get("WATCHDOG_TO") or "user").strip()
        self.stamp = (env.get("DELIVERY_STAMP") or "1").strip() != "0"
        # 1.3.0：信叫滿還沒人接（歸到「暫時還沒解決」）時，通知寄件人「球掉了」；0 = 跟以前一樣默默放著
        self.dropped_notify = env.get("DROPPED_NOTIFY", "1") != "0"
        self.routes_stale = float(env.get("ROUTES_STALE_HOURS") or 48) if env.get("ROUTES_STALE_HOURS") != "0" else 0.0
        # 0.6.0：名字這些字開頭的身分視為「無頭身分」（is_codex=True）：不等寬限期、只叫一次，交給金魚審查員
        self.headless = tuple(x.strip().lower() for x in (env.get("HEADLESS_PREFIXES") or "codex,gemini").split(",")
                              if x.strip())
        self.extra: dict[str, str] = {}  # 身分名 -> 權杖（不印、不寫檔）
        for k, v in env.items():
            if k.startswith("RT_TOKEN_") and (v or "").strip():
                self.extra[k[len("RT_TOKEN_"):].lower().replace("_", "-")] = v.strip()
        for part in (env.get("RT_EXTRA_TOKENS") or "").replace(";", ",").split(","):
            name, _, tok = part.strip().partition("=")
            if name.strip() and tok.strip():
                self.extra[name.strip().lower()] = tok.strip()

    def problems(self) -> list[str]:
        out = []
        if not self.url:
            out.append("沒設 RT_URL（圓桌 MCP 網址）")
        if not self.token and not self.extra:
            out.append("沒設 RT_TOKEN（也沒有 RT_TOKEN_<名字>），不知道用誰的身分收信")
        if not self.relay_token:
            out.append("沒設 RELAY_TOKEN（最後一哩連進來要帶的權杖）")
        if self.poll < 5:
            out.append("POLL_SECONDS 太小（至少 5 秒），不要把圓桌打爆")
        if self.grace < 0:
            out.append("GRACE_SECONDS 不能是負的（0 = 不等）")
        if self.max_pings < 1:
            out.append("MAX_PINGS 至少 1（每封信至少叫一次）")
        if self.reping < 60:
            out.append("REPING_SECONDS 至少 60 秒（叫過之後隔多久再叫），不要連環叫")
        if self.watchdog < 0 or self.routes_stale < 0:
            out.append("WATCHDOG_SECONDS、ROUTES_STALE_HOURS 不能是負的（0 = 關掉）")
        if self.watchdog_repeat < 600:
            out.append("WATCHDOG_REPEAT_SECONDS 至少 600 秒，警報不要連環寄")
        return out

    def alert_token(self) -> str:
        """看門狗寄警報用哪把權杖：有 RT_TOKEN 用它，沒有就用另外身分裡排第一的。"""
        return self.token or (self.extra[sorted(self.extra)[0]] if self.extra else "")


# ---------- 連圓桌 ----------
_client = None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # MCP 權杖只送設定的端點；與 httpx 預設一樣拒絕轉址。


def rpc(url: str, tok: str, name: str, args: dict, timeout: float = 20.0) -> list:
    """呼叫圓桌 MCP 的 tools/call（無狀態模式，不用 initialize）；回傳工具回的 list。"""
    global _client
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    headers = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream", "X-RT-Digest": "0"}  # 轉送站不要發布站摘要
    if httpx is not None:
        if _client is None:
            _client = httpx.Client(timeout=timeout)
        r = _client.post(url, json=body, headers=headers)
        r.raise_for_status()
        raw = r.text
    else:
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers=headers)
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", errors="replace")
    return parse_result(raw)


def sse_lines(raw: str) -> list:
    """無狀態模式可能回純 JSON，也可能回 SSE（data: {...}）。只認 SSE 規定的三種換行：splitlines() 還會在
    U+2028、U+0085 這類字元斷行，信裡只要有一個，整個收件匣就讀不出來。"""
    return [ln[5:].strip() for ln in re.split(r"\r\n|\r|\n", raw) if ln.startswith("data:")] or [raw]


def parse_result(raw: str) -> list:
    lines = sse_lines(raw)
    out = []
    ok_seen = False
    for ln in lines:
        try:
            obj = json.loads(ln)
            res = obj.get("result") or {}
        except (ValueError, AttributeError):
            continue
        if obj.get("error"):
            err = obj["error"]
            msg = err.get("message") if isinstance(err, dict) else err
            raise RuntimeError(f"圓桌回錯誤：{str(msg)[:200]}")
        if "result" in obj:
            ok_seen = True
        if res.get("isError"):
            text = "；".join((c.get("text") or "")[:200] for c in res.get("content") or [] if isinstance(c, dict))
            raise RuntimeError(f"圓桌回錯誤：{text or '（沒說明）'}")
        for c in res.get("content") or []:
            try:
                v = json.loads(c.get("text") or "")
            except (ValueError, AttributeError):
                continue
            out.extend(v if isinstance(v, list) else [v])
    if not ok_seen:
        raise RuntimeError("圓桌回應裡找不到合法結果")
    return [m for m in out if isinstance(m, dict) and m.get("id")]


def call_inbox(url: str, tok: str, session: str, projects: str) -> list:
    return rpc(url, tok, "inbox", {"session": session, "projects": projects})


# ---------- 路由表 ----------
def load_routes(path: Path) -> dict:
    """路由表裡真正的串：鍵是對話串編號，值有 label；底線開頭的鍵（說明、測試）跳過。"""
    data = json.loads(path.read_text(encoding="utf-8-sig"))  # Windows 記事本存的檔開頭有 BOM
    if not isinstance(data, dict):
        raise ValueError("路由表最外層要是物件")
    out = {}
    for k, v in data.items():
        if k.startswith("_") or not isinstance(v, dict) or not v.get("label"):
            continue
        # 型別整理成可用的樣子，不跳過（跳過那串排隊的信會被丟掉）也不讓整輪出錯：
        # projects 寫成字串當一個專案、清單裡不是文字的轉成文字、其他型別當沒訂
        projs = v.get("projects")
        if isinstance(projs, str):
            projs = [projs] if projs.strip() else []
        elif isinstance(projs, list):
            projs = [p if isinstance(p, str) else str(p) for p in projs if p not in (None, "")]
        else:
            projs = []
        out[k] = dict(v, label=str(v["label"]), projects=projs)
    return out


def projects_of(routes: dict, mine: dict) -> str:
    """同 wake/inbox_wait.py：本串訂閱的專案；領航員（*）再排除別串訂閱的。"""
    projs = list(mine.get("projects") or [])
    if "*" in projs:
        others = sorted({p for e in routes.values() if e.get("label") != mine.get("label") for p in (e.get("projects") or []) if p != "*"})
        projs += ["-" + p for p in others]
    return ",".join(projs)


def eligible(ent: dict) -> bool:
    """路由表這一列算不算收信資格（0.3.0）：寫了 archived、或 unnamed 開頭又沒訂專案的，不算。
    0.4.0：unnamed 沒專案的串，路由表那一行寫了 wake（例如 wake: 2026-11-22）就算；archived 永遠優先。"""
    if ent.get("archived"):
        return False
    if ent.get("wake"):
        return True
    return not (str(ent.get("label") or "").startswith("unnamed") and not ent.get("projects"))


def targets(cfg: Config, skip_routes: bool = False) -> list[dict]:
    """這一輪要看哪些收件匣：路由表每一串（帶 session=串名）＋另外給權杖的身分（整個收件匣）。
    skip_routes：路由表讀不到時只看另外給權杖的身分（它們不靠路由表，不該跟著停擺）。"""
    out = []
    if cfg.token and not skip_routes:
        routes = load_routes(cfg.routes)  # 每輪重讀，路由表改了下一輪就生效
        rows = {}
        for sid, ent in routes.items():
            if not eligible(ent):
                continue  # 0.3.0：unnamed 沒專案、已封存的串不算收信資格
            first = rows.setdefault(ent["label"], (sid, dict(ent, projects=[])))[1]
            # 同一個串名登記了兩列：併成一個收件匣、專案合起來看，不然兩列會互刪對方排的信
            first["projects"] += [p for p in ent["projects"] if p not in first["projects"]]
        for sid, ent in rows.values():
            out.append({"label": ent["label"], "session": sid, "token": cfg.token,
                        "inbox_session": ent["label"], "projects": projects_of(routes, ent), "is_codex": False})
    for name, tok in sorted(cfg.extra.items()):
        out.append({"label": name, "session": "", "token": tok, "inbox_session": "", "projects": "",
                    "is_codex": name.lower().startswith(cfg.headless)})
    return out


# ---------- 挑信 ----------
RECEIPT_REASON = "要求查收，讀完要簽收"


def reason_of(m: dict, receipt: bool = True) -> str:
    """值得叫醒就回原因（白話），不值得回空字串。receipt=False 不算「要求查收」（看有沒有查收以外的原因）。"""
    closed = m.get("closed") or {}
    rs = []
    if isinstance(closed, dict) and closed.get("kind") == "recall":
        rs.append("寄件人撤回，照它做的請停手")
    if m.get("you_owe_opinion") or m.get("ask_opinion"):
        rs.append("徵求意見，要回覆")
    if m.get("needs_action"):
        rs.append("要動手")
    if m.get("from") == "user" and not rs:
        rs.append("使用者寄的")
    if receipt and m.get("receipt_requested"):
        rs.append(RECEIPT_REASON)
    return "、".join(rs)


def who(m: dict) -> str:
    if m.get("from") == "user":
        return "使用者"
    return f'{m.get("from")}:{m["from_session"]}' if m.get("from_session") else str(m.get("from"))


def created_ts(m: dict) -> float | None:
    """信上的寄出時間（圓桌給的 ISO 字串，例 2026-10-21T20:54:09+08:00）換成秒；沒有、看不懂或沒帶時區就回 None。"""
    try:
        d = dt.datetime.fromisoformat(str(m.get("created") or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return d.timestamp() if d.tzinfo is not None else None


_THREAD_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def addressed_thread(t: dict, m: dict) -> tuple[str, str]:
    """0.4.1：整個收件匣的身分（例 codex-xxx）收到指定串的信（to 寫 codex-xxx:<串號>），把串號帶出來。
    回 (串號, 退信原因)：沒指定串號回 ("", "")，維持舊行為；指定了但格式不對回 ("", 原因)，明確退信、不當成功。
    路由表那種逐串收信的目標本來就有串號，不動。"""
    if t["session"]:
        return t["session"], ""
    to = m.get("to") or []
    if isinstance(to, str):
        to = [x.strip() for x in to.split(",")]
    subs = []
    for a in to:
        name, _, sub = str(a).partition(":")
        if name == t["label"] and sub.strip():
            subs.append(sub.strip().lower())
    if not subs:
        return "", ""
    bad = [x for x in subs if not _THREAD_RE.match(x)]
    if bad:
        return "", f"指定的串號 {bad[0][:40]} 不是有效的串編號，退信，不另起新串"
    if len(set(subs)) > 1:
        return "", "同一封信指定了好幾個串號，退信，請分開寄"
    return subs[0], ""


def base_key(label: str, mid: str, recall: bool) -> str:
    """叫醒紀錄用的鍵。撤回通知另外算一件：原信叫過了，撤回時還是要再叫一次請他停手。"""
    return f"{label}:{mid}" + ("!recall" if recall else "")


def key_of(label: str, m: dict) -> str:
    closed = m.get("closed")
    return base_key(label, m["id"], isinstance(closed, dict) and closed.get("kind") == "recall")


def item_key(it: dict) -> str:
    return base_key(it["label"], it["id"], bool(it.get("recall")))


def make_item(t: dict, m: dict, reason: str, now: float, ping: int = 1, pings_max: int = 1) -> dict:
    closed = m.get("closed") or {}
    base = key_of(t["label"], m)
    session, bounce = addressed_thread(t, m)
    return {"key": base if ping <= 1 else f"{base}#{ping}", "label": t["label"], "session": session, "id": m["id"],
            "bounce": bounce,
            "subject": (m.get("subject") or "")[:200], "from": who(m), "from_raw": m.get("from") or "",
            "from_session": m.get("from_session") or "", "is_codex": bool(t["is_codex"]), "reason": reason,
            "needs_action": bool(m.get("needs_action")),
            "ask_opinion": bool(m.get("you_owe_opinion") or m.get("ask_opinion")),
            "recall": isinstance(closed, dict) and closed.get("kind") == "recall",
            "project": m.get("project") or "", "ref": m.get("ref") or "", "reply_to": m.get("reply_to") or "",
            "attachments": [a.get("id") if isinstance(a, dict) else a for a in (m.get("attachments") or [])],
            "text": (m.get("text") or "")[:TEXT_LIMIT], "created": str(m.get("created") or ""),
            "receipt": bool(m.get("receipt_requested")),  # 1.2.0：送達後要替收件串蓋「已投遞」章
            "inbox_session": t.get("inbox_session") or "",  # 收信時帶的串名（路由表那種逐串收信才有）
            "ping": ping, "pings_max": pings_max,  # 第幾次叫、這封最多叫幾次
            "queued_at": now, "attempts": 0, "lease_until": 0.0}


# ---------- 佇列 ----------
class Relay:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.stop = threading.Event()
        self.seen: dict[str, float] = {}
        self.queue: list[dict] = []
        self.wakes: dict[str, list[float]] = {}
        self.pending: dict[str, float] = {}  # 寬限期裡等著的信：標籤:信編號 -> 第一次看到的時間
        self.pings: dict[str, int] = {}  # 叫了幾次：標籤:信編號 -> 次數
        self.stalled: dict[str, dict] = {}  # 暫時還沒解決：標籤:信編號 -> 標籤、信編號、主旨、寄件人、叫了幾次、時間
        self.last_poll = 0.0
        self.last_error = ""
        self.polls = 0
        # 看門狗（0.5.0）：最後一次有最後一哩來 /wait 或 /ack 的時間；各種警報上次寄出、上次嘗試的時間；寄失敗的原因
        self.last_consumer = 0.0
        # 各種分流的最後一哩（/wait 的 only、labels）各自上次來的時間：一條活著不代表另一條也活著
        self.consumers: dict[str, dict] = {}
        self.alerts: dict[str, float] = {}
        self.alert_tries: dict[str, float] = {}
        self.alert_error = ""
        self.started = time.time()
        self.load()

    # 狀態檔
    def _read(self, name: str, default):
        try:
            return json.loads((self.cfg.data / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default

    def load(self) -> None:
        def num(v) -> bool:
            return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

        def nums(name: str) -> dict:  # 壞掉的那幾筆丟掉就好，不讓整個轉送站起不來
            d = self._read(name, {})
            return {k: v for k, v in d.items() if num(v)} if isinstance(d, dict) else {}

        self.seen = {k: float(v) for k, v in nums("seen.json").items()}
        q = self._read("queue.json", [])
        self.queue = [dict(it, attempts=int(it["attempts"]) if num(it.get("attempts")) else 0,
                           lease_until=float(it["lease_until"]) if num(it.get("lease_until")) else 0.0,
                           queued_at=float(it["queued_at"]) if num(it.get("queued_at")) else 0.0)
                      for it in q if isinstance(it, dict) and all(isinstance(it.get(k), str) and it[k] for k in ("key", "label", "id"))
                      ] if isinstance(q, list) else []
        w = self._read("wakes.json", {})
        self.wakes = ({k: [float(x) for x in v if num(x)] for k, v in w.items() if isinstance(v, list)}
                      if isinstance(w, dict) else {})
        self.pending = {k: float(v) for k, v in nums("pending.json").items()}
        self.pings = {k: int(v) for k, v in nums("pings.json").items()}
        sd = self._read("stalled.json", {})
        self.stalled = ({k: {**v, **{f: v[f] if num(v.get(f)) else 0.0 for f in ("stalled_at", "last_queued") if f in v}}
                         for k, v in sd.items() if isinstance(v, dict) and v.get("label") and v.get("id")}
                        if isinstance(sd, dict) else {})
        wd = self._read("watchdog.json", {})
        wd = wd if isinstance(wd, dict) else {}
        try:
            self.last_consumer = float(wd.get("last_consumer") or 0)
            al = wd.get("alerts") or {}
            self.alerts = {str(k): float(v) for k, v in al.items()} if isinstance(al, dict) else {}
            cs = wd.get("consumers") or {}
            self.consumers = ({str(k): {"t": float(v["t"]), "only": str(v.get("only") or ""),
                                        "labels": [str(x) for x in v.get("labels") or []]}
                               for k, v in cs.items() if isinstance(v, dict) and "t" in v}
                              if isinstance(cs, dict) else {})
        except (TypeError, ValueError, KeyError):
            self.last_consumer, self.alerts, self.consumers = 0.0, {}, {}

    def _write(self, name: str, obj) -> None:
        self.cfg.data.mkdir(parents=True, exist_ok=True)
        tmp = self.cfg.data / (name + ".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=0), encoding="utf-8")
        os.replace(tmp, self.cfg.data / name)

    def _save_locked(self) -> None:
        self._write("seen.json", self.seen)
        self._write("queue.json", self.queue)
        self._write("wakes.json", self.wakes)
        self._write("pending.json", self.pending)
        self._write("pings.json", self.pings)
        self._write("stalled.json", self.stalled)
        self._write("watchdog.json", {"last_consumer": self.last_consumer, "alerts": self.alerts,
                                      "consumers": self.consumers})

    def save(self) -> None:
        with self.lock:
            self._save_locked()

    # 看圓桌
    def poll_once(self, now: float | None = None) -> int:
        """看一輪所有收件匣，回新排進佇列的封數。單一收件匣出錯只記錄，不影響別的。"""
        now = time.time() if now is None else now
        routes_err = ""
        try:
            ts = targets(self.cfg)
        except (OSError, ValueError) as e:
            # 路由表壞了／正在改寫：路由表上的串這輪先不看（它們排著的信也不動），另外給權杖的身分照看
            routes_err = f"讀不到路由表：{type(e).__name__}"
            ts = targets(self.cfg, skip_routes=True)
        queued, errors, details = 0, [routes_err] if routes_err else [], []
        for t in ts:
            try:
                msgs = call_inbox(self.cfg.url, t["token"], t["inbox_session"], t["projects"])
            except Exception as e:  # 連不上、權杖錯、回錯誤：這一串跳過
                errors.append(f'{t["label"]}：{type(e).__name__}')  # /health 只記類別
                details.append(f'{t["label"]}：{err_text(e)}')  # 日誌連錯誤文字一起記
                continue
            queued += self._absorb(t, msgs, now)
        with self.lock:
            self.last_poll, self.polls = now, self.polls + 1
            self.last_error = "；".join(errors)
            labels = {t["label"] for t in ts}
            if routes_err:  # 路由表讀不到：不知道哪些串還在，什麼都不清
                labels |= {it["label"] for it in self.queue} | {k.split(":", 1)[0] for k in
                                                                 (*self.pending, *self.pings, *self.stalled)}
            lost = [it for it in self.queue if it["label"] not in labels]  # 0.3.0：收件串找不到了，不再交
            self.queue = [it for it in self.queue if it["label"] in labels]
            self.pending = {k: v for k, v in self.pending.items() if k.split(":", 1)[0] in labels}
            self.pings = {k: v for k, v in self.pings.items() if k.split(":", 1)[0] in labels}
            self.stalled = {k: v for k, v in self.stalled.items() if k.split(":", 1)[0] in labels}
            self._prune_locked(now)
            self._save_locked()
            if queued:
                self.cond.notify_all()
        for it in lost:
            log(f'{it["label"]}：收件串不在路由表或沒有收信資格，信 {it["id"][:8]} 從佇列拿掉，不再交')
        if details:  # 只有路由表讀不到（剛裝好還沒放）時不記：開頭那行說過了，/health 也看得到，不必每 30 秒空寫一行
            log("這輪有收件匣看不到：" + "；".join(details))
        return queued

    def _absorb(self, t: dict, msgs: list, now: float) -> int:
        label = t["label"]
        grace = 0.0 if t["is_codex"] else self.cfg.grace  # Codex 身分不等；Claude 串先等寬限期，讓它自己的等信器先醒
        pings_max = 1 if t["is_codex"] else self.cfg.max_pings  # Codex 的信只起一次線（再叫就是再花一次錢）；Claude 串最多叫 MAX_PINGS 次
        with self.lock:
            # 收件人自己已經讀掉或信被結案（不在收件匣了）：還沒交出去的不用叫醒
            head = label + ":"
            current = {key_of(label, m) for m in msgs}
            # 交過但沒收到送達回報、租約也過了的，也拿掉：不然信明明處理掉了，還會每個租約週期再叫一次
            gone = [it for it in self.queue if it["label"] == label and item_key(it) not in current
                    and (not it["attempts"] or it.get("lease_until", 0) <= now)]
            for it in gone:
                self.queue.remove(it)
            # 寬限期裡等著的，收件串自己處理掉了（不在收件匣了）：不排、忘掉
            handled = [k for k in self.pending if k.startswith(head) and k not in current]
            for k in handled:
                del self.pending[k]
            # 叫過的信處理掉了：叫醒次數忘掉；歸在「暫時還沒解決」的也拿掉（有人接了）
            # 「叫過了」也忘掉：同一封信之後又出現（取消撤回、逾期重列），是真的又有事，要再叫
            for d in (self.pings, self.seen):
                for k in [k for k in d if k.startswith(head) and k not in current]:
                    del d[k]
            resolved = [k for k in self.stalled if k.startswith(head) and k not in current]
            for k in resolved:
                del self.stalled[k]
            outstanding = {item_key(it) for it in self.queue if it["label"] == label}  # 上一次叫醒還在交（最後一哩沒回報送達）
            budget = self.cfg.max_per_hour - sum(1 for x in self.wakes.get(label, []) if now - x < 3600)
            n, again, held, entered, gave_up = 0, 0, 0, [], []
            bounced = []
            for m in msgs:
                key = key_of(label, m)
                reason = reason_of(m)
                if not reason or (t["is_codex"] and not reason_of(m, receipt=False)):
                    # 不記 seen：之後變成要動手（例如被撤回）還排得到。
                    # 無頭身分（金魚審查員）只要求查收、沒要動手的信不叫：起一條線只為了讀一封信不划算，也不該被當成送審
                    continue
                od = m.get("overdue")
                if (m.get("read") and isinstance(od, dict) and od.get("escalated") and not m.get("you_owe_opinion")
                        and not (isinstance(m.get("closed"), dict) and m["closed"].get("kind") == "recall")):
                    continue  # 1.3.0：讀過、逾期、伺服器已經照升級鏈通知過的，不再叫醒（燒額度）；沒升級過的照叫，叫滿寄「球掉了」
                ping = 1
                if key in self.stalled:
                    continue  # 已經放棄的信：seen 過期被清掉也不要當新信重叫
                if key in self.seen:
                    # 叫過了、信還在收件匣（收件人沒處理）：從回報送達起隔 REPING_SECONDS 再叫，最多 pings_max 次；叫滿就歸到「暫時還沒解決」
                    if key in self.stalled or key in outstanding or now - self.seen[key] < self.cfg.reping:
                        continue
                    done = self.pings.get(key, 1)
                    if done >= pings_max:
                        self.stalled[key] = {"label": label, "id": m["id"], "subject": (m.get("subject") or "")[:200],
                                             "from": who(m), "pings": done, "last_queued": self.seen[key],
                                             "stalled_at": now, "created": str(m.get("created") or ""),
                                             "from_raw": m.get("from") or "", "from_session": m.get("from_session") or "",
                                             "notified": False}
                        gave_up.append((m["id"], done))
                        continue
                    ping = done + 1
                elif grace > 0:
                    sent, first = created_ts(m), self.pending.get(key)
                    # 從信上的寄出時間算；看不懂或在未來就從第一次看到算
                    since = sent if sent is not None and sent <= now else (now if first is None else first)
                    if now - since < grace:
                        if first is None:
                            self.pending[key] = now
                            entered.append(m["id"])
                        continue  # 還在寬限期：留在圓桌，收件串自己醒來處理就不用叫醒
                if m.get("from") != "user":  # 串名是寄件人自填的，不能拿來豁免名額。
                    if budget <= 0:
                        held += 1  # 留在圓桌，下一小時再排
                        continue
                    budget -= 1
                    self.wakes.setdefault(label, []).append(now)
                self.seen[key] = now
                self.pings[key] = ping
                self.pending.pop(key, None)
                item = make_item(t, m, reason, now, ping, pings_max)
                self.queue.append(item)
                if item["bounce"]:
                    bounced.append((m["id"], item["bounce"]))
                if ping > 1:
                    again += 1
                else:
                    n += 1
        for mid, why in bounced:
            log(f'{label}：信 {mid[:8]} 退信：{why}')
        for it in gone:
            log(f'{label}：信 {it["id"][:8]} 已被讀掉或結案，從佇列拿掉')
        for k in handled:
            log(f'{label}：信 {k[len(label) + 1:][:8]} 寬限期內已被處理，不用叫醒')
        for k in resolved:
            log(f'{label}：信 {k[len(label) + 1:][:8]} 有人處理了，從「暫時還沒解決」拿掉')
        for mid in entered:
            log(f'{label}：信 {mid[:8]} 進寬限期，{grace:g} 秒內沒人處理才排')
        for mid, done in gave_up:
            log(f'{label}：信 {mid[:8]} 叫了 {done} 次都沒人處理，歸到「暫時還沒解決」，不再叫')
        if n:
            log(f"{label}：排進 {n} 封")
        if again:
            log(f"{label}：再叫 {again} 封（叫過 {self.cfg.reping:g} 秒還沒人處理）")
        if held:
            log(f"{label}：這一小時已排滿 {self.cfg.max_per_hour} 封 AI 的信，還有 {held} 封留到下次")
        return n + again

    def _prune_locked(self, now: float) -> None:
        self.seen = {k: v for k, v in self.seen.items() if now - v < SEEN_KEEP}
        self.wakes = {k: [x for x in v if now - x < 86400] for k, v in self.wakes.items()}
        self.wakes = {k: v for k, v in self.wakes.items() if v}
        self.pending = {k: v for k, v in self.pending.items() if now - v < SEEN_KEEP}
        self.pings = {k: v for k, v in self.pings.items() if k in self.seen}
        # stalled 不看年紀：信還在收件匣就留著（處理掉、收件串不見了才拿掉），不然滿 30 天又會當成新信重叫一輪

    # 交給最後一哩
    @staticmethod
    def _wanted(it: dict, want: dict | None) -> bool:
        """0.6.0：/wait 分流。want={"only": "headless"|"claude"|"", "labels": set()}；None 或空 = 全部都要。
        headless＝無頭身分（is_codex，Codex、Gemini 等）；舊寫法 codex 視同 headless。"""
        if not want:
            return True
        only = want.get("only") or ""
        if only in ("headless", "codex") and not it.get("is_codex"):
            return False
        if only == "claude" and it.get("is_codex"):
            return False
        labels = want.get("labels")
        return not labels or it.get("label") in labels

    def _deliverable_locked(self, now: float, want: dict | None = None) -> list[dict]:
        return [it for it in self.queue if it.get("lease_until", 0) <= now and self._wanted(it, want)]

    @staticmethod
    def _public(it: dict) -> dict:
        out = {k: v for k, v in it.items() if k not in ("lease_until", "inbox_session")}  # inbox_session 只給轉送站蓋章用
        out["queued_at"] = now_str(it["queued_at"])
        return out

    def take(self, now: float | None = None, want: dict | None = None, limit: int = 0) -> list[dict]:
        """拿走現在能交的，記成租出去（LEASE_SECONDS 內沒 ack 會再交一次）。want 見 _wanted。
        limit>0（1.3.0）：最多交這幾封，其他留在佇列不算交過（叫醒員一次只做幾封，沒拿的不該被算成「交了沒送達」）。"""
        now = time.time() if now is None else now
        gave_up = []
        with self.lock:
            items = self._deliverable_locked(now, want)
            for it in [it for it in items if it.get("attempts", 0) >= self.cfg.max_attempts]:
                # 0.3.0：交滿 MAX_ATTEMPTS 次還沒回報送達，不再交，歸到「暫時還沒解決」
                items.remove(it)
                self.queue.remove(it)
                base = item_key(it)
                self.stalled[base] = {"label": it["label"], "id": it["id"], "subject": it.get("subject", ""),
                                      "from": it.get("from", ""), "pings": it.get("ping", 1),
                                      "attempts": it.get("attempts", 0), "last_queued": it.get("queued_at", now),
                                      "stalled_at": now, "created": it.get("created", ""), "why": "交太多次沒送達",
                                      "from_raw": it.get("from_raw", ""), "from_session": it.get("from_session", ""),
                                      "notified": False}
                gave_up.append(it)
            if limit > 0:
                items = items[:limit]
            for it in items:
                it["lease_until"] = now + self.cfg.lease
                it["attempts"] = it.get("attempts", 0) + 1
                it["delivered_at"] = now
            if items or gave_up:
                self._save_locked()
            out = [self._public(it) for it in items]
        for it in gave_up:
            log(f'{it["label"]}：信 {it["id"][:8]} 交了 {it.get("attempts")} 次都沒回報送達，歸到「暫時還沒解決」，不再交')
        return out

    def touch_consumer(self, now: float | None = None, want: dict | None = None) -> None:
        """最後一哩來過（/wait 或 /ack）：記時間給看門狗。只改記憶體，下次存檔一起寫，不為這個多寫一次檔。
        want 是 /wait 的分流條件：各條分流分開記，看門狗才看得出「Codex 那條斷了、Claude 那條還活著」。"""
        now = time.time() if now is None else now
        with self.lock:
            self.last_consumer = now
            if want is not None or self.consumers:
                w = want or {}
                labels = sorted(w.get("labels") or [])
                key = f'{w.get("only") or ""}|{",".join(labels)}'
                self.consumers[key] = {"t": now, "only": w.get("only") or "", "labels": labels}
                if len(self.consumers) > 50:  # 只留最近 50 種分流
                    for k in sorted(self.consumers, key=lambda k: self.consumers[k]["t"])[:-50]:
                        del self.consumers[k]

    def _item_last_consumer(self, it: dict) -> float:
        """能領這封信的那幾條最後一哩，最近一次來的時間。沒分開記過（舊狀態、只有 /ack）就用全域時間。"""
        if not self.consumers:
            return self.last_consumer
        ts = [c["t"] for c in self.consumers.values()
              if self._wanted(it, {"only": c["only"], "labels": set(c["labels"])})]
        return max(ts, default=0.0)

    def wait(self, max_wait: float, want: dict | None = None, limit: int = 0) -> list[dict]:
        """長輪詢：有能交的就立刻回，不然最多等 max_wait 秒。want 只領某些信（見 _wanted）。"""
        self.touch_consumer(want=want or {})
        deadline = time.time() + max(0.0, min(max_wait, MAX_WAIT))
        with self.cond:
            while not self.stop.is_set():
                now = time.time()
                if self._deliverable_locked(now, want) or now >= deadline:
                    break
                nxt = min((it["lease_until"] for it in self.queue  # 租約到期也要醒；別人的信不算，免得空轉
                           if it.get("lease_until", 0) > now and self._wanted(it, want)), default=None)
                timeout = deadline - now if nxt is None else max(0.05, min(deadline - now, nxt - now))
                self.cond.wait(timeout)
        return self.take(want=want, limit=limit)

    def extend(self, keys, seconds: float, now: float | None = None) -> int:
        """1.3.0：最後一哩說「這幾封我還在做」或「做不完，過一陣子再交」：把租約改成從現在起 seconds 秒（0～EXTEND_MAX）。
        租約內不會交給別人、也不會再叫（再叫要等信離開佇列），所以叫醒員可以先拿著慢慢做、做完才 ack。"""
        now = time.time() if now is None else now
        keys = {str(k) for k in (keys or [])}
        secs = max(0.0, min(float(seconds), EXTEND_MAX))
        n = 0
        with self.lock:
            self.last_consumer = now
            for it in self.queue:
                if it["key"] in keys and it.get("lease_until", 0) > 0:
                    it["lease_until"] = now + secs
                    n += 1
            if n:
                self._save_locked()
        with self.cond:
            self.cond.notify_all()
        return n

    def ack(self, keys, now: float | None = None) -> int:
        """最後一哩回報送達：從佇列移除；這封的「上次叫」時間改成現在，再叫的間隔從送達算起。"""
        now = time.time() if now is None else now
        keys = {str(k) for k in (keys or [])}
        with self.lock:
            self.last_consumer = now
            before = len(self.queue)
            done = [it for it in self.queue if it["key"] in keys]
            self.queue = [it for it in self.queue if it["key"] not in keys]
            removed = before - len(self.queue)
            for it in done:
                base = item_key(it)
                if base in self.seen:
                    self.seen[base] = now
            if removed:
                self._save_locked()
        if removed:
            log(f"最後一哩回報送達 {removed} 封")
        stamp = [it for it in done if it.get("receipt")] if self.cfg.stamp else []
        if stamp:  # 連圓桌可能慢，不要卡住最後一哩的 /ack 回應：丟給一條固定的蓋章執行緒
            self._stamp_start()
            for it in stamp:
                try:
                    self.stamp_q.put_nowait(it)
                except queue.Full:
                    log(f'{it["label"]}：信 {it["id"][:8]} 蓋章排隊已滿，這封不蓋「已投遞」章')
        return removed

    def _stamp_start(self) -> None:
        with self.lock:
            if getattr(self, "stamp_q", None) is None:
                self.stamp_q = queue.Queue(maxsize=STAMP_QUEUE_MAX)
                threading.Thread(target=self._stamp_loop, daemon=True).start()

    def _stamp_loop(self) -> None:
        while True:
            it = self.stamp_q.get()
            try:
                self.stamp_delivered([it])
            except Exception as e:  # 壞資料也不能讓蓋章執行緒停掉
                log(f"蓋「已投遞」章出錯：{err_text(e)}")
            finally:
                self.stamp_q.task_done()

    def stamp_delivered(self, items: list) -> int:
        """1.2.0：要求查收的信送達了，用收件人的身分替那一串蓋「已投遞」章（不算已讀）。蓋不上只記日誌，不重試、不影響佇列。"""
        n = 0
        for it in items:
            if it.get("inbox_session"):  # 路由表逐串收信：用路由表那個身分、帶串名
                tok, session = self.cfg.token, it["inbox_session"]
            else:  # 另外給權杖的身分：整個收件匣；信指定某一串（codex-xxx:<串號>）就蓋在那一串
                tok, session = self.cfg.extra.get(it["label"], ""), it.get("session") or ""
            if it.get("bounce"):
                continue  # 退信的沒交到任何一串，不蓋
            if not tok:
                log(f'{it["label"]}：信 {it["id"][:8]} 找不到這個身分的權杖，不蓋「已投遞」章')
                continue
            try:
                rpc(self.cfg.url, tok, "message_mark_delivered", {"message_id": it["id"], "session": session})
                n += 1
            except Exception as e:
                log(f'{it["label"]}：信 {it["id"][:8]} 蓋「已投遞」章失敗：{err_text(e)}')
        if n:
            log(f"替 {n} 封要求查收的信蓋了「已投遞」章")
        return n

    # ---------- 看門狗（0.5.0） ----------
    def routes_age(self, now: float | None = None) -> float | None:
        """路由表檔案多久沒改（秒）；讀不到回 None。"""
        now = time.time() if now is None else now
        try:
            return max(0.0, now - self.cfg.routes.stat().st_mtime)
        except OSError:
            return None

    def consumer_idle(self, now: float | None = None) -> float:
        """最後一哩多久沒來（秒）。從沒來過就從轉送站啟動算起，剛開機不會立刻叫。"""
        now = time.time() if now is None else now
        return max(0.0, now - max(self.last_consumer, self.started))

    def watchdog_check(self, now: float | None = None) -> list[str]:
        """每輪輪詢後看一次：該寄的警報寄出去，回這次寄出的種類。只寄數量、標籤和時間，不寄信件內容。"""
        now = time.time() if now is None else now
        cfg, due = self.cfg, []
        with self.lock:
            base = self.started
            waiting = [it for it in self.queue if it.get("lease_until", 0) <= now]
            # 每封在等的信，看「能領它的那條最後一哩」多久沒來；最久的那封決定要不要叫
            starving = [it for it in waiting if now - max(self._item_last_consumer(it), base) >= cfg.watchdog]
            idle = max((now - max(self._item_last_consumer(it), base) for it in starving), default=self.consumer_idle(now))
            if cfg.watchdog and starving:
                waiting = starving
                labels = sorted({it["label"] for it in waiting})
                oldest = min(float(it.get("queued_at") or now) for it in waiting)
                due.append(("consumer", f"轉送站：{len(waiting)} 封信沒人領，最後一哩已經 {int(idle // 60)} 分鐘沒來",
                            f"佇列裡有 {len(waiting)} 封信在等最後一哩來領，最舊的排進來是 {now_str(oldest)}。\n"
                            f"最後一哩（收信那台電腦的等信器）上次來領是 "
                            f"{now_str(self.last_consumer) if self.last_consumer else '轉送站這次啟動後還沒來過'}。\n"
                            f"在等的收件串：{'、'.join(labels[:20])}{' 等' if len(labels) > 20 else ''}\n"
                            "請把收信那台電腦的等信器重新掛上；轉送站會照常排隊，掛回來就會補交。"))
            elif not starving:
                self.alerts.pop("consumer", None)  # 恢復了：下次再斷立刻能叫
            age = self.routes_age(now)
            if cfg.routes_stale and cfg.token and age is not None and age >= cfg.routes_stale * 3600:
                due.append(("routes", f"轉送站：路由表已經 {int(age // 3600)} 小時沒更新，新開的串可能收不到信",
                            f"轉送站讀的路由表（{cfg.routes.name}）上次更新是 {now_str(now - age)}。\n"
                            "新開的串如果沒寫進這份路由表，寄給它的信轉送站看不到、也不會叫醒它。\n"
                            "請確認這份跟收信那台電腦的路由表是同步的。"))
            elif age is not None:
                self.alerts.pop("routes", None)
            todo = []
            for kind, subject, body in due:
                last, tried = self.alerts.get(kind), self.alert_tries.get(kind)
                if (last is not None and now - last < cfg.watchdog_repeat) or (tried is not None and now - tried < 300):
                    continue  # 寄過的等重寄間隔；寄失敗的 5 分鐘後再試
                self.alert_tries[kind] = now
                todo.append((kind, subject, body))
        sent = []
        for kind, subject, body in todo:
            try:
                rpc(cfg.url, cfg.alert_token(), "message_send",
                    {"to": cfg.watchdog_to, "subject": subject, "body": body, "project": "relay"})
            except Exception as e:  # 寄不出去：記下來，/health 看得到，5 分鐘後再試
                with self.lock:
                    self.alert_error = f"{kind}：{type(e).__name__}"
                log(f"看門狗警報寄不出去（{kind}）：{err_text(e)}")
                continue
            with self.lock:
                self.alerts[kind] = now
                self.alert_error = ""
                self._save_locked()
            sent.append(kind)
            log(f"看門狗寄出警報：{subject}")
        return sent

    # ---------- 球掉了通知（1.3.0） ----------
    def dropped_target(self, v: dict) -> str:
        """通知寄給誰：原寄件人（有串名就寄回那一串）；使用者寄的或看不出寄件人就寄 WATCHDOG_TO。"""
        frm = str(v.get("from_raw") or "").strip()
        if not frm or frm == "user":
            return self.cfg.watchdog_to
        sess = str(v.get("from_session") or "").strip()
        return f"{frm}:{sess}" if sess and ":" not in frm else frm

    def dropped_check(self, now: float | None = None) -> int:
        """把剛歸到「暫時還沒解決」、還沒通知過的信，照寄件人分組各寄一封「球掉了」。回寄出幾封。
        舊版留下來、沒有 notified 欄位的不寄（升級時不要一次灌爆）。寄失敗的下一輪再試；改寄 WATCHDOG_TO 也失敗就留著。
        不用 reply_to 原信：轉送站的身分可能就是原收件人，回原信會被當成「已經回了」，球反而看起來接住了。"""
        if not self.cfg.dropped_notify:
            return 0
        now = time.time() if now is None else now
        with self.lock:
            last = self.alert_tries.get("dropped")
            if last is not None and now - last < 300:
                return 0  # 上次寄失敗：5 分鐘後再試，不要每輪都打
            todo = {}
            for k, v in self.stalled.items():
                if v.get("notified") is False:
                    todo.setdefault(self.dropped_target(v), []).append((k, dict(v)))
        sent = 0
        for target, rows in todo.items():
            rows.sort(key=lambda r: float(r[1].get("stalled_at") or 0))
            head = (f"你寄出的 {len(rows)} 封信，轉送站叫了收件串幾次都沒人接，已停止再叫（收件串可能關了、封存了或額度用完）。"
                    "可以：用 to=auto 改寄給別人、催收件人、或 message_close 放棄；有期限的信到期也會照升級鏈往上通知。"
                    "這封由轉送站自動寄出，每封信只通知一次。完整清單看轉送站 /stalled。\n")
            lines, used = [], len(head)
            for _, v in rows:
                why = v.get("why") or f'叫了 {v.get("pings", 1)} 次'
                ln = f'- 給 {v.get("label")}：「{str(v.get("subject") or "")[:30]}」（信 {str(v.get("id"))[:8]}，{why}）'
                if used + len(ln) + 20 > 1000:
                    lines.append(f"…另外 {len(rows) - len(lines)} 封")
                    break
                lines.append(ln)
                used += len(ln) + 1
            body = head + "\n".join(lines)
            subject = f"球掉了：{len(rows)} 封信叫不醒收件串，已停止再叫"
            ok = False
            for to in dict.fromkeys([target, self.cfg.watchdog_to]):
                try:
                    rpc(self.cfg.url, self.cfg.alert_token(), "message_send",
                        {"to": to, "subject": subject[:80], "body": body[:1000], "project": "relay",
                         "session": "relay-dropped"})
                    ok = True
                    break
                except Exception as e:
                    log(f"球掉了通知寄不出去（給 {to}）：{err_text(e)}")
            if not ok:
                with self.lock:
                    self.alert_tries["dropped"] = now
                continue
            with self.lock:
                for k, _ in rows:
                    if k in self.stalled:
                        self.stalled[k]["notified"] = now
                self._save_locked()
            sent += 1
            log(f"球掉了通知：{len(rows)} 封，寄給 {target}")
        return sent

    def health(self) -> dict:
        with self.lock:
            labels = sorted({it["label"] for it in self.queue})
            leased = sum(1 for it in self.queue if it.get("lease_until", 0) > time.time())
            age = self.routes_age()
            stale = bool(self.cfg.routes_stale and age is not None and age >= self.cfg.routes_stale * 3600)
            watch = {"consumer_last_seen": now_str(self.last_consumer) if self.last_consumer else "",
                     "consumer_idle_seconds": int(self.consumer_idle()),
                     "watchdog_seconds": self.cfg.watchdog,
                     "routes_age_hours": round(age / 3600, 1) if age is not None else None, "routes_stale": stale,
                     "alerts_sent": {k: now_str(v) for k, v in sorted(self.alerts.items())},
                     "alert_error": self.alert_error}
            return {"ok": True, "version": VERSION, "pid": os.getpid(), "queued": len(self.queue), "leased": leased,
                    "queued_labels": labels, "pending": len(self.pending), "polls": self.polls,
                    "stalled": len(self.stalled), "stalled_labels": sorted({v["label"] for v in self.stalled.values()}),
                    "poll_seconds": self.cfg.poll, "grace_seconds": self.cfg.grace,
                    "max_pings": self.cfg.max_pings, "max_attempts": self.cfg.max_attempts, "reping_seconds": self.cfg.reping,
                    "last_poll": now_str(self.last_poll) if self.last_poll else "", "last_error": self.last_error,
                    **watch}

    def stalled_list(self) -> list[dict]:
        """「暫時還沒解決」的信（叫滿還沒人處理），舊的在前；時間換成好讀的字串。"""
        with self.lock:
            items = sorted(self.stalled.values(), key=lambda v: float(v.get("stalled_at") or 0))
            return [{**v, "last_queued": now_str(float(v.get("last_queued") or 0)) if v.get("last_queued") else "",
                     "stalled_at": now_str(float(v.get("stalled_at") or 0)) if v.get("stalled_at") else ""} for v in items]

    def request_stop(self) -> None:
        """給訊號處理用：只設旗標，不搶鎖（主迴圈可能正拿著鎖，搶了會卡死自己）。"""
        self.stop.set()

    def shutdown(self) -> None:
        self.stop.set()
        with self.cond:
            self.cond.notify_all()


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    timeout = 30  # 連上來卻不說話的連線，30 秒就斷（只管收送，不影響 /wait 的長輪詢）
    server_version = "roundtable-relay/" + VERSION

    def log_message(self, fmt, *args):  # 不印一般存取紀錄，只印錯誤
        if args and str(args[0]).startswith(("4", "5")):
            log("HTTP " + fmt % args)

    def _send(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _route(self):
        u = urllib.parse.urlsplit(self.path)
        name = u.path.rstrip("/").rsplit("/", 1)[-1]  # 反向代理加前綴也行，只看最後一段
        return name, urllib.parse.parse_qs(u.query)

    def _authed(self, q) -> bool:
        # 1.0.0（圓桌 3.0.0）起只收 Authorization: Bearer；網址上的 ?token= 一律不算（會被代理、存取紀錄記下來，V4.3 審查 C15）
        tok = ""
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            tok = auth[7:].strip()
        want = self.server.relay.cfg.relay_token
        return bool(want) and bool(tok) and hmac.compare_digest(tok, want)

    def do_GET(self):
        name, q = self._route()
        if name == "health":
            h = self.server.relay.health()
            if self._authed(q):
                return self._send(200, h)
            # 不帶權杖只回活著沒和幾個數字；標籤（串名、身分名）和錯誤類別要帶權杖（跟圓桌的 /health 同一個做法）
            return self._send(200, {k: h[k] for k in ("ok", "version", "queued", "pending", "stalled", "last_poll")})
        if name not in ("wait", "stalled"):
            return self._send(404, {"ok": False, "error": "沒有這個路徑"})
        if not self._authed(q):
            return self._send(401, {"ok": False, "error": "權杖不對"})
        if name == "stalled":
            return self._send(200, {"ok": True, "items": self.server.relay.stalled_list(), "server_time": now_str()})
        try:
            max_wait = float((q.get("max_wait") or [MAX_WAIT])[0])
        except ValueError:
            max_wait = MAX_WAIT
        only = (q.get("only") or [""])[0].strip().lower()
        if only not in ("", "headless", "codex", "claude"):
            return self._send(400, {"ok": False, "error": "only 只能是 headless（codex 同義）或 claude"})
        labels = {x.strip() for x in ",".join(q.get("labels") or []).split(",") if x.strip()}
        try:
            limit = max(0, int((q.get("limit") or ["0"])[0]))
        except ValueError:
            limit = 0
        want = {"only": only, "labels": labels} if (only or labels) else None
        if (q.get("peek") or [""])[0] == "1":
            self.server.relay.touch_consumer(want=want or {})
            return self._send(200, {"ok": True, "items": [], "server_time": now_str()})
        items = self.server.relay.wait(max_wait, want, limit)
        return self._send(200, {"ok": True, "items": items, "server_time": now_str()})

    def do_POST(self):
        name, q = self._route()
        if name not in ("ack", "extend"):
            return self._send(404, {"ok": False, "error": "沒有這個路徑"})
        if not self._authed(q):
            return self._send(401, {"ok": False, "error": "權杖不對"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n < 0 or n > MAX_BODY:
                return self._send(400, {"ok": False, "error": "內容長度不合"})
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
        except (ValueError, OSError):
            return self._send(400, {"ok": False, "error": "內容不是 JSON"})
        keys = body.get("keys") if isinstance(body, dict) else None
        if not isinstance(keys, list):
            return self._send(400, {"ok": False, "error": "要給 keys 清單"})
        if name == "extend":
            try:
                secs = float(body.get("seconds"))
            except (TypeError, ValueError):
                return self._send(400, {"ok": False, "error": "要給 seconds（秒）"})
            return self._send(200, {"ok": True, "extended": self.server.relay.extend(keys, secs)})
        removed = self.server.relay.ack(keys)
        return self._send(200, {"ok": True, "removed": removed, "queued": self.server.relay.health()["queued"]})


def serve(relay: Relay, bind: str, port: int) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((bind, port), Handler)
    srv.daemon_threads = True
    srv.relay = relay  # type: ignore[attr-defined]
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True).start()
    return srv


def main() -> int:
    cfg = Config()
    problems = cfg.problems()
    if problems:
        for p in problems:
            log("設定不完整：" + p)
        return 2
    relay = Relay(cfg)
    try:
        srv = serve(relay, cfg.bind, cfg.port)
    except OSError as e:
        log(f"HTTP 開不起來（{cfg.bind}:{cfg.port}）：{e}")
        return 2
    try:
        names = [t["label"] for t in targets(cfg)]
    except (OSError, ValueError):
        names = []
    log(f"轉送站 {VERSION} 啟動：圓桌 {cfg.url}，每 {cfg.poll:g} 秒看一次，Claude 串的信先等 {cfg.grace:g} 秒，"
        f"每封最多叫 {cfg.max_pings} 次、送達後 {cfg.reping:g} 秒沒人處理再叫，叫滿歸「暫時還沒解決」，"
        f"看門狗 {f'{cfg.watchdog:g} 秒沒人領就寄給 {cfg.watchdog_to}' if cfg.watchdog else '關閉'}，"
        f"HTTP {cfg.bind}:{cfg.port}，"
        f"狀態放 {cfg.data}，佇列裡有 {len(relay.queue)} 封、暫時還沒解決 {len(relay.stalled)} 封")
    log("看這些收件匣：" + ("、".join(names) if names else "（路由表讀不到，先等它出現）"))
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, lambda *_: relay.request_stop())
        except (ValueError, OSError):
            pass
    while not relay.stop.is_set():
        try:
            relay.poll_once()
        except Exception as e:  # 不讓任何意外把大腦弄死
            log(f"這輪出錯：{type(e).__name__}: {str(e)[:200]}")
        try:
            relay.watchdog_check()
        except Exception as e:  # 看門狗自己出事也不能拖垮轉送站
            log(f"看門狗出錯：{type(e).__name__}: {str(e)[:200]}")
        try:
            relay.dropped_check()
        except Exception as e:
            log(f"球掉了通知出錯：{type(e).__name__}: {str(e)[:200]}")
        relay.stop.wait(cfg.poll)
    relay.shutdown()  # 主迴圈已跳出，這時才喚醒長輪詢
    srv.shutdown()
    relay.save()
    log("轉送站結束，狀態已存")
    return 0


if __name__ == "__main__":
    sys.exit(main())
