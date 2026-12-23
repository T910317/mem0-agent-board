"""版本看板（選配，RT_VERSION_BOARD=1 才啟用）：每台電腦自己回報裝了什麼、幾版，監控頁看誰落後、哪台太久沒回報。

用戶端是 client/report_versions.py，每天排程跑一次。圓桌只收、只比，不會去更新任何東西，也不連到那些電腦。
存 sqlite（MONITOR_DIR/versions.db），一台只留最新一份；第一個回報這台的身分就是它的主人，別的身分蓋不掉。
"""
import json
import os
import re
import sqlite3
import threading
import time

STALE_S = 48 * 3600       # 每天報一次，漏兩次就標紅
TAKEOVER_S = 30 * 86400   # 原主人這麼久沒回報，別的身分才可以接手同一個名字
MAX_ITEMS = 500
MAX_MACHINES = 60
LIMITS = {"name": 80, "current": 60, "latest": 60, "source": 20, "note": 160}
POLICY = ("auto", "self", "ask")  # 我們排程更新／程式自己會更新／只提醒
_MACHINE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_lock = threading.Lock()


def enabled() -> bool:
    return os.environ.get("RT_VERSION_BOARD", "").strip().lower() in ("1", "true", "yes", "on")


def _db() -> sqlite3.Connection:
    d = os.environ.get("MONITOR_DIR", "/metrics")
    os.makedirs(d, exist_ok=True)
    c = sqlite3.connect(os.path.join(d, "versions.db"), timeout=10)
    c.execute("CREATE TABLE IF NOT EXISTS machine (name TEXT PRIMARY KEY, agent TEXT, ts REAL, items TEXT)")
    return c


def _parts(v: str):
    """版本拆成可以比大小的樣子：(主要數字, 是不是正式版, 測試版數字)。不是數字版號（例如提交編號）回 None。"""
    m = re.fullmatch(r"[vV]?(\d+(?:[._]\d+)*)(?:[-+~ ]?([A-Za-z].*)|[-+~ ].*)?", v.strip())
    if not m or not (re.search(r"[._]", m.group(1)) or m.group(0).strip("vV").isdigit()):
        return None
    main = [int(x) for x in re.split(r"[._]", m.group(1))]
    while main and main[-1] == 0:
        main.pop()
    pre = m.group(2) if m.group(2) and re.match(r"(rc|alpha|beta|pre|dev|a|b)[\d._-]|(rc|alpha|beta|pre|dev)$", m.group(2), re.I) else ""
    return main, not pre, [int(x) for x in re.findall(r"\d+", pre)]


def newer(a: str, b: str) -> bool:
    """a 是不是比 b 新。看得懂就比大小（索引比較舊時不會叫人降版）；看不懂就只看一不一樣。"""
    if not a or not b or a == b:
        return False
    pa, pb = _parts(a), _parts(b)
    return pa > pb if pa and pb else True


def clean(report) -> tuple:
    """驗格式，回 (機器名, 項目清單)。格式不對丟 ValueError。"""
    if not isinstance(report, dict):
        raise ValueError("report 要是物件")
    machine = str(report.get("machine") or "").strip().lower()
    if not _MACHINE.fullmatch(machine):
        raise ValueError("machine 只能用小寫英數、_、-，32 字內")
    items = report.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("items 要是清單，至少一項")
    if len(items) > MAX_ITEMS:
        raise ValueError(f"items 一次最多 {MAX_ITEMS} 項")
    out, seen = [], set()
    for it in items:
        if not isinstance(it, dict):
            raise ValueError("items 裡每一項都要是物件")
        row = {}
        for k, n in LIMITS.items():
            v = it.get(k)
            if v is not None and not isinstance(v, (str, int, float)):
                raise ValueError(f"{k} 要是文字")
            v = re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]", " ", str(v if v is not None else "")).strip()[:n]
            if v:
                row[k] = v
        if "name" not in row:
            raise ValueError("每一項都要有 name")
        key = (row["name"].lower(), row.get("source", ""))
        if key in seen:
            continue
        seen.add(key)
        p = it.get("pending")
        if isinstance(p, int) and not isinstance(p, bool) and p >= 0:
            row["pending"] = min(p, 99999)
        if it.get("failed") is True:
            row["failed"] = True
        if it.get("policy") in POLICY:
            row["policy"] = it["policy"]
        out.append(row)
    return machine, out


def put(report, agent: str, now: float | None = None) -> dict:
    if not enabled():
        return {"error": "版本看板沒有啟用（RT_VERSION_BOARD=1 才收）"}
    if not agent:
        return {"error": "要用自己的權杖回報"}
    now = time.time() if now is None else now
    if isinstance(report, dict) and report.get("forget") is True:
        machine, items = str(report.get("machine") or "").strip().lower(), None
    else:
        try:
            machine, items = clean(report)
        except ValueError as e:
            return {"error": str(e)}
    with _lock:
        c = _db()
        try:
            row = c.execute("SELECT agent, ts FROM machine WHERE name=?", (machine,)).fetchone()
            if row and row[0] != agent and (items is None or now - row[1] < TAKEOVER_S):
                return {"error": f"「{machine}」是別的身分在回報，請換一個 machine 名字"}
            if items is None:
                n = c.execute("DELETE FROM machine WHERE name=?", (machine,)).rowcount
                c.commit()
                return {"ok": True, "forgot": n}
            if not row and c.execute("SELECT COUNT(*) FROM machine").fetchone()[0] >= MAX_MACHINES:
                return {"error": f"最多 {MAX_MACHINES} 台"}
            c.execute("INSERT INTO machine VALUES (?,?,?,?) ON CONFLICT(name) DO UPDATE SET agent=excluded.agent, ts=excluded.ts, items=excluded.items",
                      (machine, agent, now, json.dumps(items, ensure_ascii=False)))
            c.commit()
        finally:
            c.close()
    me = next((m for m in view(now)["machines"] if m["name"] == machine), {"behind": 0, "failed": 0})  # 剛寫完就被同身分拿掉也不當掉
    return {"ok": True, "machine": machine, "items": len(items), "behind": me["behind"], "failed": me["failed"]}


def view(now: float | None = None) -> dict:
    """監控頁要的 JSON。沒啟用回 {"enabled": false}，頁面就不顯示這一區。"""
    if not enabled():
        return {"enabled": False}
    now = time.time() if now is None else now
    with _lock:
        c = _db()
        try:
            rows = c.execute("SELECT name, agent, ts, items FROM machine ORDER BY name").fetchall()
        finally:
            c.close()
    machines = [{"name": n, "agent": a, "ts": ts, "stale": now - ts > STALE_S, "items": json.loads(i)} for n, a, ts, i in rows]
    best: dict = {}  # 沒附最新版的命令列工具，跟家裡別台比：同名裡最新的那個
    for m in machines:
        for it in m["items"]:
            if it.get("source") == "cli" and it.get("current") and _parts(it["current"]):
                b = best.get(it["name"].lower())
                if not b or newer(it["current"], b[0]):
                    best[it["name"].lower()] = (it["current"], m["name"])
    for m in machines:
        for it in m["items"]:
            cur, lat = it.get("current", ""), it.get("latest", "")
            if not lat and it.get("source") == "cli" and cur and _parts(cur):
                b = best.get(it["name"].lower())
                if b and newer(b[0], cur):
                    it["latest"], it["note"] = b[0], (it.get("note", "") + f"　{b[1]} 已經是這一版").strip()
            it["state"] = ("failed" if it.get("failed") else
                           "behind" if it.get("pending") or newer(it.get("latest", ""), cur) else
                           "ok" if it.get("latest") or it.get("pending") == 0 else "seen")  # seen＝只記版本，不知道最新是幾版
        order = {"failed": 0, "behind": 1, "ok": 2, "seen": 3}
        m["items"].sort(key=lambda it: (order[it["state"]], it["name"].lower()))
        m["behind"] = sum(it["state"] == "behind" for it in m["items"])
        m["failed"] = sum(it["state"] == "failed" for it in m["items"])
    machines.sort(key=lambda m: (not m["stale"], not m["failed"], -m["behind"], m["name"]))
    return {"enabled": True, "now": now, "stale_hours": STALE_S // 3600, "machines": machines}
