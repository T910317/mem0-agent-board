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
    "undo_min_sample": 20,      # 算復原率至少要這麼多筆
    "undo_rate_red": 0.10,      # 使用者復原超過 10% → 亮紅燈、退回演練
}
AUTO_PREFIX = "自動整理"  # 自動丟回收桶的 reason 固定開頭：「自動整理 <輪次>：…」，成績單靠它認
CURATOR = "curator-auto"   # 自動整理寫紀錄用的身分

TAG_RE = re.compile(r"^(\s*\[(狀態|進行中|決策|筆記|訊息)\]\s*)+")
STAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?\s*")
FOOT_RE = re.compile(r"^\d{4}-\d{2}-\d{2} 使用者補充：")
CLAIM_RE = re.compile(r"使用者(?:決定|原話|授權|要求|說)|本人(?:決定|原話|授權)|(?:原話|拍板)")
HEAD_RE = re.compile(r"^(【[^】]{1,30}】|\[[^\]]{1,30}\]|[^\s：:]{1,20}[：:])")
WS_RE = re.compile(r"\s+")


# ---------- 文字 ----------
def body(text: str) -> str:
    """去掉 [筆記] 標籤、開頭時間戳、使用者註腳行；之後才拿來比重複。"""
    t = TAG_RE.sub("", text or "")
    t = STAMP_RE.sub("", t.lstrip())
    lines = [x for x in t.split("\n") if not FOOT_RE.match(x.strip())]
    return "\n".join(lines).strip()


def normalize(text: str) -> str:
    t = unicodedata.normalize("NFKC", body(text)).lower()
    return WS_RE.sub(" ", t).strip()


def fingerprint(text: str) -> str:
    return hashlib.sha1(normalize(text).encode("utf-8")).hexdigest()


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
    """伺服器控制的訊號：有使用者註腳、user 身分寫的、從回收桶還原過的 → 自動規則永遠不碰。"""
    md = m.get("metadata") or {}
    if (m.get("agent_id") or "") == "user" or md.get("restored_from"):
        return True
    return any(FOOT_RE.match(x.strip()) for x in (m.get("memory") or "").split("\n"))


def restored(m: dict) -> bool:
    return bool((m.get("metadata") or {}).get("restored_from"))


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
        if h and t:
            md = m.get("metadata") or {}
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
    if m.get("id") in logs:
        return "log"
    if claims(m):
        return "claimed"
    return "casual"


LABEL_NAMES = {"locked": "鎖定（使用者註腳／本人寫的／還原過）", "claimed": "自稱定案（決策或引用使用者）",
               "log": "流水帳", "casual": "隨手記"}


# ---------- 分揀 ----------
def _mem_only(items: list) -> list:
    return [m for m in items if (m.get("metadata") or {}).get("type") in ("decision", "note")]


def plan(items: list, now: dt.datetime | None = None, run_id: str = "") -> dict:
    """回 {"auto": [...], "human": [...], "carry": n, "rules": RULES}。每項：
    {"id", "rule", "reason", "keep"（重複時留下的那筆）, "label", "project", "author", "text"}。
    只挑 decision／note；status、留言、claim 不碰。"""
    now = now or dt.datetime.now(dt.timezone.utc)
    mems = _mem_only(items)
    logs = log_ids(mems)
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

    # R1 一字不差（去掉時間戳、標籤、註腳後）：同專案留最早那筆
    by_fp = defaultdict(list)
    for m in mems:
        if normalize(m.get("memory") or ""):
            by_fp[((m.get("metadata") or {}).get("project") or "", fingerprint(m.get("memory") or ""))].append(m)
    for rows in by_fp.values():
        if len(rows) < 2 or any(restored(r) for r in rows):
            continue  # 使用者從回收桶救回過其中一筆：這組整組不碰，免得救回來又刪掉它的雙胞胎
        rows.sort(key=order)
        keep = next((r for r in rows if labels[r["id"]] == "locked"), rows[0])
        for r in rows:
            if r is not keep:
                pick(r, "exact", f"跟 {keep['id'][:8]} 一字不差", keep["id"])

    # R2 近乎重複：同作者同專案、near_dup_days 天內、3-gram 相似度 ≥ 門檻 → 新的丟回收桶，舊的不動
    win = dt.timedelta(days=RULES["near_dup_days"])
    by_ap = defaultdict(list)
    for m in mems:
        if m["id"] not in picked:
            by_ap[(m.get("agent_id") or "", (m.get("metadata") or {}).get("project") or "")].append(m)
    for rows in by_ap.values():
        rows.sort(key=order)
        gs = {r["id"]: grams(r.get("memory") or "") for r in rows}
        for i, new in enumerate(rows):
            if new["id"] in picked:
                continue
            tn = born(new) or now
            for old in rows[:i]:
                if old["id"] in picked or restored(old) or tn - (born(old) or now) > win:
                    continue
                if jaccard(gs[new["id"]], gs[old["id"]]) >= RULES["near_dup_jaccard"]:
                    pick(new, "near", f"跟 {old['id'][:8]} 幾乎一樣（同作者同專案 {RULES['near_dup_days']} 天內）", old["id"])
                    break

    # R3 過期流水帳：寫完超過 log_stale_days 天，而且所屬專案 cold_project_days 天沒有任何記憶動靜
    last = {}
    for m in items:
        p = (m.get("metadata") or {}).get("project") or ""
        t = touched(m)
        if t and (p not in last or t > last[p]):
            last[p] = t
    stale, cold = dt.timedelta(days=RULES["log_stale_days"]), dt.timedelta(days=RULES["cold_project_days"])
    for m in mems:
        if labels[m["id"]] != "log" or m["id"] in picked:
            continue
        p = (m.get("metadata") or {}).get("project") or ""
        if now - (born(m) or now) > stale and now - last.get(p, now) > cold:
            pick(m, "stale_log", f"流水帳，寫完超過 {RULES['log_stale_days']} 天，專案 {p} 也 {RULES['cold_project_days']} 天沒動")

    auto, human = [], []
    for it in sorted(picked.values(), key=lambda x: (x["born"], x["id"])):
        if it["label"] == "locked":
            continue  # 伺服器控制的保護：連人看都不用排
        (human if it["label"] == "claimed" else auto).append(it)
    carry = max(0, len(auto) - RULES["max_auto"])
    for it in auto:
        it["run"] = run_id
    return {"auto": auto[:RULES["max_auto"]], "human": human, "carry": carry, "rules": dict(RULES),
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
    auto_n = auto_undo = 0
    for a in trash:
        am = a.get("metadata") or {}
        is_auto = str(am.get("reason") or "").startswith(AUTO_PREFIX)
        t = parse_time(am.get("at"))
        if t:
            k = _week(t, tz)
            if k in curve:
                curve[k]["deleted"] += 1
                curve[k]["auto_deleted"] += is_auto
        if is_auto:
            auto_n += 1
            auto_undo += am.get("restored_by") == "user"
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
    if archive_cap and len(archive) >= archive_cap * 0.8:
        red.append(f"封存區 {len(archive)} 筆，快到上限 {archive_cap}")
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
        "archive": {"count": len(archive), "cap": archive_cap, "trash": len(trash)},
        "curation": {"auto_deleted": auto_n, "user_restored": auto_undo, "undo_rate": undo_rate},
        "red": red,
    }
