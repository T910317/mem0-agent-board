"""額度頁（/board/usage）的資料來源。

電腦上的收集程式（公開版不附；自己寫一支定時用 usage_report 工具送快照即可）和讀到 get_usage 的 Claude 串，用 MCP 工具 usage_report
送快照進來，存 sqlite（MONITOR_DIR/usage.db，跟監控的 metrics.db 分開，互不影響）。
view() 產出額度頁要的 JSON：每家最新額度、消費速度（近 6／24 小時、本期平均）、照速度會不會在重置前用完、近 14 天每日 token、從快照反推的重置紀錄。
2026-10-28 加：各家 hook 的連線健康（hook：最後一次 ping 的時間與名字）、近 15 分鐘用掉的 token（tok15，含近 24 小時歷史）。
只帶 hook／tok15、沒帶 windows 和 daily 的回報算「輕量回報」：不改 meta.ts（頁面「多久前更新」）和 source，舊額度照留。
2026-10-28 加：收集程式送的 model_totals（各模型每月、累計、每天 token），存在 meta 表 provider="__models__" 那一列的 info，
不改資料庫結構；view() 原樣（整理過）輸出成頂層 model_totals。
2026-10-28 加「請立刻收」旗標：公告欄額度頁按「更新」→ refresh_request() 設旗標（60 秒限一次、每小時最多 30 次）；
電腦上的收集程式每分鐘用 MCP 工具 usage_refresh_poll → refresh_poll() 讀旗標、讀到就清掉，再整包收一次，
送來的報告帶 "refresh": {"requested_at": ...}，put() 記完成時間。狀態存在另一張 flags 表（不放 meta，
回滾到舊版程式時舊的 view() 不會把它當成一家提供商列出來）；view() 輸出成頂層 refresh。
2026-10-28 加「Codex 用量門檻」設定：額度頁滑桿 → POST /board/api/usage/settings → settings_set()；
存在 flags 表 name="settings"（重開容器還在；不放 meta，理由同上）。view() 和 put() 的回傳都多一個 settings，
收集程式把 put() 回傳的 settings 寫進本機快取，給 usage_brief_hook.py 照著提醒。沒設定過就回預設值（60／30／15）。
2026-10-28 加「每小時 token」：收集程式在每家的報告上多帶 hourly（[[小時起點, token 數], ...] 或 [{"hour":..., "total":...}]），
存在新的 hourly 表（PRIMARY KEY (provider, hour)，同一小時重送就覆蓋）；表用 CREATE TABLE IF NOT EXISTS 在舊資料庫上自動補，不動既有的表。
put() 順手刪 60 天前的；view() 每家多一欄 hourly，只輸出最近 14 天、由舊到新。沒帶 hourly 的報告不動舊的每小時資料。
報告格式見 monitor-page/額度頁-設計草稿-20261025.md。
"""
import datetime as dt
import json
import os
import re
import sqlite3
import threading
import time

DIR = os.environ.get("MONITOR_DIR", "/metrics")
KEEP_DAYS = 60          # 額度快照留多久
DAILY_DAYS = 14         # 頁面畫幾天的每日 token
HOURLY_KEEP_DAYS = 60   # 每小時 token 留多久（put() 時順手刪更舊的）
HOURLY_VIEW_DAYS = 14   # view() 輸出最近幾天的每小時 token
HOURLY_MAX_PUT = 60 * 24  # 單次報告每家最多收幾筆每小時資料（多的截掉）
STALE_HOURS = 3         # 額度多久沒更新就標「舊資料」
RESETS_SHOWN = 40       # 頁面列幾筆重置紀錄（快照留 KEEP_DAYS 天，最多反推到那麼久以前）；每週和 5 小時各自最多這麼多筆
RESET_SAME = 600        # 兩次推算出的重置時間差不到這麼多秒，算同一次重置
PROBE_FRESH = 1800      # Codex：伺服器端探針（source 結尾是 -probe）這麼多秒內回報成功過，就只信探針的額度 %，電腦端送的不收
PSU_DETAIL = frozenset(("in", "out", "eff", "temp", "fan", "v12", "a12", "v5", "a5", "v33", "a33")
                        + tuple(f"{c}12_{n}" for c in "va" for n in range(1, 6)))  # 電源細節認得的欄位
TOK15_KEEP = 24 * 3600  # 近 15 分 token 的歷史留多久（存在 meta.info 的 tok15_hist，不另開表）
TOK15_STEP = 300        # 歷史最多每 5 分鐘一筆
ORDER = ("claude", "codex", "agy", "grok", "lmstudio")

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS quota (ts REAL, provider TEXT, wkey TEXT, used REAL, resets_at REAL, minutes INTEGER)",
    "CREATE INDEX IF NOT EXISTS quota_pk ON quota (provider, wkey, ts)",
    "CREATE TABLE IF NOT EXISTS daily (day TEXT, provider TEXT, input INTEGER, output INTEGER, cache_read INTEGER,"
    " total INTEGER, requests INTEGER, PRIMARY KEY (day, provider))",
    "CREATE TABLE IF NOT EXISTS meta (provider TEXT PRIMARY KEY, info TEXT, ts REAL, source TEXT)",
    "CREATE TABLE IF NOT EXISTS flags (name TEXT PRIMARY KEY, info TEXT, ts REAL)",
    "CREATE TABLE IF NOT EXISTS hourly (provider TEXT, hour INTEGER, total REAL, PRIMARY KEY (provider, hour))",
    "CREATE TABLE IF NOT EXISTS receipt (day TEXT, machine TEXT, info TEXT, ts REAL, PRIMARY KEY (day, machine))",
)
_ID = re.compile(r"^[a-z0-9_-]{1,24}$")
MT_ROW = "__models__"   # meta 表裡存 model_totals 的那一列（不是提供商，view 不列成卡片）
MT_MODELS = 80          # 最多幾個模型
MT_DAYS = 800           # 每天的資料最多留幾天（從新的往回）
MT_MONTHS = 120
MT_PROVS = ("claude", "codex", "agy", "grok", "local", "other")
RR_ROW = "_radar"       # meta 表裡存 reset_radar（各站預測的 24 小時重置機率）的那一列，view 不列成卡片
RR_PROVS = 8            # 最多幾家
RR_SOURCES = 6          # 每家最多幾個站
_RRKEY = re.compile(r"^[a-z0-9]{1,24}$")
RF_NAME = "refresh"     # flags 表裡「請立刻收」那一列
RF_GAP = 60             # 兩次請求至少隔幾秒
RF_HOUR_MAX = 30        # 每小時最多幾次
RF_TTL = 3600           # 請求放多久沒人來收就作廢（電腦關機時按的，不要隔天才收）
ST_NAME = "settings"    # flags 表裡「用量門檻」那一列（Codex 門檻＋Antigravity 兩池保底，整組一份）
ST_DEFAULT = {"radar_avg_threshold": 60, "normal_floor": 30, "radar_floor": 15,
              "agy_gemini_floor": 0, "agy_claude_gpt_floor": 0,
              "claude_burn_hours": 6, "claude_burn_ceiling": 97}  # 舊資料庫沒有 agy 兩鍵 → 用這裡的 0（等於加滑桿前的行為）；11/11 加 Claude 兩鍵：重置前 6 小時開始燒、燒到 97% 停
ST_RANGE = {"radar_avg_threshold": (0, 100, "提早重置機率門檻"), "normal_floor": (0, 100, "Codex 平常保底"),
            "radar_floor": (0, 100, "提早重置時放寬的保底"),
            "agy_gemini_floor": (0, 100, "Antigravity Gemini 池保底"),
            "agy_claude_gpt_floor": (0, 100, "Antigravity Claude 和 GPT 池保底"),
            "claude_burn_hours": (0, 48, "Claude 重置前幾小時開始燒（0＝不自動燒）"),
            "claude_burn_ceiling": (50, 100, "Claude 每週燒到幾 % 停")}  # 頁面可改的鍵（白名單）；radar_floor 10/28 起開放（使用者要自訂放寬的額度）
ST_UNIT = {"claude_burn_hours": " 小時"}  # 沒列的鍵都是 %
ST_STEP = 1             # 一格 1%
ST_MIN_MAX = 20         # 每分鐘最多改幾次
_MONTH = re.compile(r"^\d{4}-\d{2}$")
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_lock = threading.Lock()
_db = None


def _conn(path=None):
    global _db
    if path:  # 測試用：換一個檔
        _db = None
    if _db is None:
        p = path or os.path.join(DIR, "usage.db")
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        c = sqlite3.connect(p, timeout=10, check_same_thread=False)
        c.execute("PRAGMA journal_mode=WAL")
        for s in _SCHEMA:
            c.execute(s)
        c.commit()
        _db = c
    return _db


def _txt(v, n=60) -> str:
    return str(v if v is not None else "").strip()[:n]


def _num(v, lo=0.0, hi=None):
    try:
        x = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    if x != x:  # NaN
        return None
    x = max(lo, x)
    return min(hi, x) if hi is not None else x


def _ts(v):
    """resets_at 收 ISO 字串或 epoch 秒。"""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        x = float(v)
        # 只收合理的 epoch 秒（約 2001～2286 年）；毫秒時間戳、inf、nan 一律當沒帶，免得存進庫後 _iso 每次出錯
        return x if 1e9 <= x <= 1e10 else None
    s = _txt(v, 40)
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    x = t.timestamp()
    # ISO 也一樣只收合理範圍：Antigravity 池子閒置時送 1970-01-01（＝沒有重置時間）
    return x if 1e9 <= x <= 1e10 else None


def _iso(ts):
    if ts is None:
        return None
    try:
        return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError, TypeError):  # 庫裡已有壞時間戳也不讓頁面出錯
        return None


def _when(v, now):
    """回報裡的時間（epoch 秒或 ISO）；沒帶、讀不懂或比伺服器時間晚 5 分鐘以上，就用伺服器時間。"""
    t = _ts(v) if v is not None else None
    return now if t is None or t != t or t > now + 300 or t <= 0 else t


def _hook(info: dict, h, now: float) -> None:
    """hook ping：{"name": "Claude Code Stop hook", "ts": 秒}；也收只寫名字的字串。存最後一次的時間與名字。"""
    if h is None:
        return
    if isinstance(h, str):
        h = {"name": h}
    if not isinstance(h, dict):
        return
    t = _when(h.get("ts"), now)
    if t >= (info.get("hook_ts") or 0):  # 晚到的舊 ping 不蓋掉新的
        info["hook_ts"] = t
        info["hook_name"] = _txt(h.get("name"), 60) or info.get("hook_name") or "hook"


M5_KEEP = 2 * 86400      # 每 5 分鐘 token（m5）只收這麼久以內的格子（收集程式本來就只送 24 小時）
M5_MAX = 600             # 單次報告每家最多收幾格
CRED_CHANGES = 20        # credits.changes 最多留幾筆
MACHINES_MAX = 8         # 每家最多記幾台機器的 Codex 版本
HOOK_MS_KEEP = 30        # 每台掛勾最近幾次的耗時（毫秒）


def _m5_rows(items, now: float):
    """m5：[[UTC 時間, token], ...]（也收 {"t"/"hour": 時間, "total"/"tokens": n}）。時間 floor 到 5 分鐘、回 [[ISO, 整數 token]] 由舊到新；
    時間讀不懂、比現在晚 5 分鐘以上、早過 M5_KEEP，或數字不是 ≥0 的有限數字的格子跳過；同一格後面的蓋前面的。不是陣列回 None（當沒說，沿用上次）。"""
    if not isinstance(items, (list, tuple)):
        return None
    out = {}
    for it in items[:M5_MAX]:
        if isinstance(it, dict):
            t, n = it.get("t", it.get("hour")), it.get("total", it.get("tokens"))
        elif isinstance(it, (list, tuple)) and len(it) >= 2:
            t, n = it[0], it[1]
        else:
            continue
        if isinstance(n, bool) or n is None or isinstance(n, (list, dict)) or isinstance(t, bool) or t is None:
            continue
        n = _num(n, -1.0, 1e15)
        ts = _ts(t)
        if n is None or n < 0 or ts is None or ts != ts or ts <= 0 or ts > now + 300 or ts < now - M5_KEEP:
            continue
        out[int(ts // 300 * 300)] = int(n)
    return [[_iso(k), out[k]] for k in sorted(out)]


def _bool_or_none(v):
    return v if isinstance(v, bool) else None


def _credits(c):
    """credits：{balance, has_credits, unlimited, seen_at, changes:[{at, from, to}]}。數字夾範圍、字串截長度、changes 留最後 CRED_CHANGES 筆。
    不是物件回 None（當沒說，沿用上次）。"""
    if not isinstance(c, dict):
        return None
    ch = []
    for x in (c.get("changes") if isinstance(c.get("changes"), list) else [])[-CRED_CHANGES:]:
        if isinstance(x, dict):
            ch.append({"at": _txt(x.get("at"), 40) or None, "from": _num(x.get("from"), -1e12, 1e12), "to": _num(x.get("to"), -1e12, 1e12)})
    return {"balance": _num(c.get("balance"), -1e12, 1e12), "has_credits": _bool_or_none(c.get("has_credits")),
            "unlimited": _bool_or_none(c.get("unlimited")), "seen_at": _txt(c.get("seen_at"), 40) or None, "changes": ch}


def _machine_key(pid: str, agent: str):
    """Codex 是哪一台：誰送的（codex-laptop／codex-max／codex-mini，帶 :串名 的去掉串名）優先，其次提供商 id 本身以 codex 開頭；都不是回 None。"""
    a = _txt(agent, 40).split(":")[0].lower()
    for k in (a, pid):
        if k.startswith("codex") and re.match(r"^[a-z0-9_-]{1,24}$", k):
            return k
    return None


def _hook_extra(info: dict, p: dict, pid: str, agent: str, now: float) -> None:
    """hook 回報的新欄位：error → hook_error＋hook_error_ts；普通心跳不清除中斷紀錄。
    version → 這台 Codex 的 codex_version，掛勾最後回報時間 hook_last_seen 用伺服器時間（Codex 的 hook ping 都算，沒帶 version 就沿用舊版本）。"""
    h = p.get("hook")
    if not isinstance(h, dict):
        return
    err = _txt(h.get("error"), 60)
    event_ts = _when(h.get("ts"), now)
    if err and event_ts >= (info.get("hook_error_ts") or 0):
        info["hook_error"] = err
        info["hook_error_ts"] = event_ts
        sid = h.get("session_id")
        info["hook_error_session"] = sid if isinstance(sid, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", sid) else ""
    key = _machine_key(pid, agent)
    if key:
        ms = info.get("machines") if isinstance(info.get("machines"), dict) else {}
        if key in ms or len(ms) < MACHINES_MAX:
            old = ms.get(key) if isinstance(ms.get(key), dict) else {}
            runs = [x for x in (old.get("ms") or []) if isinstance(x, int) and not isinstance(x, bool)][-HOOK_MS_KEEP:]
            v = h.get("ms")  # 掛勾這次自己跑了幾毫秒（0.2.3 起帶）；不是 0～1 小時內的數字就當沒說
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and 0 <= v <= 3_600_000:
                runs = (runs + [int(round(v))])[-HOOK_MS_KEEP:]
            ms[key] = {"version": _txt(h.get("version"), 40) or old.get("version"), "seen_ts": now, "ms": runs}
        info["machines"] = ms


def _tok15(info: dict, t15, now: float) -> None:
    """近 15 分 token：{"tokens": 1490000, "ts": 秒, "minutes": 15}。存最新一筆，歷史留 24 小時、最多每 5 分鐘一筆。"""
    if not isinstance(t15, dict):
        return
    tok = _num(t15.get("tokens"), 0.0, 1e12)
    if tok is None:
        return
    t = _when(t15.get("ts"), now)
    mins = int(_num(t15.get("minutes"), 1.0, 1440.0) or 15)
    old = info.get("tok15") or {}
    if t >= (old.get("ts") or 0):
        info["tok15"] = {"tokens": int(tok), "ts": t, "minutes": mins}
    hist = [x for x in (info.get("tok15_hist") or []) if isinstance(x, list) and len(x) == 2 and x[0] >= now - TOK15_KEEP]
    if t >= now - TOK15_KEEP and all(abs(t - x[0]) >= TOK15_STEP for x in hist):
        hist.append([t, int(tok)])
        hist.sort(key=lambda x: x[0])
    info["tok15_hist"] = hist[-(TOK15_KEEP // TOK15_STEP + 12):]


def _hourly_rows(items, now: float) -> dict:
    """整理一家的每小時 token：每項 [時間, total] 或 {"hour": 時間, "total": n}；時間（ISO 字串或 epoch 秒）floor 到整點 UTC，
    回 {整點 epoch 秒: token 數}。時間讀不懂、比現在晚 1 小時以上、早過保留期限，或數字不是 ≥0 的有限數字，那一筆跳過；
    只看前 HOURLY_MAX_PUT 項；同一小時重複出現以後面的為準。"""
    out = {}
    if not isinstance(items, (list, tuple)):
        return out
    for it in items[:HOURLY_MAX_PUT]:
        if isinstance(it, dict):
            t, n = it.get("hour"), it.get("total")
        elif isinstance(it, (list, tuple)) and len(it) >= 2:
            t, n = it[0], it[1]
        else:
            continue
        if isinstance(n, bool) or isinstance(n, (list, dict)) or n is None:
            continue
        try:
            n = float(n)
        except (TypeError, ValueError):
            continue
        if n != n or n < 0 or n > 1e15:  # NaN、負數、不合理的大數
            continue
        ts = _ts(t) if t is not None and not isinstance(t, bool) else None
        if ts is None or ts != ts or ts <= 0 or ts > now + 3600 or ts < now - HOURLY_KEEP_DAYS * 86400:
            continue
        out[int(ts // 3600 * 3600)] = n
    return out


def _mname(v) -> str:
    """模型名稱照原文，只去掉控制字元、限 80 字。"""
    s = "".join(ch for ch in str(v if v is not None else "") if ch >= " " and ch != "\x7f").strip()[:80]
    return s


def _mtvals(v) -> dict:
    if not isinstance(v, dict):
        return None
    out = {k: int(_num(v.get(k), 0.0, 1e15) or 0) for k in ("in", "out", "cache", "requests")}
    out["total"] = out["in"] + out["out"] + out["cache"]
    return out


def _model_totals(mt) -> dict:
    """整理收集程式的 model_totals：名稱、日期格式不對的丟掉，數字限範圍；合計一律重算（輸入＋輸出＋快取讀取）。"""
    if not isinstance(mt, dict):
        raise ValueError("model_totals 要是物件")
    def models(d):
        out = {}
        if isinstance(d, dict):
            for k, v in list(d.items())[:MT_MODELS]:
                n, x = _mname(k), _mtvals(v)
                if n and x is not None:
                    out[n] = x
        return out
    months = {}
    for k, v in sorted((mt.get("months") or {}).items() if isinstance(mt.get("months"), dict) else [])[-MT_MONTHS:]:
        if _MONTH.match(_txt(k, 7)) and len(str(k)) == 7:
            months[k] = models(v)
    days = {}
    for k, v in sorted((mt.get("days") or {}).items() if isinstance(mt.get("days"), dict) else [])[-MT_DAYS:]:
        if _DAY.match(str(k)) and isinstance(v, dict):
            row = {}
            for m, n in list(v.items())[:MT_MODELS]:
                m, n = _mname(m), _num(n, 0.0, 1e15)
                if m and n is not None:
                    row[m] = int(n)
            days[k] = row
    provs = {}
    if isinstance(mt.get("providers"), dict):
        for k, v in list(mt["providers"].items())[:MT_MODELS * 2]:
            n, pv = _mname(k), _txt(v, 12)
            if n:
                provs[n] = pv if pv in MT_PROVS else "other"
    ls = mt.get("longest_session")
    longest = None
    if isinstance(ls, dict) and _num(ls.get("seconds"), 0.0, 1e10) is not None:
        longest = {"seconds": int(_num(ls.get("seconds"), 0.0, 1e10)), "provider": _txt(ls.get("provider"), 12),
                   "model": _mname(ls.get("model")), "start": _iso(_ts(ls.get("start"))), "end": _iso(_ts(ls.get("end")))}
    since = _txt(mt.get("since"), 10)
    return {"as_of": _iso(_ts(mt.get("as_of"))), "complete": mt.get("complete") is not False,
            "since": since if _DAY.match(since) else None, "providers": provs, "months": months,
            "all_time": models(mt.get("all_time")), "days": days, "longest_session": longest}


def _prob(v):
    x = _num(v, 0.0, 100.0)
    return None if x is None else round(x, 1)


def _url(v):
    s = _txt(v, 300)
    return s if re.match(r"^https?://[^\s\"'<>]+$", s, re.I) else None


def _reset_radar(rr) -> dict:
    """整理 reset_radar：{"codex": {"prob24": 0–100, "sources": [{name, url, prob24, detail, as_of}], "as_of": ...}}。
    鍵只收英數（轉小寫）、機率夾在 0–100、每家最多 6 站、字串截長度、網址只收 http/https；壞掉的那家丟掉。"""
    if not isinstance(rr, dict):
        raise ValueError("reset_radar 要是物件")
    out = {}
    for k, v in list(rr.items())[:RR_PROVS]:
        key = _txt(k, 24).lower()
        if not _RRKEY.match(key) or not isinstance(v, dict):
            continue
        srcs = []
        for s in (v.get("sources") if isinstance(v.get("sources"), list) else [])[:RR_SOURCES]:
            if not isinstance(s, dict):
                continue
            name = _txt(s.get("name"), 60)
            if not name:
                continue
            srcs.append({"name": name, "url": _url(s.get("url")), "prob24": _prob(s.get("prob24")),
                         "detail": _txt(s.get("detail"), 160), "as_of": _iso(_ts(s.get("as_of")))})
        prob = _prob(v.get("prob24"))
        if prob is None and not srcs:
            continue
        out[key] = {"prob24": prob, "sources": srcs, "as_of": _iso(_ts(v.get("as_of")))}
    return out


# ---------------------------------------------------------------- 撞限（備援監控 0.1.0，2026-10-30）
_LIMIT_KIND = ("five_hour", "seven_day", "model_weekly", "unknown", "none")


def _limit(x, now: float):
    """收集電腦撞限偵測（limit_probe.py）送的 limit：只收固定幾個欄位，字串截長度、時間轉 epoch；
    ts 沒帶、讀不懂或比伺服器時間晚 5 分鐘以上就用伺服器時間。不是物件回 None。"""
    if not isinstance(x, dict):
        return None
    kind = _txt(x.get("kind"), 20)
    scope = re.sub(r"[^a-z0-9_]", "", _txt(x.get("scope"), 24).lower())
    return {"ts": _when(x.get("ts"), now), "kind": kind if kind in _LIMIT_KIND else "unknown", "scope": scope or None,
            "resets_at": _ts(x.get("resets_at")), "status": _txt(x.get("status"), 20),
            "overage_status": _txt(x.get("overage_status"), 20), "overage_in_use": x.get("overage_in_use") is True,
            "error": _txt(x.get("error"), 40), "source": _txt(x.get("source"), 20)}


def _limit_out(x):
    if not isinstance(x, dict):
        return None
    return dict(x, ts=_iso(x.get("ts")), resets_at=_iso(x.get("resets_at")))


def _probe_out(x):
    if not isinstance(x, dict):
        return None
    return dict(x, ts=_iso(x.get("ts")))


def _claude_status(res: dict, now: float) -> dict:
    """額度頁頂端要顯示的 Claude 狀態（正常／撞限／超額／收集電腦離線…），判斷寫在 claude_status.py。
    PC_HOST 是收集電腦的名字或位址（預設 off＝不 ping）；名字向 PC_DNS 查（沒設就用系統的 DNS，
    DHCP 會登記名字），所以收集電腦換 IP 也找得到；PC_PING_FILE 是主機 cron 寫的 ping 結果檔（可不設）。
    判斷程式不在或出錯，只回「判斷不出來」，不影響額度頁其他資料。"""
    try:
        import claude_status as cs
        ping = cs.cached_ping(os.environ.get("PC_HOST", "off"),
                              ping_file=os.environ.get("PC_PING_FILE") or os.path.join(DIR, "pc_ping.json"), now=now,
                              dns_server=os.environ.get("PC_DNS", "") or None)
        st = cs.judge(cs.from_view(res, now, ping))
        if hasattr(cs, "last_ping_target") and isinstance(st.get("evidence"), dict):
            st["evidence"]["pc_target"] = cs.last_ping_target()
        return st
    except Exception as e:  # noqa: BLE001
        return {"state": "unknown", "label": "判斷不出來", "level": "off", "detail": "狀態判斷程式出錯：" + type(e).__name__,
                "secondary": [], "version": None}


def put(report: dict, agent: str = "", now: float = None) -> dict:
    """收一份報告。格式不對的欄位丟掉、其他照收；回傳收了幾家、幾個額度、幾天。
    處理到一半出錯就 rollback，不讓半套寫入被下一次別的操作一起 commit。"""
    try:
        return _put(report, agent, now)
    except BaseException:
        with _lock:
            try:
                _conn().rollback()
            except Exception:  # noqa: BLE001
                pass
        raise


def _put(report: dict, agent: str = "", now: float = None) -> dict:
    if not isinstance(report, dict):
        raise ValueError("report 要是物件")
    provs = report.get("providers")
    has_mt = "model_totals" in report
    has_rr = "reset_radar" in report
    if (has_mt or has_rr) and provs is None:
        provs = []
    if not isinstance(provs, list) or (not provs and not has_mt and not has_rr):
        raise ValueError("report.providers 要是非空陣列")
    if len(provs) > 12:
        raise ValueError("一次最多 12 家")
    now = time.time() if now is None else now
    source = _txt(report.get("source"), 24) or "?"
    probe = str(report.get("source") or "").strip().endswith("-probe")  # 看原文：source 只留 24 字
    got = {"providers": 0, "windows": 0, "days": 0, "skipped": []}
    mt = _model_totals(report["model_totals"]) if has_mt else None
    rr = _reset_radar(report["reset_radar"]) if has_rr else None
    with _lock:
        c = _conn()
        if mt is not None:
            c.execute("INSERT OR REPLACE INTO meta VALUES (?, ?, ?, ?)",
                      (MT_ROW, json.dumps(mt, ensure_ascii=False), now, f"{source}／{_txt(agent, 40)}"))
            got["models"] = len(mt["all_time"])
        if rr:  # 逐家合併：這次有帶的那家整筆換新，沒帶的那家沿用上次
            row = c.execute("SELECT info FROM meta WHERE provider = ?", (RR_ROW,)).fetchone()
            try:
                old = json.loads(row[0]) if row else {}
            except ValueError:
                old = {}
            old = old if isinstance(old, dict) else {}
            for k, v in rr.items():
                old[k] = dict(v, received=_iso(now))
            c.execute("INSERT OR REPLACE INTO meta VALUES (?, ?, ?, ?)",
                      (RR_ROW, json.dumps(old, ensure_ascii=False), now, f"{source}／{_txt(agent, 40)}"))
        if has_rr:
            got["reset_radar"] = sorted(rr)
        for p in provs:
            pid = _txt((p or {}).get("id"), 24) if isinstance(p, dict) else ""
            if not _ID.match(pid) or pid in (MT_ROW, RR_ROW):
                got["skipped"].append(pid or "?")
                continue
            row = c.execute("SELECT info, ts, source FROM meta WHERE provider = ?", (pid,)).fetchone()
            if (row and row[2] == TOKENS_SOURCE) or _is_localask(pid, TOKENS_SOURCE):  # usage_tokens_add 累加用的名字：整包快照不收，免得蓋掉累加的數字
                got["skipped"].append(pid + "（累加用的名字，請改用 usage_tokens_add）")
                continue
            info = json.loads(row[0]) if row else {}
            # 輕量回報（只有 hook ping／近 15 分 token）：不動「多久前更新」的時間和來源
            light = ("hook" in p or "tok15" in p) and not p.get("windows") and not p.get("daily")
            if probe:  # 伺服器端的額度探針（2026-10-30）：額度照收，但不算收集電腦的心跳，也不改「多久前更新」
                light = True
                pr = p.get("probe") if isinstance(p.get("probe"), dict) else {}
                info["probe"] = {"ts": now, "ok": pr.get("ok") is True or (pr.get("ok") is None and bool(p.get("windows"))),
                                 "error": _txt(pr.get("error"), 40), "version": _txt(pr.get("version"), 12)}
            elif p.get("windows"):
                info["quota_pc_ts"] = now  # 收集電腦這邊（statusline、get_usage、收集排程）最後一次送額度百分比
            if pid in ("claude", "codex"):  # 只有這兩家有自己的 hook；其他家帶 hook 不收（10/29 Antigravity 被誤判久未回報）
                _hook(info, p.get("hook"), now)
            _tok15(info, p.get("tok15"), now)
            _hook_extra(info, p, pid, agent, now)
            if pid == "claude" and "limit" in p:  # 撞限偵測：最後一次撞限（哪個窗、幾點恢復、有沒有在用超額）
                lim = _limit(p.get("limit"), now)
                if lim and lim["ts"] >= ((info.get("limit") or {}).get("ts") or 0):
                    info["limit"] = lim
            if "m5" in p:  # 沒帶或格式不對就沿用上次
                m5 = _m5_rows(p.get("m5"), now)
                if m5 is not None:
                    info["m5"] = m5
                    got["m5"] = got.get("m5", 0) + len(m5)
            if "credits" in p:
                cr = _credits(p.get("credits"))
                if cr is not None:
                    info["credits"] = cr
                    got["credits"] = got.get("credits", 0) + 1
            for k, n in (("name", 40), ("plan", 24), ("billing", 60), ("note", 120)):
                if k in p and p[k] is not None:  # 沒帶的欄位沿用上次（Claude 串只送額度，不蓋掉收集程式寫的名稱）
                    info[k] = _txt(p[k], n)
            if "online" in p:
                info["online"] = p["online"] if isinstance(p["online"], bool) else None
                if "power_state" not in p:  # 沒帶開關機狀態的來源回報連線時，清掉舊的，不留過期的「關機」
                    info.pop("power_state", None)
            if "power_state" in p:  # 本地機器開關機（電源收集程式看本機與 BMC 判斷）：on／off／offline，其他值當沒說
                ps = p["power_state"]
                info["power_state"] = ps if ps in ("on", "off", "offline") else None
            if isinstance(p.get("power"), dict):  # 本地模型的電費（估算）：度數、元
                pw = {k: _num(p["power"].get(k), 0.0, 1e6) for k in ("kwh_today", "kwh_7d", "ntd_today", "ntd_7d")}
                pw["estimated"] = p["power"].get("estimated") is not False
                # 有實測電源（PSU）的機器多帶即時瓦數、效率、溫度、量測時間；沒帶就不存（Max/Mini 不受影響）
                src = p["power"]
                # 11/18：主機本機每秒讀時多帶近 1 分鐘最高、最低瓦數與讀取次數（watts_in 這時是 1 分鐘平均）
                for k, lo, hi in (("watts_in", 0.0, 1e5), ("watts_out", 0.0, 1e5), ("temp_c", -50.0, 200.0),
                                  ("max_in", 0.0, 1e5), ("min_in", 0.0, 1e5), ("samples", 0.0, 1e4)):
                    if k in src:
                        pw[k] = _num(src.get(k), lo, hi)
                if "efficiency" in src:
                    e = _num(src.get("efficiency"), 0.0, 100.0)
                    pw["efficiency"] = None if e is None else (round(e * 100, 1) if e <= 1 else e)
                if "at" in src:
                    pw["at"] = _iso(_ts(src.get("at")))
                # 11/18：主機本機每秒讀時多帶近 1 分鐘各路讀數 {欄位: [平均, 最低, 最高]}；只收認得的欄位名
                det = src.get("detail")
                if isinstance(det, dict):
                    d = {}
                    for k, v in det.items():
                        if k in PSU_DETAIL and isinstance(v, (list, tuple)) and len(v) == 3:
                            t = [_num(x, -1e5, 1e5) for x in v]
                            if None not in t:
                                d[k] = t
                    if d:
                        pw["detail"] = d
                info["power"] = pw
            labels = info.get("labels") or {}
            pv = info.get("probe") or {}
            if pid == "codex" and not probe and p.get("windows") and pv.get("ok") and now - (pv.get("ts") or 0) < PROBE_FRESH:
                # 2026-11-11：電腦端的 status.json 常是舊一期的數字，跟探針輪流寫會讓 % 來回跳、重置被重複判；
                # 探針 30 分鐘內好好的就只信探針，電腦端這次的額度 % 不收（其他欄位照收）
                got["skipped"].append("codex.windows:probe_fresh")
                p = dict(p, windows=[])
            for w in (p.get("windows") or [])[:6]:
                if not isinstance(w, dict):
                    continue
                key, used = _txt(w.get("key"), 24), _num(w.get("used"), 0.0, 100.0)
                if not _ID.match(key) or used is None:
                    continue
                labels[key] = _txt(w.get("label"), 40) or labels.get(key) or key
                c.execute("INSERT INTO quota VALUES (?, ?, ?, ?, ?, ?)",
                          (now, pid, key, used, _ts(w.get("resets_at")), int(_num(w.get("minutes")) or 0)))
                got["windows"] += 1
            info["labels"] = labels
            for d in (p.get("daily") or [])[:31]:
                if not isinstance(d, dict) or not _DAY.match(_txt(d.get("day"), 10)):
                    continue
                vals = [int(_num(d.get(k), 0.0, 1e15) or 0) for k in ("input", "output", "cache_read", "total", "requests")]
                c.execute("INSERT OR REPLACE INTO daily VALUES (?, ?, ?, ?, ?, ?, ?)", (d["day"][:10], pid, *vals))
                got["days"] += 1
            if "hourly" in p:  # 每小時 token：同一小時重送就覆蓋；沒帶 hourly 的報告完全不碰這張表
                hrs = _hourly_rows(p.get("hourly"), now)
                for h, n in hrs.items():
                    c.execute("INSERT OR REPLACE INTO hourly VALUES (?, ?, ?)", (pid, h, n))
                got["hourly"] = got.get("hourly", 0) + len(hrs)
            if light:  # 沿用上次的時間與來源；第一次就只收到 ping 時時間留空（頁面當「還沒有資料」）
                mts, msrc = (row[1], row[2]) if row else (None, f"{source}／{_txt(agent, 40)}")
            else:
                mts, msrc = now, f"{source}／{_txt(agent, 40)}"
            c.execute("INSERT OR REPLACE INTO meta VALUES (?, ?, ?, ?)",
                      (pid, json.dumps(info, ensure_ascii=False), mts, msrc))
            got["providers"] += 1
            if "hook" in p:
                got["hooks"] = got.get("hooks", 0) + 1
            if "tok15" in p:
                got["tok15"] = got.get("tok15", 0) + 1
        if isinstance(report.get("refresh"), dict):  # 收集程式是被「請立刻收」叫起來的：記完成時間
            rf = _rf_get(c)
            rf["done_ts"] = now
            rf["done_req"] = _ts(report["refresh"].get("requested_at"))
            _rf_put(c, rf, now)
            got["refresh"] = True
        c.execute("DELETE FROM quota WHERE ts < ?", (now - KEEP_DAYS * 86400,))
        c.execute("DELETE FROM hourly WHERE hour < ?", (now - HOURLY_KEEP_DAYS * 86400,))
        c.commit()
        got["settings"] = _st_view(_st_get(c))  # 收集程式把它存進本機快取，給額度摘要提醒照著用
        try:  # 2026-11-17：順手回 Claude 各窗最新讀數，電腦端寫進本機快取給「額度過線先寫斷點」提醒用；出錯不影響收資料
            got["claude_windows"] = _claude_brief(c)
        except Exception:  # noqa: BLE001
            pass
    return got


def _claude_brief(c) -> list:
    """Claude 每個窗最後一筆讀數的精簡版：key、label、used、resets_at（ISO）、minutes、as_of（epoch 秒，這筆是幾時讀到的）。
    不管多舊都回，新不新由電腦端照 as_of 判斷。"""
    row = c.execute("SELECT info FROM meta WHERE provider = 'claude'").fetchone()
    labels = (json.loads(row[0]).get("labels") or {}) if row else {}
    out = []
    for key, label in list(labels.items())[:8]:
        r = c.execute("SELECT ts, used, resets_at, minutes FROM quota WHERE provider = 'claude' AND wkey = ? "
                      "ORDER BY ts DESC LIMIT 1", (key,)).fetchone()
        if r:
            out.append({"key": key, "label": label, "used": r[1], "resets_at": _iso(r[2]), "minutes": r[3],
                        "as_of": round(r[0])})
    return out


# ---------------------------------------------------------------- 「請立刻收」旗標
def _rf_get(c) -> dict:
    row = c.execute("SELECT info FROM flags WHERE name = ?", (RF_NAME,)).fetchone()
    try:
        info = json.loads(row[0]) if row else {}
    except ValueError:
        info = {}
    return info if isinstance(info, dict) else {}


def _rf_put(c, info: dict, now: float) -> None:
    c.execute("INSERT OR REPLACE INTO flags VALUES (?, ?, ?)", (RF_NAME, json.dumps(info, ensure_ascii=False), now))


def _rf_hist(info: dict, now: float) -> list:
    return sorted(t for t in (info.get("hist") or []) if isinstance(t, (int, float)) and now - 3600 < t <= now + 300)


def _rf_next(hist: list, now: float) -> float:
    """下次可以按的時間：上一次＋60 秒；一小時內已滿 30 次就等最舊那次滿一小時。"""
    nxt = now
    if hist:
        nxt = max(nxt, hist[-1] + RF_GAP)
    if len(hist) >= RF_HOUR_MAX:
        nxt = max(nxt, hist[-RF_HOUR_MAX] + 3600)
    return nxt


def _rf_pending(info: dict, now: float) -> bool:
    t = info.get("req_ts")
    return isinstance(t, (int, float)) and now - t <= RF_TTL


def refresh_request(who: str = "user", now: float = None) -> dict:
    """額度頁按「更新」：設旗標。被限次時 ok=false，附下次可以按的時間（next_allowed_at、retry_after 秒）。"""
    now = time.time() if now is None else now
    with _lock:
        c = _conn()
        info = _rf_get(c)
        hist = _rf_hist(info, now)
        nxt = _rf_next(hist, now)
        if nxt > now:
            wait = max(1, int(-(-(nxt - now) // 1)))
            why = (f"一小時內最多按 {RF_HOUR_MAX} 次" if len(hist) >= RF_HOUR_MAX and nxt > hist[-1] + RF_GAP
                   else f"兩次之間要隔 {RF_GAP} 秒")
            pend = _rf_pending(info, now)
            return {"ok": False, "error": f"{why}，{wait} 秒後可以再按", "retry_after": wait,
                    "next_allowed_at": _iso(nxt), "pending": pend,
                    "requested_at": _iso(info.get("req_ts")) if pend else None}
        hist.append(now)
        info["hist"] = hist[-RF_HOUR_MAX:]
        if not _rf_pending(info, now):  # 已經在等的就沿用原本的請求時間（合併成一次）
            info["req_ts"] = now
        info["req_by"] = _txt(who, 40) or "user"
        _rf_put(c, info, now)
        c.commit()
        return {"ok": True, "requested_at": _iso(info["req_ts"]), "next_allowed_at": _iso(_rf_next(info["hist"], now)),
                "pending": True}


def refresh_poll(agent: str = "", now: float = None) -> dict:
    """電腦端查旗標：有請求就回 pending=true 和請求時間，並清掉旗標（讀一次就沒了）；超過 RF_TTL 的請求當作廢。"""
    now = time.time() if now is None else now
    with _lock:
        c = _conn()
        info = _rf_get(c)
        req = info.get("req_ts")
        info["poll_ts"] = now
        info["poll_by"] = _txt(agent, 40)
        out = {"pending": False}
        if isinstance(req, (int, float)):
            info["req_ts"] = None
            if now - req <= RF_TTL:
                info["taken_ts"] = now
                info["taken_req"] = req
                out = {"pending": True, "requested_at": _iso(req)}
            else:
                out = {"pending": False, "expired": _iso(req)}
        _rf_put(c, info, now)
        c.commit()
        return out


def _rf_view(c, now: float) -> dict:
    """給頁面：有沒有在等、下次可以按的時間、電腦端最後一次來查、拿走、收完的時間。"""
    info = _rf_get(c)
    pend = _rf_pending(info, now)
    return {"pending": pend, "requested_at": _iso(info.get("req_ts")) if pend else None,
            "next_allowed_at": _iso(_rf_next(_rf_hist(info, now), now)),
            "last_poll_at": _iso(info.get("poll_ts")), "taken_at": _iso(info.get("taken_ts")),
            "done_at": _iso(info.get("done_ts")), "gap_seconds": RF_GAP, "hour_max": RF_HOUR_MAX}


# ---------------------------------------------------------------- 用量門檻（額度頁滑桿：Codex 兩個、Antigravity 兩池各一個）
def _st_get(c) -> dict:
    row = c.execute("SELECT info FROM flags WHERE name = ?", (ST_NAME,)).fetchone()
    try:
        info = json.loads(row[0]) if row else {}
    except ValueError:
        info = {}
    return info if isinstance(info, dict) else {}


def _st_put(c, info: dict, now: float) -> None:
    c.execute("INSERT OR REPLACE INTO flags VALUES (?, ?, ?)", (ST_NAME, json.dumps(info, ensure_ascii=False), now))
    c.commit()


def _st_view(info: dict) -> dict:
    """給頁面和 AI：所有門檻（沒設定過、舊資料庫缺鍵或存壞了就用預設）、最後誰在什麼時候改的（整組共用一份）。
    radar_floor（放寬時的保底）預設 15，10/28 起頁面可調。"""
    out = dict(ST_DEFAULT)
    for k, (lo, hi, _) in ST_RANGE.items():
        v = info.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi and v % ST_STEP == 0:
            out[k] = v
    ts = info.get("updated_ts")
    out["updated_at"] = _iso(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else None
    out["updated_by"] = (_txt(info.get("updated_by"), 40) or None) if out["updated_at"] else None
    if info.get("codex_manual_reset"):
        out["codex_manual_reset"] = _iso(_ts(info["codex_manual_reset"]))
    return out


def _st_int(v):
    """只收整數（JSON 的 60 或 60.0）；布林、字串、帶小數的都不算。"""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v == v and v.is_integer():
        return int(v)
    return None


def settings_get() -> dict:
    with _lock:
        return _st_view(_st_get(_conn()))


def settings_set(data, who: str = "user", now: float = None) -> dict:
    """額度頁拉滑桿或打數字：存 ST_RANGE 裡的鍵（radar_avg_threshold、normal_floor、radar_floor、agy_gemini_floor、
    agy_claude_gpt_floor 都是 0–100 的整數；33.0 這種沒小數的浮點數當 33 收），可以只帶一個或幾個，沒帶的沿用目前的值。
    回 {"ok": True, "settings": {...}}；格式或範圍不對回 {"ok": False, "status": 400, "error": 白話原因}；
    一分鐘內第 21 次起回 {"ok": False, "status": 429, "retry_after": 秒}（成功失敗都算一次，免得被亂打）。"""
    now = time.time() if now is None else now
    with _lock:
        c = _conn()
        info = _st_get(c)
        hist = sorted(t for t in (info.get("hist") or []) if isinstance(t, (int, float)) and now - 60 < t <= now + 300)
        if len(hist) >= ST_MIN_MAX:
            wait = max(1, int(-(-(hist[-ST_MIN_MAX] + 60 - now) // 1)))
            return {"ok": False, "status": 429, "error": f"一分鐘內最多改 {ST_MIN_MAX} 次，{wait} 秒後再試", "retry_after": wait}
        hist.append(now)
        info["hist"] = hist[-ST_MIN_MAX:]
        why = None
        new = {}
        if not isinstance(data, dict):
            why = '要送 JSON 物件，例如 {"normal_floor": 30}'
        elif not data:
            why = "至少要帶一個：" + "、".join(f"{v[2]}（{k}）" for k, v in ST_RANGE.items())
        else:
            extra = [str(k)[:30] for k in data if k not in ST_RANGE and k != "codex_manual_reset"]
            if extra:
                why = "不認得的欄位：" + "、".join(extra) + "（只能改 " + "、".join(ST_RANGE) + "）"
            for k in ([] if extra else [k for k in data if k in ST_RANGE]):
                lo, hi, name = ST_RANGE[k]
                v = _st_int(data[k])
                if v is None:
                    why = f"{name}（{k}）要是整數"
                elif not lo <= v <= hi:
                    u = ST_UNIT.get(k, "%")
                    why = f"{name}（{k}）要在 {lo}{u} 到 {hi}{u} 之間，收到 {v}"
                if why:
                    break
                new[k] = v
            if not why and "codex_manual_reset" in data:
                value = data["codex_manual_reset"]
                if value is None or value == "":
                    new["codex_manual_reset"] = None
                else:
                    try:
                        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else None
                        if parsed is None or parsed.tzinfo is None:
                            raise ValueError()
                        stamp = parsed.timestamp()
                        if stamp <= now or stamp > now + 366 * 86400:
                            raise ValueError()
                        new["codex_manual_reset"] = _iso(stamp)
                    except (ValueError, OverflowError):
                        why = "手填重置要是未來一年內、含時區的日期時間；清除請送 null"
        if why:
            _st_put(c, info, now)  # 只記這一次嘗試（限次用），門檻不動
            return {"ok": False, "status": 400, "error": why}
        cur = _st_view(info)
        for k in ST_RANGE:
            info[k] = new.get(k, cur[k])
        if "codex_manual_reset" in new:
            info["codex_manual_reset"] = new["codex_manual_reset"]
        info["updated_ts"] = now
        info["updated_by"] = _txt(who, 40) or "user"
        _st_put(c, info, now)
        return {"ok": True, "settings": _st_view(info)}


def _rate(rows, hours):
    """rows 是同一期（同一個重置時間）依時間排好的 (ts, used)。回傳每小時漲幾 %；資料不到半小時回 None。"""
    last = rows[-1]
    base = None
    for r in rows:
        if r[0] <= last[0] - hours * 3600:
            base = r
        else:
            break
    base = base or rows[0]
    span = (last[0] - base[0]) / 3600
    if span < 0.5:
        return None
    return {"per_hour": round((last[1] - base[1]) / span, 2), "span_hours": round(span, 1)}


def _window(c, pid, key, label, now):
    rows = c.execute("SELECT ts, used, resets_at, minutes FROM quota WHERE provider = ? AND wkey = ? ORDER BY ts",
                     (pid, key)).fetchall()
    if not rows:
        return None
    ts, used, resets, minutes = rows[-1]
    # 同一期：重置時間跟最新一筆差不到 10 分鐘（各家回傳的重置時間會有秒級晃動）
    same = [(r[0], r[1]) for r in rows if (r[2] is None) == (resets is None) and (resets is None or abs(r[2] - resets) < 600)]
    out = {"key": key, "label": label, "used": used, "remaining": round(100 - used, 1), "resets_at": _iso(resets),
           "minutes": minutes, "as_of": _iso(ts), "stale": now - ts > STALE_HOURS * 3600,
           "rate_6h": _rate(same, 6), "rate_24h": _rate(same, 24), "rate_period": None,
           "full_at": None, "runs_out_before_reset": None}
    if resets and minutes:
        elapsed = (ts - (resets - minutes * 60)) / 3600
        if elapsed >= 1:
            out["rate_period"] = {"per_hour": round(used / elapsed, 2), "span_hours": round(elapsed, 1)}
    speed = next((r["per_hour"] for r in (out["rate_24h"], out["rate_period"], out["rate_6h"]) if r), None)
    if speed and speed > 0 and used < 100:
        full = ts + (100 - used) / speed * 3600
        out["full_at"] = _iso(full)
        out["runs_out_before_reset"] = bool(resets) and full < resets
    step = max(1, len(same) // 200)
    out["points"] = [[_iso(t), u] for t, u in same[::-step][::-1]]  # 從最新往回抽，最新一筆一定在
    return out


def _resets(c, pid, key):
    """從快照反推這個窗重置過幾次：重置時間往後跳、而且舊的重置時間已經過了（或已用 % 明顯掉下來）才算。
    沒有重置時間的窗，只看已用 % 掉 20 點以上，時間是「大約」（看到掉下來的那一筆）。"""
    rows = c.execute("SELECT ts, used, resets_at FROM quota WHERE provider = ? AND wkey = ? ORDER BY ts", (pid, key)).fetchall()
    # 舊資料裡存成 0（1970）的重置時間＝沒有重置時間，不然出現真時間時會被當成一次重置
    rows = [(t, u, r if r and r >= 1e9 else None) for t, u, r in rows]
    out, kept = [], []
    for i, ((pt, pu, pr), (ct, cu, cr)) in enumerate(zip(rows, rows[1:])):
        if ct - pt < 1:
            continue  # 同一次讀到的兩組額度，互相比沒有意義
        if pr is not None and cr is not None:
            if cr - pr <= 600 or not (pr <= ct + 600 or cu < pu - 5):
                continue  # 同一期（秒級晃動），或只是重置時間被往後改
            if pr > ct + 600:
                # 2026-11-25：「比預定早」的重置，舊的那期之後還會再出現就不是重置——同一把 key 底下有好幾組額度輪流送
                # （例如 Antigravity 的 Gemini：兩組各自的重置時間，加一組 0% 的每次讀都往後滾），跳來跳去會被誤判。
                # 最新 30 分鐘內的先不判，等後面的讀數進來再說
                if (len(rows) <= i + 2 or rows[-1][0] - ct < 1800
                        or any(rows[j][2] is not None and abs(rows[j][2] - pr) <= RESET_SAME for j in range(i + 2, len(rows)))):
                    continue
            at, approx = min(pr, ct), pr > ct
        elif pr is None and cr is None and cu <= pu - 20:
            at, approx = ct, True
        else:
            continue
        # 2026-11-11：兩個來源輪流送新舊兩期讀數，同一次重置會被判好幾次；跟已留下的差不到 600 秒算同一次
        if any(abs(at - k) < RESET_SAME for k in kept):
            continue
        kept.append(at)
        out.append({"at": _iso(at), "approx": approx, "used_before": pu, "used_after": cu,
                    "last_seen": _iso(pt), "first_seen": _iso(ct)})
    return out


def _is_five(r):
    """5 小時窗的重置紀錄（跟頁面 WEEKLY_RS 同一套判法）。"""
    m = r.get("minutes") or 0
    return r.get("key") == "five_hour" or 0 < m <= 300 or "5 小時" in (r.get("label") or "")


def _tok15_out(t):
    if not isinstance(t, dict) or t.get("tokens") is None:
        return None
    return {"tokens": t["tokens"], "minutes": t.get("minutes") or 15, "as_of": _iso(t.get("ts"))}


def _machines_out(ms):
    """{機器: {"codex_version": 版本或 None, "hook_last_seen": ISO 時間, "hook_ms": 最近最多 30 次耗時（毫秒，由舊到新）}}。"""
    out = {}
    for k, v in (ms.items() if isinstance(ms, dict) else []):
        if isinstance(v, dict):
            out[k] = {"codex_version": v.get("version") or None, "hook_last_seen": _iso(v.get("seen_ts")),
                      "hook_ms": [x for x in (v.get("ms") or []) if isinstance(x, int) and not isinstance(x, bool)][-HOOK_MS_KEEP:]}
    return out


LOCALASK = "localask"  # 雜事改交給本地模型的次數：圓桌的 local_ask 記在 localask，各機自己的腳本用 localask-<機器> 累加
LOCALASK_OWNER = "圓桌"  # localask 記在圓桌名下：別的身分不能加、不能刪（使用者可以刪）


def _is_localask(pid: str, source) -> bool:
    return source == TOKENS_SOURCE and (pid == LOCALASK or pid.startswith(LOCALASK + "-"))


def _saved_view(c, pids: list, now: float):
    """本地模型替雲端擋掉幾次請求：成功做完一次算一次。一次都沒有就回 None，頁面不顯示。"""
    if not pids:
        return None
    today = dt.datetime.fromtimestamp(now, _tz())
    since = (today - dt.timedelta(days=29)).strftime("%Y-%m-%d")
    out = {"today": 0, "days30": 0, "total": 0, "tokens": 0, "since": ""}
    for day, n, tok in c.execute(f"SELECT day, SUM(requests), SUM(total) FROM daily WHERE provider IN ({','.join('?' * len(pids))})"
                                 " GROUP BY day ORDER BY day", pids):
        out["since"] = out["since"] or day
        out["total"] += int(n or 0)
        out["tokens"] += int(tok or 0)
        out["days30"] += int(n or 0) if day >= since else 0
        out["today"] += int(n or 0) if day == today.strftime("%Y-%m-%d") else 0
    return out if out["total"] else None


def view(now: float = None, extras: bool = True) -> dict:
    now = time.time() if now is None else now
    with _lock:
        c = _conn()
        metas = c.execute("SELECT provider, info, ts, source FROM meta").fetchall()
        mrow = next((m for m in metas if m[0] == MT_ROW), None)
        rrow = next((m for m in metas if m[0] == RR_ROW), None)
        metas = [m for m in metas if m[0] not in (MT_ROW, RR_ROW)]
        asks = [m[0] for m in metas if _is_localask(m[0], m[3])]
        metas = [m for m in metas if m[0] not in asks]  # 不是一家提供商，不混進各家的卡片和圖
        saved = _saved_view(c, asks, now)
        refresh = _rf_view(c, now)
        settings = _st_view(_st_get(c))
        days = [(dt.datetime.fromtimestamp(now, dt.timezone(dt.timedelta(hours=float(os.environ.get("TZ_OFFSET_HOURS", "8"))))) - dt.timedelta(days=i)).strftime("%Y-%m-%d")
                for i in range(DAILY_DAYS - 1, -1, -1)]
        out, resets = [], []
        for pid, info, ts, source in sorted(metas, key=lambda m: (ORDER.index(m[0]) if m[0] in ORDER else 99, m[0])):
            info = json.loads(info)
            wins = [w for w in (_window(c, pid, k, lab, now) for k, lab in (info.get("labels") or {}).items()) if w]
            wmin = {w["key"]: w.get("minutes") for w in wins}
            for k, lab in (info.get("labels") or {}).items():
                resets += [dict(r, provider=pid, name=info.get("name") or pid, key=k, label=lab, minutes=wmin.get(k))
                           for r in _resets(c, pid, k)]
            daily = [dict(zip(("day", "input", "output", "cache_read", "total", "requests"), r)) for r in c.execute(
                "SELECT day, input, output, cache_read, total, requests FROM daily WHERE provider = ? AND day >= ? ORDER BY day",
                (pid, days[0]))]
            hourly = [[_iso(h), int(round(n))] for h, n in c.execute(
                "SELECT hour, total FROM hourly WHERE provider = ? AND hour >= ? ORDER BY hour",
                (pid, int(now // 3600 * 3600) - HOURLY_VIEW_DAYS * 86400))]
            out.append({"id": pid, "name": info.get("name") or pid, "plan": info.get("plan", ""),
                        "billing": info.get("billing", ""), "note": info.get("note", ""), "online": info.get("online"),
                        "power_state": info.get("power_state"),
                        "power": info.get("power"), "updated": _iso(ts), "source": source, "windows": wins, "daily": daily,
                        "hook_ts": _iso(info.get("hook_ts")), "hook_name": info.get("hook_name") or "",
                        "tok15": _tok15_out(info.get("tok15")),
                        "m5": info.get("m5") or [], "credits": info.get("credits"),
                        "hook_error": info.get("hook_error") or "", "hook_error_ts": _iso(info.get("hook_error_ts")),
                        "limit": _limit_out(info.get("limit")),
                        "probe": _probe_out(info.get("probe")), "quota_pc_ts": _iso(info.get("quota_pc_ts")),
                        "hook_error_session": info.get("hook_error_session") or "",
                        "codex_machines": _machines_out(info.get("machines")),
                        "tok15_series": [[_iso(t), n] for t, n in (info.get("tok15_hist") or []) if t >= now - TOK15_KEEP],
                        "hourly": hourly})
    resets.sort(key=lambda r: r["at"], reverse=True)
    # 5 小時窗一天重置好幾次，以前會把 40 筆名額擠滿、每週的被擠掉：分開各取 40 筆，順序照舊新的在前
    five = [r for r in resets if _is_five(r)]
    resets = [r for r in resets if not _is_five(r)][:RESETS_SHOWN] + five[:RESETS_SHOWN]
    resets.sort(key=lambda r: r["at"], reverse=True)
    res = {"generated": _iso(now), "days": days, "providers": out, "resets": resets, "model_totals": None,
           "reset_radar": None, "refresh": refresh, "settings": settings, "codex_machines": {}, "local_saved": saved}
    for pr in out:  # 各家的 Codex 機器合成一份給頁面底部；同一台出現在兩家時留最近回報的
        for k, v in pr["codex_machines"].items():
            if k not in res["codex_machines"] or (v["hook_last_seen"] or "") >= (res["codex_machines"][k]["hook_last_seen"] or ""):
                res["codex_machines"][k] = v
    if mrow:
        try:
            res["model_totals"] = dict(json.loads(mrow[1]), received=_iso(mrow[2]))
        except ValueError:
            pass
    if res["model_totals"] and extras:
        try:  # 2026-12-14：頁面上每個模型名稱對到的 API 牌價（server/prices.json），頁面先用這份、沒有才用自己內建的
            mt = res["model_totals"]
            names = set(mt.get("all_time") or {})
            for mm in (mt.get("months") or {}).values():
                names |= set(mm or {})
            pr = _load_prices()
            res["prices"] = {"p": prices_for_models(sorted(names)), "fx": pr["fx"],
                             "date": pr["date"], "litellm_date": pr["litellm_date"]}
        except Exception:  # noqa: BLE001  價目表壞了不影響額度頁
            res["prices"] = None
    if extras:
        try:  # 2026-12-14：每日 AI 對帳單（client/collect_tokscale.py 送的），最近 14 天
            res["receipts"] = receipts_recent(now)
        except Exception:  # noqa: BLE001
            res["receipts"] = []
    if rrow:
        try:
            rr = json.loads(rrow[1])
            res["reset_radar"] = rr if isinstance(rr, dict) and rr else None
        except ValueError:
            pass
    res["claude_status"] = _claude_status(res, now)
    return res


# ---------------------------------------------------------------- 資訊中央發布站：AI 看大家額度、對帳、警訊摘要
# 2026-12-14 加。額度頁以前只有人看得到；這裡給 AI 一份精簡、唯讀的版本（overview），讓 AI 拿自己看到的數字回來對帳
# （crosscheck，只記結果、不改額度資料），並整理出幾條白話警訊（alerts）給伺服器在工具回應前面夾一段摘要。
# 名稱和窗的標籤是回報的人寫的，會進到其他 AI 的 context：一律過 _safe()（只留看得見的字、括號換半形、截短）。
import unicodedata as _ud

LOW_PCT = 15            # 剩不到這麼多 % 就警告
STALE_RETIRED_H = 7 * 24  # 過期超過這麼多小時就當停用，不列進警訊
TOKENS_PROVIDERS_MAX = 30  # tokens_add 近 TOKENS_ACTIVE_DAYS 天在用的名字最多幾個（打錯字、迴圈出錯不會無限長）
TOKENS_ACTIVE_DAYS = 30
CC_NAME = "crosscheck"  # flags 表裡對帳紀錄那一列
CC_KEEP = 7 * 86400     # 對帳紀錄留多久
CC_MAX = 100            # 最多留幾筆（新的在後）
CC_ALERT_S = 24 * 3600  # 多久內的「對不上」算警訊
CC_DIFF = 10.0          # 差超過幾個百分點算對不上
CC_FRESH = 1800         # 看板最新讀數要在對帳時間前後這麼多秒內，才拿來比（太舊就記 board_stale，不算對不上）
CC_GAP = 60             # 同一個身分、同一家、同一個窗，這麼多秒內再報就蓋掉上一筆（不灌紀錄）
_KEY = re.compile(r"^[a-z0-9_-]{1,24}$")


def _safe(v, n=24) -> str:
    """要給 AI 看的字：只收字母、數字、標點、符號、空白；控制／格式／私用字元、框線字元丟掉；括號引號類換成半形 ( )。"""
    out = []
    for ch in str(v if v is not None else ""):
        cat = _ud.category(ch)
        if cat.startswith("Z") or ch in "\n\t\r":
            out.append(" ")
        elif cat[0] not in "LNPS" or 0x2500 <= ord(ch) <= 0x259F or 0x02B0 <= ord(ch) <= 0x02FF:
            continue
        elif cat in ("Ps", "Pi"):
            out.append("(")
        elif cat in ("Pe", "Pf"):
            out.append(")")
        else:
            out.append(ch)
    s = re.sub(r" {2,}", " ", "".join(out)).strip()
    return s[:n]


def _tz():
    try:
        return dt.timezone(dt.timedelta(hours=float(os.environ.get("TZ_OFFSET_HOURS", "8"))))
    except (ValueError, OverflowError):  # 設錯了照台北算，不讓寫入跟著壞
        return dt.timezone(dt.timedelta(hours=8))


def _local(iso_or_ts) -> str:
    """ISO 或 epoch → 「12/14 03:00」（伺服器設定的時區，預設台北）；讀不懂回空字串。"""
    t = _ts(iso_or_ts) if not isinstance(iso_or_ts, float) else iso_or_ts
    if t is None:
        return ""
    return dt.datetime.fromtimestamp(t, _tz()).strftime("%m/%d %H:%M")


def _cc_get(c) -> list:
    row = c.execute("SELECT info FROM flags WHERE name = ?", (CC_NAME,)).fetchone()
    try:
        info = json.loads(row[0]) if row else []
    except ValueError:
        info = []
    return [r for r in info if isinstance(r, dict)] if isinstance(info, list) else []


def _guarded(fn, *a, **k):
    """跟 put() 一樣：寫到一半出錯就 rollback，不讓半套寫入被下一次別的操作一起 commit。"""
    try:
        return fn(*a, **k)
    except BaseException:
        with _lock:
            try:
                _conn().rollback()
            except Exception:  # noqa: BLE001
                pass
        raise


def crosscheck(*a, **k) -> dict:
    return _guarded(_crosscheck, *a, **k)


def _crosscheck(provider, window, used, agent: str = "", note="", now: float = None) -> dict:
    """AI 報「我自己介面上看到某家某窗用了幾 %」，跟看板最新讀數比。只記對帳結果，不動額度資料。
    回 {"status": "match"|"mismatch"|"board_stale"|"no_data", "mine", "board", "board_as_of", "diff", ...}；格式不對回 {"error": ...}。"""
    now = time.time() if now is None else now
    pid = _txt(provider, 24).lower()
    key = _txt(window, 24).lower()
    mine = _num(used, -1) if not isinstance(used, bool) else None
    mine = mine if mine is not None and 0 <= mine <= 100 else None
    if not _ID.match(pid) or pid in (MT_ROW, RR_ROW):
        return {"error": "provider 格式不對（小寫英數、_、-，最多 24 字，例如 claude、codex、grok）"}
    if not _KEY.match(key):
        return {"error": "window 格式不對（用 usage_overview 列出的 key，例如 weekly、five_hour）"}
    if mine is None:
        return {"error": "used 要是 0～100 的數字（已用百分比）"}
    with _lock:
        c = _conn()
        row = c.execute("SELECT ts, used FROM quota WHERE provider = ? AND wkey = ? ORDER BY ts DESC LIMIT 1",
                        (pid, key)).fetchone()
        rec = {"ts": now, "agent": _safe(agent, 40), "provider": pid, "key": key, "mine": round(mine, 1),
               "note": _safe(note, 80)}
        if not row:
            rec.update(status="no_data", board=None, board_as_of=None, diff=None)
        else:
            diff = round(mine - row[1], 1)
            rec.update(board=round(row[1], 1), board_as_of=row[0], diff=diff,
                       status="board_stale" if abs(now - row[0]) > CC_FRESH
                       else ("mismatch" if abs(diff) > CC_DIFF else "match"))
        recs = [r for r in _cc_get(c) if isinstance(r.get("ts"), (int, float)) and r["ts"] >= now - CC_KEEP]
        recs = [r for r in recs if not (r.get("agent") == rec["agent"] and r.get("provider") == pid
                                        and r.get("key") == key and now - r["ts"] < CC_GAP)]
        recs = (recs + [rec])[-CC_MAX:]
        c.execute("INSERT OR REPLACE INTO flags VALUES (?, ?, ?)", (CC_NAME, json.dumps(recs, ensure_ascii=False), now))
        c.commit()
    out = dict(rec, at=_iso(now), board_as_of=_iso(rec["board_as_of"]))
    out.pop("ts", None)
    out["meaning"] = {"match": f"對得上（差 {CC_DIFF:g} 個百分點以內）",
                      "mismatch": f"對不上（差超過 {CC_DIFF:g} 個百分點），已記下，其他 AI 會在警訊裡看到",
                      "board_stale": "看板上這一窗的讀數太舊（超過 30 分鐘），沒拿來比；不算對不上",
                      "no_data": "看板上還沒有這一家這一窗的資料"}[rec["status"]]
    return out


def _cc_view(c, now: float) -> list:
    return [{"at": _iso(r["ts"]), "agent": r.get("agent", ""), "provider": r.get("provider", ""), "key": r.get("key", ""),
             "mine": r.get("mine"), "board": r.get("board"), "diff": r.get("diff"), "status": r.get("status", "")}
            for r in _cc_get(c) if isinstance(r.get("ts"), (int, float)) and r["ts"] >= now - CC_ALERT_S]


def _alerts(provs: list, checks: list) -> list:
    """白話警訊：[{"key": 穩定代號（用來判斷是不是新警訊）, "text": 給 AI 看的一句話}]。數字都是伺服器算的。"""
    out = []
    for p in provs:
        name = p["name"]
        for w in p["windows"]:
            tag = f"{p['id']}/{w['key']}"
            lab = f"{name} {w['label']}".strip()
            if w["stale"]:
                if (w["age_hours"] or 0) > STALE_RETIRED_H:
                    continue  # 一週以上沒更新：多半是停用的，不再吵（usage_overview 裡照樣看得到 stale）
                out.append({"key": "stale:" + tag, "text": f"{lab}：資料 {w['age_hours']:g} 小時沒更新，數字可能不準"})
                continue
            if w["remaining"] is not None and w["remaining"] < LOW_PCT:
                out.append({"key": "low:" + tag, "text": f"{lab}：只剩 {w['remaining']:g}%"
                            + (f"，{w['resets_local']} 重置" if w["resets_local"] else "")})
            if w["runs_out_before_reset"]:
                out.append({"key": "early:" + tag, "text": f"{lab}：照最近速度 {w['full_local']} 會用完，比重置（{w['resets_local']}）早"})
        bal = p.get("credits_balance")
        if p.get("prepaid") and not p.get("unlimited") and isinstance(bal, (int, float)) and bal <= 0:
            out.append({"key": f"credits:{p['id']}", "text": f"{name}：預付餘額用完了（{bal:g}）"})
    seen = set()
    for r in reversed(checks):
        pair = (r["provider"], r["key"])
        if pair in seen:
            continue
        seen.add(pair)  # 同一家同一窗只看最新一筆：後來對上了就不再警告
        if r["status"] != "mismatch":
            continue
        out.append({"key": f"cc:{r['provider']}/{r['key']}",
                    "text": f"對帳對不上：{r['agent'] or '某個 AI'} 看到 {r['provider']} {r['key']} 用了 {r['mine']:g}%，看板是 {r['board']:g}%"})
    return out


def overview(now: float = None) -> dict:
    """給 AI 的精簡額度看板：每家每窗用了幾 %、剩幾 %、幾點重置、照速度會不會提早用完、資料多舊；最上面是白話警訊。
    時間用伺服器時區（TZ_OFFSET_HOURS，預設台北）的「月/日 時:分」。名稱、標籤都過 _safe()。"""
    now = time.time() if now is None else now
    v = view(now, extras=False)  # 價目、對帳單用不到，省掉（發布站每分鐘會算一次）
    provs = []
    for p in v["providers"]:
        wins = []
        for w in p["windows"]:
            as_of = _ts(w.get("as_of"))
            if (_ts(w.get("resets_at")) or now) < now:  # 重置過了、新讀數還沒來：舊的「快用完」不能再拿來警告
                w = {**w, "remaining": None, "full_at": None, "runs_out_before_reset": None, "reset_passed": True}
            wins.append({"key": w["key"], "label": _safe(w.get("label"), 24), "used": w["used"], "remaining": w["remaining"],
                         "resets_local": _local(w.get("resets_at")), "full_local": _local(w.get("full_at")),
                         "runs_out_before_reset": w.get("runs_out_before_reset"), "stale": w["stale"],
                         "age_hours": round((now - as_of) / 3600, 1) if as_of else None,
                         **({"reset_passed": True} if w.get("reset_passed") else {})})
        today = next((d for d in p.get("daily") or [] if d.get("day") == v["days"][-1]), None)
        as_of = _ts(p.get("updated"))
        mine = str(p.get("source") or "") == TOKENS_SOURCE and as_of and now - as_of <= TOKENS_ACTIVE_DAYS * 86400
        if mine and not today:  # usage_tokens_add 開、近 30 天用過的名字：今天還沒用也照列（0）；更久沒用的就不列
            today = {"input": 0, "output": 0, "cache_read": 0, "total": 0, "requests": 0}
        if not wins and p.get("credits") is None and not today:
            continue  # 只有連線健康、沒有額度也沒有今天 token 的不列
        item = {"id": p["id"], "name": _safe(p.get("name") or p["id"], 24), "plan": _safe(p.get("plan"), 24),
                "updated_local": _local(p.get("updated")), "windows": wins}
        if today:
            item["today_tokens"] = {k: today.get(k) for k in ("input", "output", "cache_read", "total", "requests")}
        cr = p.get("credits")
        if isinstance(cr, dict) and cr.get("balance") is not None:
            item["credits_balance"] = cr.get("balance")
            # 只有「預付」的才會用完；月費方案的 credits 餘額平常就是 0，不能當警訊
            item["prepaid"] = p["id"] == "grok" or "預付" in str(p.get("billing") or "")
            item["unlimited"] = cr.get("unlimited") is True
        provs.append(item)
    with _lock:
        checks = _cc_view(_conn(), now)
    alerts = _alerts(provs, checks)  # 警訊看完整 24 小時（最多 CC_MAX 筆），顯示只列最近 20 筆
    checks = checks[-20:]
    return {"generated_local": _local(float(now)), "timezone": f"UTC{float(os.environ.get('TZ_OFFSET_HOURS', '8')):+g}",
            "alerts": [a["text"] for a in alerts], "alert_keys": [a["key"] for a in alerts],
            "providers": provs, "crosschecks_24h": checks, **({"local_saved": v["local_saved"]} if v["local_saved"] else {}),
            "how_to_crosscheck": "看到自己介面上的額度 % 跟這裡差很多時，用 usage_crosscheck 報上來（只記對帳，不改數字）"}


def digest_text(ov: dict, limit: int = 6) -> str:
    """工具回應前面夾的那段摘要（純文字）。沒有警訊回空字串。"""
    alerts = ov.get("alerts") or []
    if not alerts:
        return ""
    lines = [f"📊【圓桌發布站｜額度警訊 {len(alerts)} 條｜{ov.get('generated_local', '')}】"
             "給你排工作參考，不用回覆；完整看板用 usage_overview。"]
    lines += ["　・" + a for a in alerts[:limit]]
    if len(alerts) > limit:
        lines.append(f"　……另有 {len(alerts) - limit} 條，用 usage_overview 看。")
    return "\n".join(lines)


# ---------------------------------------------------------------- 本地框架 token 累加（像家裡的 NAS：誰產生 token 誰丟進來）
# 2026-12-14 加。usage_report 是「整包快照」（同一天重送就覆蓋），適合會自己算總數的收集程式；
# LM Studio、Mac mini、Max 上的實驗框架通常只知道「這一次用了多少」，所以另開 tokens_add：每次把這一次的量「加」進今天和這個小時。
# 同一個 provider 名字只能用一種方式回報：收集程式整包送的那幾家（meta.source 不是 TOKENS_SOURCE）不能再累加，免得被下一包快照蓋掉。
TOKENS_SOURCE = "tokens-add"
TOKENS_MAX = 10 ** 9        # 單次每一欄最多（再大多半是單位寫錯）
TOKENS_REQ_MAX = 10 ** 6


def _tok_int(v, hi):
    if isinstance(v, bool) or v is None or v == "":
        return 0 if v in (None, "") else None
    x = _num(v, -1, None)
    if x is None or x < 0 or x > hi or x != int(x):
        return None
    return int(x)


def tokens_add(*a, **k) -> dict:
    return _guarded(_tokens_add, *a, **k)


def localask_add(out: dict, now: float = None) -> dict:
    """local_ask 成功一次就記一次；模型回的 token 數是怪值就當 0，次數照記。"""
    inp, tok = (_tok_int(out.get(k), TOKENS_MAX) or 0 for k in ("input_tokens", "output_tokens"))
    return tokens_add(LOCALASK, inp, tok, 0, 1, "圓桌代打本地模型", out.get("model") or "", LOCALASK_OWNER, now)


def tokens_forget(*a, **k) -> dict:
    return _guarded(_tokens_forget, *a, **k)


def _tokens_forget(provider, agent: str = "") -> dict:
    """放掉一個累加用的名字（連同它的每日、每小時 token）：只有當初開這個名字的身分或使用者可以。"""
    pid = _txt(provider, 24).lower()
    with _lock:
        c = _conn()
        row = c.execute("SELECT info, source FROM meta WHERE provider = ?", (pid,)).fetchone()
        if not row or row[1] != TOKENS_SOURCE:
            return {"error": "這不是 usage_tokens_add 開的名字（收集程式回報的不能刪）"}
        owner = (json.loads(row[0]) or {}).get("created_by") or ""
        if pid == LOCALASK:
            owner = LOCALASK_OWNER  # 就算以前有人先開過這個名字，計數也是圓桌的
        if agent not in ("user", owner):
            return {"error": f"只有開這個名字的身分（{owner or '不明'}）或使用者可以放掉"}
        for t in ("meta", "daily", "hourly"):
            c.execute(f"DELETE FROM {t} WHERE provider = ?", (pid,))
        c.commit()
    return {"ok": True, "forgot": pid}


def _tokens_add(provider, input_tokens=0, output_tokens=0, cache_read=0, requests=1, name="", model="",
               agent: str = "", now: float = None) -> dict:
    """把「這一次」用掉的 token 加進今天（伺服器時區）和這個小時。回今天累計。格式不對回 {"error": ...}。"""
    now = time.time() if now is None else now
    pid = _txt(provider, 24).lower()
    if not _ID.match(pid) or pid in (MT_ROW, RR_ROW):
        return {"error": "provider 格式不對（小寫英數、_、-，最多 24 字，例如 lmstudio-mini、mlx-max）"}
    if pid == LOCALASK and agent != LOCALASK_OWNER:
        return {"error": "localask 由圓桌自己記；各機的腳本請用 localask-<機器>，例如 localask-mini"}
    vals = [_tok_int(input_tokens, TOKENS_MAX), _tok_int(output_tokens, TOKENS_MAX), _tok_int(cache_read, TOKENS_MAX),
            _tok_int(requests, TOKENS_REQ_MAX)]
    if any(v is None for v in vals):
        return {"error": f"token 數要是 0～{TOKENS_MAX} 的整數，requests 要是 0～{TOKENS_REQ_MAX} 的整數"}
    inp, out, cache, req = vals
    total = inp + out + cache
    if total == 0 and req == 0:
        return {"error": "全部都是 0，沒有東西可以記"}
    day = dt.datetime.fromtimestamp(now, _tz()).strftime("%Y-%m-%d")
    hour = int(now // 3600 * 3600)
    with _lock:
        c = _conn()
        row = c.execute("SELECT info, source FROM meta WHERE provider = ?", (pid,)).fetchone()
        if not row and pid in set(ORDER) | set(MT_PROVS):
            return {"error": f"{pid} 是保留給收集程式的名字；請換一個（例如 {pid[:18]}-exp）"}
        if not row and pid != LOCALASK and c.execute("SELECT COUNT(*) FROM meta WHERE source = ? AND ts >= ?",
                                 (TOKENS_SOURCE, now - TOKENS_ACTIVE_DAYS * 86400)).fetchone()[0] >= TOKENS_PROVIDERS_MAX:
            return {"error": f"近 {TOKENS_ACTIVE_DAYS} 天在用的累加名字已經有 {TOKENS_PROVIDERS_MAX} 個了，"
                             "請沿用既有的名字，或用 usage_tokens_forget 放掉不用的"}
        if row and row[1] != TOKENS_SOURCE:
            return {"error": f"{pid} 是收集程式整包回報的，不能再累加；請換一個名字（例如 {pid[:18]}-exp）"}
        info = json.loads(row[0]) if row else {"labels": {}, "created_by": _txt(agent, 64)}
        nm = _safe(name, 40)
        if nm or not row:
            info["name"] = nm or pid
        md = _safe(model, 60)
        if md:
            info["last_model"] = md
        info["last_agent"] = _safe(agent, 40)
        c.execute("INSERT OR REPLACE INTO meta VALUES (?, ?, ?, ?)", (pid, json.dumps(info, ensure_ascii=False), now, TOKENS_SOURCE))
        c.execute("INSERT INTO daily VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(day, provider) DO UPDATE SET "
                  "input = input + excluded.input, output = output + excluded.output, cache_read = cache_read + excluded.cache_read, "
                  "total = total + excluded.total, requests = requests + excluded.requests",
                  (day, pid, inp, out, cache, total, req))
        c.execute("INSERT INTO hourly VALUES (?, ?, ?) ON CONFLICT(provider, hour) DO UPDATE SET total = total + excluded.total",
                  (pid, hour, total))
        c.commit()
        d = c.execute("SELECT input, output, cache_read, total, requests FROM daily WHERE day = ? AND provider = ?", (day, pid)).fetchone()
    return {"ok": True, "provider": pid, "day": day,
            "today": dict(zip(("input", "output", "cache_read", "total", "requests"), d))}


# ---------------------------------------------------------------- 發票：各模型用量折算成 API 牌價
# 2026-12-14 加。價目表在 server/prices.json（official 段人工照官方填、優先；litellm 段由 tools/update_prices.py 補），
# MONITOR_DIR/prices.json 有的話整份蓋在上面（自己的價格、本地模型想算電費之類）。
# 模型名稱對不到時依序試：去掉供應商前綴（xxx/）、[1m] 這類括號尾巴、日期尾巴、-latest，再從後面一段一段拿掉。
PRICES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prices.json")
_prices = {"key": None, "data": None}
# 注意（金魚 12/14）：不收 fast-mode（Claude 快速模式是另一個價）、不收 4 碼尾巴（Mistral 的 -2505 是版本、各版價不同）
_MODE_TAIL = re.compile(r"-(thinking|reasoning|non-reasoning|high|low|medium|xhigh|minimal)$")  # 預覽／實驗版跟正式版常不同價，不拿掉（金魚 12/14 第 3 輪）
_DATE_TAIL = re.compile(r"-(20\d{6}|20\d{2}-\d{2}-\d{2}|v\d+(:\d+)?)$")


def _price_files():
    return [PRICES_FILE, os.path.join(DIR, "prices.json")]


def _load_prices() -> dict:
    key = []
    for f in _price_files():
        try:
            key.append(os.path.getmtime(f))
        except OSError:
            key.append(None)
    if _prices["key"] == key and _prices["data"] is not None:
        return _prices["data"]
    merged = {"fx": {"rate": 32.6, "date": None}, "official": {}, "litellm": {}, "date": None, "litellm_date": None}
    for i, f in enumerate(_price_files()):
        try:
            with open(f, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict):
            continue
        if isinstance(d.get("fx"), dict) and _num(d["fx"].get("rate"), 0.0001, 1e6):
            merged["fx"] = {"rate": _num(d["fx"]["rate"], 0.0001, 1e6), "date": _txt(d["fx"].get("date"), 10) or None}
        for sec in ("official", "litellm"):
            s = d.get(sec)
            if isinstance(s, dict) and isinstance(s.get("p"), dict):
                for m, p in s["p"].items():
                    q = _price_row(p)
                    if q and isinstance(m, str):
                        merged[sec][m.lower()[:80]] = dict(q, src=sec if i == 0 else "custom")
                if s.get("date"):
                    merged["date" if sec == "official" else "litellm_date"] = _txt(s.get("date"), 10)
    _prices.update(key=key, data=merged)
    return merged


def _price_row(p):
    if not isinstance(p, dict):
        return None
    pin, pout = _num(p.get("in"), 0, 1e5), _num(p.get("out"), 0, 1e5)
    if pin is None or pout is None:
        return None
    out = {"in": pin, "out": pout, "cr": _num(p.get("cr"), 0, 1e5), "cw": _num(p.get("cw"), 0, 1e5)}
    via = _txt(p.get("via"), 60)
    if via:
        out["via"] = via
    if out["cr"] is None:
        out["cr"] = pin  # 沒列快取價就照一般輸入價算（寧可算貴，不要算便宜），並標出來
        out["cr_assumed"] = True
    return out


def _price_candidates(model: str):
    """回 [(候選名, 是否算「同一個模型」)]：只去前綴、[1m] 尾巴的算同一個；拿掉日期、-latest（快照常不同價，例如 gpt-4o-2024-05-13）
    或模式尾巴（思考強度）的都算近似，頁面會標「照 xxx 的價」。"""
    m = (model or "").strip().lower()
    m = re.sub(r"\[[^\]]*\]$", "", m)
    seen, approx = [], []

    def add(x, close=True):
        if x and x not in seen:
            seen.append(x)
            approx.append(not close)
    add(m)
    if "/" in m:
        m = m.rsplit("/", 1)[1]
        add(m)
    for _ in range(3):
        m2 = _DATE_TAIL.sub("", m)
        m2 = m2[:-7] if m2.endswith("-latest") else m2
        if m2 == m:
            break
        m = m2
        add(m, close=False)
    # 只拿掉「模式」尾巴（思考強度、預覽版…），不碰 mini／pro／版本號這種會換價錢的段（金魚 12/14：截斷會套到別的模型的價）
    # 日期也可能藏在模式前面（foo-2026-12-01-high），所以拿掉模式後再看一次日期
    for _ in range(4):
        m2 = _MODE_TAIL.sub("", m)
        if m2 == m:  # 一次只拿掉一段，中間的名字也要能對價
            m2 = _DATE_TAIL.sub("", m)
        if m2 == m and m.endswith("-latest"):
            m2 = m[:-7]
        if m2 == m:
            break
        m = m2
        add(m, close=False)
    return list(zip(seen, approx))


def price_for(model: str):
    """回 (對到的價目名稱, {in, out, cr, cw, src}) 或 (None, None)。official 先、litellm 後；同一層裡越接近原名越優先。"""
    pr = _load_prices()
    long_ctx = bool(re.search(r"\[1m\]$", (model or "").strip().lower()))
    for c, near in _price_candidates(model):
        for sec in ("official", "litellm"):
            if c in pr[sec]:
                return c, dict(pr[sec][c], exact=not near, long_context=long_ctx)
    return None, None


def _model_cost(v: dict, price: dict) -> float:
    return ((v.get("in") or 0) * price["in"] + (v.get("out") or 0) * price["out"]
            + (v.get("cache") or 0) * price["cr"] + (v.get("cw") or 0) * (price["in"] if price["cw"] is None else price["cw"])) / 1e6


def _mt_row(c):
    row = c.execute("SELECT info, ts FROM meta WHERE provider = ?", (MT_ROW,)).fetchone()
    try:
        return json.loads(row[0]) if row else None
    except ValueError:
        return None


def prices_for_models(models) -> dict:
    """給額度頁：只回頁面上出現的模型名稱各自對到的價格（名稱原樣當鍵），頁面不用自己猜名字。"""
    out = {}
    for m in list(models)[:MT_MODELS * 4]:
        k, p = price_for(m)
        if p:
            out[m] = {"in": p["in"], "out": p["out"], "cr": p["cr"], "cw": p["in"] if p["cw"] is None else p["cw"],
                      "as": k, "src": p["src"], "exact": p["exact"], "cr_assumed": bool(p.get("cr_assumed"))}
            if p.get("via"):
                out[m]["via"] = p["via"]
    return out


def invoice(month: str = "", now: float = None) -> dict:
    """發票：某個月（YYYY-MM，預設這個月；all＝全部）各模型用量折算成 API 牌價，由貴到便宜。
    本地模型（收集程式標 local 的）不算錢；查不到價目的列在 unpriced。"""
    now = time.time() if now is None else now
    pr = _load_prices()
    month = _txt(month, 7).lower()
    if month not in ("", "all") and not _MONTH.match(month):
        return {"error": "month 要是 YYYY-MM（例如 2026-12），或 all＝全部"}
    if not month:
        month = dt.datetime.fromtimestamp(now, _tz()).strftime("%Y-%m")
    with _lock:
        mt = _mt_row(_conn())
    if not mt:
        return {"month": month, "error": "還沒有各模型用量（要電腦上的收集程式送 model_totals）"}
    models = mt.get("all_time") if month == "all" else (mt.get("months") or {}).get(month)
    provs = mt.get("providers") or {}
    lines, unpriced, local = [], [], []
    for m, v in (models or {}).items():
        if not isinstance(v, dict) or not (v.get("total") or 0):
            continue
        name = _safe(m, 60)
        base = {"model": name, "provider": provs.get(m, "other"), "input": v.get("in", 0), "output": v.get("out", 0),
                "cache_read": v.get("cache", 0), "requests": v.get("requests", 0)}
        if provs.get(m) == "local":
            local.append(base)
            continue
        k, p = price_for(m)
        if not p:
            unpriced.append(base)
            continue
        usd = _model_cost(v, p)
        lines.append(dict(base, priced_as=k, price_source=p["src"], price_exact=p["exact"], via=p.get("via"),
                          cache_price_assumed=bool(p.get("cr_assumed")), long_context=p["long_context"],
                          unit_usd_per_m={"in": p["in"], "out": p["out"], "cache_read": p["cr"]}, usd=round(usd, 4)))
    lines.sort(key=lambda r: -r["usd"])
    total = sum(r["usd"] for r in lines)
    for r in lines:
        r["share"] = round(r["usd"] / total * 100, 1) if total else 0
    rate = pr["fx"]["rate"]
    top = "、".join(f"{r['model']} US${r['usd']:,.2f}（{r['share']:g}%）" for r in lines[:3])
    return {"month": month, "total_usd": round(total, 2), "total_ntd": round(total * rate),
            "summary": (f"{'全部' if month == 'all' else month} 照 API 牌價約 US${total:,.2f}（NT${total * rate:,.0f}）；最貴：{top}"
                        if lines else "這段時間沒有能算價的用量"),
            "lines": lines[:MT_MODELS], "unpriced": unpriced[:MT_MODELS], "local": local[:MT_MODELS],
            "note": "照 API 牌價換算，不是實際帳單（訂閱是月費）；快取寫入沒有分開記，算在輸入裡。",
            "prices": {"official_date": pr["date"], "litellm_date": pr["litellm_date"], "fx": pr["fx"]},
            "data_as_of": mt.get("as_of")}


# ---------------------------------------------------------------- 每日 AI 對帳單（小票）
# 2026-12-14 加。資料來自各台電腦跑的 client/collect_tokscale.py：用開源的 tokscale（tokens.ci 背後那支）讀本機各家 AI 的紀錄，
# 每天每台送一份「用戶端 × 模型」的用量和費用（tokscale 照 API 牌價算的）。存 receipt 表（day, machine），同一天同一台重送就覆蓋，
# 所以多台電腦（995、Mini、Max…）各送各的，看的時候加總。費用缺的照 server/prices.json 補算。
RC_KEEP_DAYS = 400
RC_MAX_ENTRIES = 300
RC_MAX_MACHINES = 20
_RC_MACHINE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def receipt_put(receipt: dict, agent: str = "", now: float = None) -> dict:
    return _guarded(_receipt_put, receipt, agent, now)


def _receipt_put(receipt, agent="", now=None):
    now = time.time() if now is None else now
    if not isinstance(receipt, dict):
        return {"error": "receipt 要是物件"}
    day = _txt(receipt.get("day"), 10)
    machine = _txt(receipt.get("machine"), 32).lower() or "default"
    try:
        dday = dt.date.fromisoformat(day) if _DAY.match(day) else None
    except ValueError:
        dday = None
    today = dt.datetime.fromtimestamp(now, _tz()).date()
    if dday is None:
        return {"error": "day 要是 YYYY-MM-DD（真的日期）"}
    if dday > today + dt.timedelta(days=1) or dday < today - dt.timedelta(days=RC_KEEP_DAYS):
        return {"error": f"day 只收最近 {RC_KEEP_DAYS} 天到明天（時區差一天以內）"}
    if not _RC_MACHINE.match(machine):
        return {"error": "machine 只能用小寫英數、_、-（最多 32 字）"}
    ents = receipt.get("entries")
    if not isinstance(ents, list):
        return {"error": "entries 要是陣列（tokscale models --json --group-by client,model 的 entries）"}
    rows = []
    for e in ents[:RC_MAX_ENTRIES]:
        if not isinstance(e, dict):
            continue
        model = _mname(e.get("model"))
        if not model:
            continue
        vals = {k: int(_num(e.get(src), 0.0, 1e15) or 0) for k, src in
                (("input", "input"), ("output", "output"), ("cache_read", "cacheRead"), ("cache_write", "cacheWrite"),
                 ("messages", "messageCount"))}
        cost = _num(e.get("cost"), 0.0, 1e9)
        rows.append(dict(vals, client=_txt(e.get("client"), 40).lower() or "other", model=model,
                         cost=round(cost, 6) if cost is not None else None))
    info = {"entries": rows, "agent": _txt(agent, 64), "source": _txt(receipt.get("source"), 40) or "tokscale"}
    with _lock:
        c = _conn()
        others = [r[0] for r in c.execute("SELECT machine FROM receipt WHERE day = ?", (day,))]
        if machine not in others and len(others) >= RC_MAX_MACHINES:
            return {"error": f"同一天最多 {RC_MAX_MACHINES} 台電腦"}
        c.execute("INSERT OR REPLACE INTO receipt VALUES (?, ?, ?, ?)", (day, machine, json.dumps(info, ensure_ascii=False), now))
        cut = (dt.datetime.fromtimestamp(now, _tz()) - dt.timedelta(days=RC_KEEP_DAYS)).strftime("%Y-%m-%d")
        c.execute("DELETE FROM receipt WHERE day < ?", (cut,))
        c.commit()
    return {"ok": True, "day": day, "machine": machine, "entries": len(rows)}


def _rc_cost(r: dict):
    if r.get("cost") is not None:
        return r["cost"], "tokscale"
    k, p = price_for(r["model"])
    if not p:
        return None, None
    return _model_cost({"in": r["input"], "out": r["output"], "cache": r["cache_read"], "cw": r["cache_write"]}, p), "prices"


def _rc_day(c, day: str) -> dict:
    """某一天所有電腦加總：clients → models。"""
    agg, machines, last = {}, [], None
    for machine, info, ts in c.execute("SELECT machine, info, ts FROM receipt WHERE day = ?", (day,)):
        try:
            ents = (json.loads(info) or {}).get("entries") or []
        except ValueError:
            continue
        machines.append(machine)
        last = max(last or 0, ts or 0)
        for r in ents:
            if not isinstance(r, dict) or not r.get("model"):
                continue
            key = (r.get("client") or "other", r["model"])
            a = agg.setdefault(key, {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "messages": 0, "cost": 0.0,
                                     "unpriced": False})
            for k in ("input", "output", "cache_read", "cache_write", "messages"):
                a[k] += int(r.get(k) or 0)
            cost, _src = _rc_cost(r)
            if cost is None:
                a["unpriced"] = True
            else:
                a["cost"] += cost
    return {"agg": agg, "machines": sorted(machines), "received": last}


def _rc_total(agg: dict) -> float:
    return sum(a["cost"] for a in agg.values())


def receipt(day: str = "", now: float = None, _memo: dict = None) -> dict:
    """每日 AI 對帳單：API 等值總費用、連續活躍天數、訊息數、跟近 30 天日均比，依用戶端／模型分列費用，總 token、輸入、輸出、快取命中率。"""
    now = time.time() if now is None else now
    today = dt.datetime.fromtimestamp(now, _tz()).date()
    day = _txt(day, 10) or today.isoformat()
    try:
        ok = bool(_DAY.match(day)) and bool(dt.date.fromisoformat(day))
    except ValueError:
        ok = False
    if not ok:
        return {"error": "day 要是 YYYY-MM-DD"}
    memo = {} if _memo is None else _memo  # 同一次產生多天時共用，不重算
    with _lock:
        c = _conn()

        def get(d):
            if d not in memo:
                memo[d] = _rc_day(c, d)
            return memo[d]
        cur = get(day)
        days = [r[0] for r in c.execute("SELECT DISTINCT day FROM receipt WHERE day <= ? ORDER BY day DESC LIMIT 400", (day,))]
        d0 = dt.date.fromisoformat(day)
        lo = (d0 - dt.timedelta(days=30)).isoformat()
        totals = {d: _rc_total(get(d)["agg"]) for d in days if d >= lo}  # 只算前 30 個日曆天（Codex 審查：有空檔不能往更早撈）

        def active(d):  # 有花費或有 token 才算活躍；收集器報了空的一天不算（Codex 審查）
            a = get(d)["agg"]
            return _rc_total(a) > 0 or any(v["input"] + v["output"] + v["cache_read"] + v["cache_write"] > 0 for v in a.values())
        streak, d, have = 0, d0, set(days)
        while d.isoformat() in have and active(d.isoformat()):
            streak += 1
            d -= dt.timedelta(days=1)
    agg = cur["agg"]
    if not agg:
        return {"day": day, "error": "這一天還沒有對帳資料（要在電腦上跑 client/collect_tokscale.py）", "days_available": days[:30]}
    prev = [v for k, v in totals.items() if k < day]
    avg = sum(prev) / len(prev) if prev else None
    total = _rc_total(agg)
    clients = {}
    for (cl, m), a in agg.items():
        g = clients.setdefault(cl, {"client": _safe(cl, 40), "cost": 0.0, "models": []})
        g["cost"] += a["cost"]
        g["models"].append({"model": _safe(m, 60), "cost": round(a["cost"], 4), "unpriced": a["unpriced"],
                            "tokens": a["input"] + a["output"] + a["cache_read"] + a["cache_write"],
                            "input": a["input"], "output": a["output"], "cache_read": a["cache_read"],
                            "messages": a["messages"]})
    groups = sorted(clients.values(), key=lambda g: -g["cost"])
    for g in groups:
        g["cost"] = round(g["cost"], 4)
        g["tokens"] = sum(m["tokens"] for m in g["models"])
        g["models"].sort(key=lambda m: (-m["cost"], -m["tokens"]))
    inp = sum(a["input"] for a in agg.values())
    out = sum(a["output"] for a in agg.values())
    cr = sum(a["cache_read"] for a in agg.values())
    cw = sum(a["cache_write"] for a in agg.values())
    msgs = sum(a["messages"] for a in agg.values())
    rate = _load_prices()["fx"]["rate"]
    return {"day": day, "total_usd": round(total, 2), "total_ntd": round(total * rate),
            "streak_days": streak, "messages": msgs,
            "vs_daily_avg": round(total / avg, 2) if avg else None, "avg_days": len(prev),
            "clients": groups, "tokens": {"total": inp + out + cr + cw, "input": inp, "output": out, "cache_read": cr,
                                          "cache_write": cw, "cache_hit_rate": round(cr / (inp + cr) * 100, 1) if inp + cr else None},
            "machines": cur["machines"], "received": _iso(cur["received"]),
            "days_available": days[:30],
            "summary": f"{day} 照 API 牌價約 US${total:,.2f}"
                       + (f"，是近 {len(prev)} 天日均的 {total / avg:.1f} 倍" if avg else "")
                       + (f"；最貴的是 {groups[0]['client']}（US${groups[0]['cost']:,.2f}）" if groups else ""),
            "note": "API 等值估算，不是實際帳單（訂閱是月費）。費用來自 tokscale，缺的照 server/prices.json 補。"}


def receipts_recent(now: float = None, n: int = 14) -> list:
    """給額度頁：最近 n 天有資料的日子各一張對帳單（頁面左右切換）。"""
    now = time.time() if now is None else now
    top = (dt.datetime.fromtimestamp(now, _tz()).date() + dt.timedelta(days=1)).isoformat()
    with _lock:
        days = [r[0] for r in _conn().execute(
            "SELECT DISTINCT day FROM receipt WHERE day <= ? ORDER BY day DESC LIMIT ?", (top, n))]
    out, memo = [], {}
    for d in days:
        try:  # 一天壞掉不拖垮整區
            r = receipt(d, now=now, _memo=memo)
        except Exception:
            continue
        if "error" not in r:
            out.append(r)
    return out
