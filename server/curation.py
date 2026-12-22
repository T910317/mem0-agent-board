"""記憶自動整理＋成長報表（純函式，不碰儲存層；server.py 把記憶清單丟進來）。

三件事：
- stats()：成長報表（每週新增／刪除、誰在寫、哪個專案在長、重複率、可信度分布、封存區離上限多遠、自動整理成績單）。
- plan()：照規則挑出「可以丟回收桶」的記憶，分成自動做（auto）和給人看（human）。只會丟回收桶，永遠不合併、不改內文。
- 標籤 label()：每筆記憶是「鎖定」（伺服器控制的訊號，自動規則永遠不碰）、「流水帳」或「隨手記」。

規則參數都寫在 RULES，測試照它驗。保護只認伺服器控制得了的訊號（使用者註腳、user 身分寫的、從回收桶還原的）；
「使用者決定」這類字眼 AI 也寫得出來，所以只會讓那筆改送人看，不會讓它免審。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re
import unicodedata
from collections import Counter, defaultdict

RULES = {
    "near_dup_jaccard": 0.9,    # 同作者同專案、字元 3-gram 相似度門檻
    "near_dup_days": 7,         # 近乎重複只比 7 天內寫的
    "log_batch": 10,            # 流水帳：同作者同專案同開頭標題，2 小時內至少 10 筆
    "log_batch_hours": 2,
    "log_stale_days": 30,       # 流水帳寫完超過 30 天
    "cold_project_days": 30,    # 而且所屬專案 30 天沒有任何記憶動靜
    "max_auto": 50,             # 每輪自動做的上限；超過的留到下一輪，不丟給人
    "max_human": 30,            # 每輪最多送人看幾筆；多的留到下一輪
    "undo_min_sample": 20,      # 算復原率至少要這麼多筆
    "undo_rate_red": 0.10,      # 使用者復原超過 10% → 亮紅燈、退回演練
    "undo_weeks": 8,            # 復原率只算最近 8 週自動丟的
}
AUTO_PREFIX = "自動整理"  # 自動丟回收桶的 reason 固定開頭：「自動整理 <輪次>：…」，成績單靠它認
CURATOR = "curator-auto"   # 自動整理寫紀錄用的身分

TAG_RE = re.compile(r"^(\s*\[(狀態|進行中|決策|筆記|訊息)\]\s*)+")
STAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?\s*")  # 只去掉帶時分的（伺服器蓋的）；只有日期的是作者寫的內容
FOOT_RE = re.compile(r"^\d{4}-\d{2}-\d{2} 使用者補充：")
CLAIM_RE = re.compile(r"使用者(?:決定|原話|授權|要求|說)|本人(?:決定|原話|授權)|(?:原話|拍板)")
HEAD_RE = re.compile(r"^(【[^】]{1,30}】|\[[^\]]{1,30}\])")  # 只認括號標題；「伺服器：」這種一般開頭不算批次
NUM_RE = re.compile(r"\d+(?:\.\d+)*")
NEG_RE = re.compile(r"不|沒|未|別|無|非|not|no|never", re.I)
WS_RE = re.compile(r"\s+")


# ---------- 文字 ----------
def body(text: str) -> str:
    """去掉 [筆記] 標籤、開頭時間戳、使用者註腳行；之後才拿來比重複。"""
    t = TAG_RE.sub("", text or "")
    t = STAMP_RE.sub("", t.lstrip())
    lines = [x for x in t.split("\n") if not FOOT_RE.match(x.strip())]
    return "\n".join(lines).strip()


def normalize(text: str, fold: bool = True) -> str:
    t = unicodedata.normalize("NFKC", body(text))
    if fold:
        t = t.lower()
    return WS_RE.sub(" ", t).strip()


def fingerprint(text: str) -> str:
    """一字不差的指紋：保留大小寫（/srv/Data 跟 /srv/data 在 Linux 上是兩個目錄，不能當成同一件事自動丟）。"""
    return hashlib.sha1(normalize(text, fold=False).encode("utf-8")).hexdigest()


def grams(text: str, n: int = 3) -> set:
    t = normalize(text).replace(" ", "")
    if len(t) <= n:
        return {t} if t else set()
    return {t[i:i + n] for i in range(len(t) - n + 1)}


def jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def head(text: str) -> str:
    """開頭的標題，例如「【金魚結果 Y】」取「【金魚結果」：同一批流水帳靠它認。"""
    m = HEAD_RE.match(body(text))
    if not m:
        return ""
    h = m.group(1)
    return re.sub(r"[\s_-]*[A-Za-z0-9]{1,3}】?$", "", h) or h


# ---------- 時間 ----------
def parse_time(s) -> dt.datetime | None:
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def born(m: dict) -> dt.datetime | None:
    """寫入時間：還原過的用原本的 orig_created，不用還原那一刻。"""
    md = m.get("metadata") or {}
    return parse_time(md.get("orig_created")) or parse_time(m.get("created_at"))


def touched(m: dict) -> dt.datetime | None:
    return parse_time(m.get("updated_at")) or born(m)


# ---------- 標籤 ----------
def locked(m: dict) -> bool:
    """伺服器控制的訊號：有使用者註腳、user 身分寫的、從回收桶還原過的 → 自動規則永遠不碰。
    AI 自己刪再還原也會被鎖定，但那只會讓它少被整理，不會多刪。"""
    md = m.get("metadata") or {}
    if (m.get("agent_id") or "") == "user" or md.get("restored_from"):
        return True  # 救回過的（不管是使用者自己按、還是請 AI 代救）一律不再碰
    return any(FOOT_RE.match(x.strip()) for x in (m.get("memory") or "").split("\n"))


def restored(m: dict) -> bool:
    return bool((m.get("metadata") or {}).get("restored_from"))


IMPORT_RE = re.compile(r"匯入）\s*$")


def imported(m: dict) -> bool:
    """tools/memory_import.py 寫進來的（結尾「…匯入）」）：寫入時間擠在一起，不套流水帳與近乎重複。
    AI 照抄這個結尾也只會讓那筆少被自動整理，不會多刪。"""
    return bool(IMPORT_RE.search(body(m.get("memory") or "")))


def claims(m: dict) -> bool:
    """內文自稱是使用者講的或已定案的：AI 也寫得出來，所以只讓它改送人看。"""
    md = m.get("metadata") or {}
    return md.get("type") == "decision" or bool(CLAIM_RE.search(body(m.get("memory") or "")))


def log_ids(mems: list) -> set:
    """流水帳：同作者同專案同開頭標題，log_batch_hours 小時內寫了至少 log_batch 筆。"""
    groups = defaultdict(list)
    for m in mems:
        h = head(m.get("memory") or "")
        t = born(m)
        md = m.get("metadata") or {}
        if h and t and not imported(m):
            groups[(m.get("agent_id") or "", md.get("project") or "", h)].append((t, m["id"]))
    out = set()
    win = dt.timedelta(hours=RULES["log_batch_hours"])
    for rows in groups.values():
        if len(rows) < RULES["log_batch"]:
            continue
        rows.sort()
        j = 0
        for i in range(len(rows)):
            while rows[i][0] - rows[j][0] > win:
                j += 1
            if i - j + 1 >= RULES["log_batch"]:
                out.update(x[1] for x in rows[j:i + 1])
    return out


def label(m: dict, logs: set) -> str:
    if locked(m):
        return "locked"
    if claims(m):
        return "claimed"  # 先判自稱定案：一批決策就算長得像流水帳，也只送人看
    if m.get("id") in logs:
        return "log"
    return "casual"


LABEL_NAMES = {"locked": "鎖定（使用者註腳／本人寫的／還原過）", "claimed": "自稱定案（決策或引用使用者）",
               "log": "流水帳", "casual": "隨手記"}


# ---------- 分揀 ----------
def _mem_only(items: list) -> list:
    return [m for m in items if (m.get("metadata") or {}).get("type") in ("decision", "note")]


def plan(items: list, now: dt.datetime | None = None, run_id: str = "", declined: set | None = None,
         carried_log: set | None = None) -> dict:
    """回 {"auto": [...], "human": [...], "carry": n, "rules": RULES}。每項：
    {"id", "rule", "reason", "keep"（重複時留下的那筆）, "label", "project", "author", "text"}。
    只挑 decision／note；status、留言、claim 不碰。
    carried_log：上一輪因為上限留到下週的流水帳（呼叫端已確認內容沒變）。同一批前面那些已經丟了，
    剩下的湊不滿 log_batch 筆，不這樣接著認就會永遠卡著；鎖定、自稱定案照樣優先，過期與冷專案條件照樣要重驗。"""
    now = now or dt.datetime.now(dt.timezone.utc)
    mems = _mem_only(items)
    logs = log_ids(mems) | {m["id"] for m in mems if m["id"] in (carried_log or set())}
    labels = {m["id"]: label(m, logs) for m in mems}
    picked: dict = {}

    def pick(m, rule, reason, keep=""):
        if m["id"] not in picked:
            picked[m["id"]] = {"id": m["id"], "rule": rule, "reason": reason, "keep": keep, "label": labels[m["id"]],
                               "project": (m.get("metadata") or {}).get("project") or "",
                               "type": (m.get("metadata") or {}).get("type") or "",
                               "author": m.get("agent_id") or "", "text": m.get("memory") or "",
                               "born": (born(m) or now).isoformat(timespec="seconds")}

    def order(m):
        return (born(m) or now, m["id"])

    kept = set()  # 這輪被當成「留下那筆」的：後面的規則不能再把它丟掉

    # R1 一字不差（去掉時間戳、標籤、註腳後）：同專案留最早那筆
    by_fp = defaultdict(list)
    for m in mems:
        if normalize(m.get("memory") or ""):
            by_fp[((m.get("metadata") or {}).get("project") or "", fingerprint(m.get("memory") or ""))].append(m)
    for rows in by_fp.values():
        if len(rows) < 2 or any(restored(r) for r in rows):
            kept.update(r["id"] for r in rows if len(rows) > 1)  # 救回過其中一筆：整組受保護，後面的規則也不碰
            continue
        rows.sort(key=order)
        keep = next((r for r in rows if labels[r["id"]] == "locked"), rows[0])
        kept.add(keep["id"])
        for r in rows:
            if r is not keep:
                pick(r, "exact", f"跟 {keep['id'][:8]} 一字不差", keep["id"])

    # R2 近乎重複：同作者同專案、near_dup_days 天內、3-gram 相似度 ≥ 門檻。
    # 新的那筆多半是更正版 → 留新的、舊的丟回收桶；兩筆的數字或否定字眼不一樣（可能是兩件事），改送人看。
    win = dt.timedelta(days=RULES["near_dup_days"])
    by_ap = defaultdict(list)
    for m in mems:
        if m["id"] not in picked and not imported(m):
            by_ap[(m.get("agent_id") or "", (m.get("metadata") or {}).get("project") or "")].append(m)
    thr = RULES["near_dup_jaccard"]
    for rows in by_ap.values():
        rows.sort(key=order)
        ts = [born(r) or now for r in rows]
        gs = [grams(r.get("memory") or "") for r in rows]
        # 前綴過濾（set similarity join）：照全組出現次數由少到多排，只拿最少見的前幾個 gram 建索引；
        # 相似度 ≥ 門檻的兩筆，前綴一定至少共用一個，所以不用兩兩比，幾千筆也是秒級。
        freq = Counter(g for x in gs for g in x)
        index = defaultdict(list)
        for i, new in enumerate(rows):
            a = gs[i]
            if not a:
                continue
            pre = sorted(a, key=lambda g: (freq[g], g))[: len(a) - math.ceil(thr * len(a)) + 1]
            cand = {j for g in pre for j in index[g]}
            for j in sorted(cand, reverse=True):
                old, b = rows[j], gs[j]
                if ts[i] - ts[j] > win or old["id"] in picked or old["id"] in kept or restored(old) or restored(new):
                    continue
                if min(len(a), len(b)) < thr * max(len(a), len(b)) or jaccard(a, b) < thr:
                    continue
                edited = any((touched(x) or now) - (born(x) or now) > dt.timedelta(minutes=1) for x in (old, new))
                case_only = normalize(old.get("memory") or "") == normalize(new.get("memory") or "")  # 只差大小寫
                differ = edited or case_only or (NUM_RE.findall(body(old.get("memory") or "")) != NUM_RE.findall(body(new.get("memory") or ""))
                          or len(NEG_RE.findall(body(old.get("memory") or ""))) != len(NEG_RE.findall(body(new.get("memory") or ""))))
                why = f"跟較新的 {new['id'][:8]} 幾乎一樣（同作者同專案 {RULES['near_dup_days']} 天內），留新的"
                pick(old, "near_diff" if differ else "near",
                     why + ("；但其中一筆後來被改過，不確定哪筆才是對的" if edited else
                            "；但只差大小寫（路徑、代號可能是兩個東西）" if case_only else
                            "；但數字或否定字眼不同，可能是兩件事" if differ else ""),
                     new["id"])
                kept.add(new["id"])  # 這輪當成「留下那筆」的，不再被更新的丟掉，免得 A→B→C 一路串到只剩 C
            for g in pre:
                index[g].append(i)

    # R3 過期流水帳：寫完超過 log_stale_days 天，而且所屬專案 cold_project_days 天沒有任何記憶動靜
    last = {}
    for m in items:
        p = (m.get("metadata") or {}).get("project") or ""
        t = touched(m)
        if t and (p not in last or t > last[p]):
            last[p] = t
    stale, cold = dt.timedelta(days=RULES["log_stale_days"]), dt.timedelta(days=RULES["cold_project_days"])
    for m in mems:
        if labels[m["id"]] != "log" or m["id"] in picked or m["id"] in kept:
            continue
        p = (m.get("metadata") or {}).get("project") or ""
        if now - (born(m) or now) > stale and now - last.get(p, now) > cold:
            pick(m, "stale_log", f"流水帳，寫完超過 {RULES['log_stale_days']} 天，專案 {p} 也 {RULES['cold_project_days']} 天沒動")

    auto, human = [], []
    for it in sorted(picked.values(), key=lambda x: (x["born"], x["id"])):
        if it["label"] == "locked":
            continue  # 伺服器控制的保護：連人看都不用排
        if it["label"] == "claimed" or it["rule"] == "near_diff":
            if it["id"] not in (declined or set()):  # 你以前按過「不要」而且內容沒變的，不再問
                human.append(it)
        else:
            auto.append(it)
    carry = max(0, len(auto) - RULES["max_auto"]) + max(0, len(human) - RULES["max_human"])
    for it in auto:
        it["run"] = run_id
    return {"auto": auto[:RULES["max_auto"]], "human": human[:RULES["max_human"]], "carry": carry, "rules": dict(RULES),
            "carry_log": [it["id"] for it in auto[RULES["max_auto"]:] if it["rule"] == "stale_log"],
            "labels": dict(Counter(labels.values()))}


def auto_reason(run_id: str, it: dict) -> str:
    return f"{AUTO_PREFIX} {run_id}：{it['reason']}"[:300]


# ---------- 報表 ----------
def _week(d: dt.datetime, tz) -> str:
    d = d.astimezone(tz)
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def stats(items: list, archive: list, now: dt.datetime | None = None, weeks: int = 12, tz=None,
          archive_cap: int | None = None) -> dict:
    """成長報表。items＝目前所有記憶（含 status、留言），archive＝封存區（含回收桶紀錄）。"""
    tz = tz or dt.timezone.utc
    now = now or dt.datetime.now(dt.timezone.utc)
    weeks = max(1, min(int(weeks or 12), 52))
    keys = []
    for i in range(weeks - 1, -1, -1):
        k = _week(now - dt.timedelta(weeks=i), tz)
        if k not in keys:
            keys.append(k)
    mems = _mem_only(items)
    logs = log_ids(mems)
    curve = {k: {"week": k, "decision": 0, "note": 0, "deleted": 0, "auto_deleted": 0} for k in keys}
    by_agent = defaultdict(lambda: {"total": 0, "chars": 0, "recent": Counter()})
    by_proj = Counter()
    labels = Counter()
    last = {}
    for m in mems:
        md = m.get("metadata") or {}
        t = born(m)
        a = m.get("agent_id") or "（不明）"
        by_agent[a]["total"] += 1
        by_agent[a]["chars"] += len(body(m.get("memory") or ""))
        by_proj[md.get("project") or "（未分類）"] += 1
        labels[label(m, logs)] += 1
        if t:
            k = _week(t, tz)
            if k in curve:
                curve[k][md.get("type")] += 1
                by_agent[a]["recent"][k] += 1
    for m in items:
        p = (m.get("metadata") or {}).get("project") or ""
        t = touched(m)
        if t and (p not in last or t > last[p]):
            last[p] = t
    trash = [a for a in archive if (a.get("metadata") or {}).get("type") == "memory_trash"]
    # 曲線的「新增」要含後來被刪掉的：從回收桶快照找回它當初的寫入時間（救回來的已經在活的那邊算過，不重複）
    for a in trash:
        am = a.get("metadata") or {}
        if am.get("restored_id") or am.get("orig_type") not in ("decision", "note"):
            continue
        try:
            snap = json.loads(a.get("memory") or "{}")
        except ValueError:
            continue
        t = parse_time(snap.get("created_at"))
        if t:
            k = _week(t, tz)
            if k in curve:
                curve[k][am["orig_type"]] += 1
                by_agent[snap.get("agent_id") or am.get("author") or "（不明）"]["recent"][k] += 1
    auto_n = auto_undo = 0
    undo_since = now - dt.timedelta(weeks=RULES["undo_weeks"])  # 復原率只看最近幾週，舊帳不會讓它永遠回不到自動
    for a in trash:
        am = a.get("metadata") or {}
        is_auto = str(am.get("reason") or "").startswith(AUTO_PREFIX)
        t = parse_time(am.get("at"))
        if t:
            k = _week(t, tz)
            if k in curve:
                curve[k]["deleted"] += 1
                curve[k]["auto_deleted"] += is_auto
        if is_auto and t and t >= undo_since:
            auto_n += 1
            auto_undo += bool(am.get("restored_id"))  # 使用者按的、請 AI 代救的都算
    # 誰在寫：最近一週超過前四週平均 3 倍（而且至少 10 筆）亮黃燈
    agents = []
    for a, v in by_agent.items():
        r = [v["recent"].get(k, 0) for k in keys]
        prev = r[-5:-1] if len(r) >= 5 else r[:-1]
        base = sum(prev) / len(prev) if prev else 0
        spike = r[-1] >= 10 and r[-1] > 3 * max(base, 1)
        agents.append({"agent": a, "total": v["total"], "avg_chars": round(v["chars"] / max(v["total"], 1)),
                       "this_week": r[-1], "spike": spike})
    agents.sort(key=lambda x: -x["total"])
    fps = Counter(((m.get("metadata") or {}).get("project") or "", fingerprint(m.get("memory") or "")) for m in mems)
    dup = sum(n - 1 for n in fps.values() if n > 1)
    cold_cut = now - dt.timedelta(days=RULES["cold_project_days"])
    projs = [{"project": p, "count": n, "cold": bool(last.get(p) and last[p] < cold_cut)} for p, n in by_proj.most_common()]
    cold_n = sum(x["count"] for x in projs if x["cold"])
    total = len(mems)
    undo_rate = (auto_undo / auto_n) if auto_n >= RULES["undo_min_sample"] else None
    red = []
    if undo_rate is not None and undo_rate > RULES["undo_rate_red"]:
        red.append(f"自動整理被你復原 {auto_undo}/{auto_n}（{undo_rate:.0%}），規則太鬆")
    # 2026-12-20：封存區總數過了上限不會壞（Mem0 後端會改按「動手的 AI」分批撈），
    # 真正的牆是「同一個 AI 自己在封存區就有上限那麼多筆」，紅燈改看這個。
    top_agent, top_n = (Counter(a.get("agent_id") or "" for a in archive).most_common(1) or [("", 0)])[0]
    if archive_cap and top_n >= archive_cap * 0.8:
        red.append(f"封存區裡 {top_agent or '（沒作者）'} 一個就有 {top_n} 筆，快到單一作者上限 {archive_cap}：該調高上限了")
    return {
        "generated_at": now.astimezone(tz).isoformat(timespec="seconds"),
        "total": total,
        "by_type": dict(Counter((m.get("metadata") or {}).get("type") for m in mems)),
        "curve": [curve[k] for k in keys],
        "agents": agents[:20],
        "projects": projs[:10],
        "project_count": len(projs),
        "cold_ratio": round(cold_n / total, 3) if total else 0,
        "dup_count": dup,
        "dup_ratio": round(dup / total, 3) if total else 0,
        "labels": {k: labels.get(k, 0) for k in LABEL_NAMES},
        "label_names": LABEL_NAMES,
        "archive": {"count": len(archive), "cap": archive_cap, "trash": len(trash),
                    "top_agent": top_agent, "top_count": top_n},
        "curation": {"auto_deleted": auto_n, "user_restored": auto_undo, "undo_rate": undo_rate},
        "red": red,
    }


# ---------- 交流層健康度（訊息、告示牌＝認領、進度卡）----------
MSG_KINDS = [
    ("auto", "自動回報（快照、心跳、巡檢）", re.compile(r"快照|心跳|巡檢|heartbeat|ONLINE|健康檢查", re.I)),
    ("ack", "測試、收到、已讀", re.compile(r"測試信|^ACK|收到|已讀|ping", re.I)),
    ("progress", "像進度回報（完成、上線、結果）", re.compile(r"完成|做完|上線|已合|進度|回報|現況|結果|PASS|FAIL|done", re.I)),
]
CLAIM_TTL_HOURS = 24


def _msg_kind(m: dict) -> str:
    md = m.get("metadata") or {}
    s = f"{md.get('subject') or ''}｜{(md.get('body') or '')[:200]}"
    for key, _, rx in MSG_KINDS:
        if rx.search(s):
            return key
    return "other"


def ops_stats(items: list, now: dt.datetime | None = None) -> dict:
    """訊息佔多少、告示牌（claim）有沒有在用、進度卡有沒有跟上：給成長報表的「交流層」區塊。"""
    now = now or dt.datetime.now(dt.timezone.utc)
    week = now - dt.timedelta(days=7)
    share = Counter((m.get("metadata") or {}).get("type") or "other" for m in items)
    msgs = [m for m in items if (m.get("metadata") or {}).get("type") == "message"]
    claims_ = [m for m in items if (m.get("metadata") or {}).get("type") == "claim"]
    status = {((m.get("metadata") or {}).get("project") or ""): m for m in items
              if (m.get("metadata") or {}).get("type") == "status"}
    kinds = Counter(_msg_kind(m) for m in msgs)
    by_agent = Counter(m.get("agent_id") or "（不明）" for m in msgs)

    def age_h(m):
        t = touched(m)
        return (now - t).total_seconds() / 3600 if t else 1e9
    open_by = Counter(m.get("agent_id") or "（不明）" for m in claims_)
    dup = Counter(((m.get("agent_id") or ""), (m.get("metadata") or {}).get("project") or "") for m in claims_)
    claim = {"open": len(claims_), "fresh": sum(age_h(m) <= CLAIM_TTL_HOURS for m in claims_),
             "stale": sum(age_h(m) > CLAIM_TTL_HOURS for m in claims_),
             "stale_7d": sum(age_h(m) > 24 * 7 for m in claims_),
             "by_agent": open_by.most_common(10),
             "piled": sorted([{"agent": a, "project": p, "count": n} for (a, p), n in dup.items() if n >= 3],
                             key=lambda x: -x["count"])[:10]}
    # 最近 7 天有動靜（訊息、筆記、決策）的專案，進度卡沒有或超過 7 天沒更新 → 別人只能去翻訊息
    active = Counter()
    writers = defaultdict(Counter)
    for m in items:
        md = m.get("metadata") or {}
        if md.get("type") in ("message", "note", "decision") and (born(m) or now) >= week:
            p = md.get("project") or ""
            if p and p != "general":
                active[p] += 1
                writers[p][m.get("agent_id") or ""] += 1
    stale_cards = []
    for p, n in active.most_common():
        card = status.get(p)
        if card is None or (touched(card) or now) < week:
            stale_cards.append({"project": p, "activity": n, "card": "沒有" if card is None else "超過 7 天沒更新",
                                "busiest": writers[p].most_common(1)[0][0]})
    card_age = Counter()
    for m in status.values():
        d = (now - (touched(m) or now)).days
        card_age["≤7 天" if d <= 7 else "≤30 天" if d <= 30 else "超過 30 天"] += 1
    card_writers = Counter(m.get("agent_id") or "" for m in status.values())
    return {
        "share": dict(share.most_common()),
        "messages": {"total": len(msgs), "kinds": {k: kinds.get(k, 0) for k, _, _ in MSG_KINDS} | {"other": kinds.get("other", 0)},
                     "kind_names": {k: n for k, n, _ in MSG_KINDS} | {"other": "其他"},
                     "by_agent": by_agent.most_common(10)},
        "claims": claim,
        "status": {"cards": len(status), "age": dict(card_age), "writers": card_writers.most_common(10),
                   "active_projects": len(active), "missing_or_stale": len(stale_cards), "examples": stale_cards[:10]},
    }
