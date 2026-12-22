"""寫入紀錄（U11「誰寫了多少」，使用者 2026-10-29 在第二輪勾選表採用）。

每次 memory_add／memory_update／memory_delete／experience_add／project_set_status 寫成功，
追加一行 JSON 到 WRITES_LOG（預設 MONITOR_DIR/memory-writes.jsonl，跟監控的 metrics.db 同一個掛載資料夾）：
  {"ts": "2026-10-29T13:05:00+08:00", "agent": "claude-laptop", "session": "board-ui", "guess": "",
   "action": "add", "type": "decision", "project": "board-ui", "id8": "1a2b3c4d", "chars": 123}
- 只記中繼資料，不記內文。
- session 是呼叫端帶的串名；沒帶時，伺服器用路由表猜（某專案只有一串訂閱就算那一串），放在 guess，不混進 session。
- 寫紀錄失敗只印一行，不擋寫入（記憶本身已經寫好了）。
- summary() 給記憶頁的 GET /board/api/memory-writes 用；week_count() 給寫入工具回傳「本週第幾筆」。
"""
import datetime as dt
import json
import os
import threading

def _tz():
    try:
        return dt.timezone(dt.timedelta(hours=float(os.environ.get("TZ_OFFSET_HOURS") or 8)))
    except (TypeError, ValueError, OverflowError):
        return dt.timezone(dt.timedelta(hours=8))


TPE = _tz()  # 「本週」「今天」照伺服器設定的時區（TZ_OFFSET_HOURS，預設 +8）算
ACTIONS = ("add", "update", "delete")
TYPES = ("decision", "note", "status", "experience")
MAX_DAYS = 90


def default_path() -> str:
    return os.environ.get("WRITES_LOG") or os.path.join(os.environ.get("MONITOR_DIR", "/metrics"), "memory-writes.jsonl")


def person(agent: str) -> str:
    """公告欄「一個端點一個代表」：claude-* 都算 claude、hermes-* 都算 hermes；其他（例如 codex 每台）照原名各算一個。"""
    a = (agent or "").strip().lower() or "unknown"
    base = a.split("-")[0]
    if base in ("claude", "hermes"):
        return base
    return a


def _parse_ts(s):
    try:
        t = dt.datetime.fromisoformat(str(s))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=TPE)


def _week_start(now: dt.datetime) -> dt.datetime:
    d = now.astimezone(TPE)
    return (d - dt.timedelta(days=d.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


class WriteLog:
    def __init__(self, path: str | None = None):
        self.path = path or default_path()
        self.make_dir = bool(path or os.environ.get("WRITES_LOG"))  # 明講檔案位置才幫忙建資料夾
        # 沒明講位置、也沒設 MONITOR_DIR、又是在 Windows（本機跑測試或假站）：不寫，免得寫到磁碟根目錄的 metrics 資料夾
        self.off = not (path or os.environ.get("WRITES_LOG") or os.environ.get("MONITOR_DIR") or os.name != "nt")
        self.lock = threading.Lock()
        self._week = None   # (週一日期字串, {person: 筆數})：本週筆數的快取，第一次用時掃一次檔
        self._mtime = None

    # ---- 讀
    def rows(self) -> list:
        try:
            with open(self.path, encoding="utf-8", errors="replace") as f:  # 壞掉的字只毀那一行
                lines = f.readlines()
        except OSError:
            return []
        out = []
        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            try:
                r = json.loads(ln)
            except ValueError:
                continue  # 寫到一半斷電的半行：跳過，不讓整頁壞掉
            t = _parse_ts(r.get("ts")) if isinstance(r, dict) else None
            if t:
                r["_t"] = t
                out.append(r)
        return out

    def _week_counts(self, now: dt.datetime) -> dict:
        ws = _week_start(now)
        key = ws.date().isoformat()
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            mtime = None
        if not self._week or self._week[0] != key or mtime != self._mtime:
            counts = {}
            we = ws + dt.timedelta(days=7)
            for r in self.rows():
                if ws <= r["_t"] < we:
                    p = person(r.get("agent"))
                    counts[p] = counts.get(p, 0) + 1
            self._week = (key, counts)
            self._mtime = mtime
        return self._week[1]

    def week_count(self, agent: str, now: dt.datetime | None = None) -> int:
        with self.lock:
            return self._week_counts(now or dt.datetime.now(TPE)).get(person(agent), 0)

    # ---- 寫
    def record(self, agent: str, action: str, type_: str, project: str, memory_id: str, chars: int,
               session: str = "", guess: str = "", now: dt.datetime | None = None):
        """追加一筆，回這個身分本週第幾筆；寫不進去回 None（不丟例外）。"""
        now = (now or dt.datetime.now(TPE)).astimezone(TPE)
        row = {"ts": now.isoformat(timespec="seconds"), "agent": agent or "unknown", "session": session or "",
               "guess": "" if session else (guess or ""), "action": action, "type": type_ or "",
               "project": project or "", "id8": (memory_id or "")[:8], "chars": int(chars or 0)}
        if self.off:
            return None
        try:
            with self.lock:
                counts = self._week_counts(now)
                d = os.path.dirname(self.path)
                if d and not os.path.isdir(d):
                    if not self.make_dir:  # 預設位置（/metrics）是 docker 掛進來的；不在就是本機或測試，不自己亂建資料夾
                        return None
                    os.makedirs(d, exist_ok=True)
                with open(self.path, "a+b") as f:
                    if f.tell():  # 上次寫到一半斷電、沒換行：先補換行，別把這筆黏在壞掉的那行後面
                        f.seek(-1, os.SEEK_END)
                        torn = f.read(1) != b"\n"
                    else:
                        torn = False
                    f.write((("\n" if torn else "") + json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
                p = person(agent)
                counts[p] = counts.get(p, 0) + 1
                try:
                    self._mtime = os.path.getmtime(self.path)
                except OSError:
                    self._mtime = None
                return counts[p]
        except Exception as e:  # 紀錄是附加功能，壞了不能擋記憶寫入
            print(f"[寫入紀錄] 寫不進 {self.path}：{type(e).__name__}: {e}", flush=True)
            return None

    # ---- 彙總
    def summary(self, days: int = 7, now: dt.datetime | None = None, titles: dict | None = None) -> dict:
        """最近 days 天（含今天，台北時間）每人、每串、每天、每類筆數；另給本週（週一起）每人筆數。"""
        try:
            days = int(days)
        except (TypeError, ValueError):
            days = 7
        days = max(1, min(MAX_DAYS, days))
        now = (now or dt.datetime.now(TPE)).astimezone(TPE)
        today = now.date()
        start = dt.datetime.combine(today - dt.timedelta(days=days - 1), dt.time(), TPE)
        ws = _week_start(now)
        titles = titles or {}
        rows = self.rows()
        first = min((r["_t"] for r in rows), default=None)
        dates = [(today - dt.timedelta(days=days - 1 - i)).isoformat() for i in range(days)]
        daily = {d: {"date": d, "count": 0, "by_person": {}} for d in dates}
        people, by_type, by_action = {}, {t: 0 for t in TYPES}, {a: 0 for a in ACTIONS}
        recent = []
        for r in rows:
            t = r["_t"]
            in_range, in_week = t >= start, t >= ws
            if not (in_range or in_week):
                continue
            p = person(r.get("agent"))
            pe = people.setdefault(p, {"who": p, "count": 0, "week": 0, "by_action": {a: 0 for a in ACTIONS},
                                       "by_type": {}, "sessions": {}})
            if in_week:
                pe["week"] += 1
            if not in_range:
                continue
            act, typ = r.get("action") or "", r.get("type") or ""
            pe["count"] += 1
            if act in pe["by_action"]:
                pe["by_action"][act] += 1
            pe["by_type"][typ] = pe["by_type"].get(typ, 0) + 1
            if act in by_action:
                by_action[act] += 1
            if typ:
                by_type[typ] = by_type.get(typ, 0) + 1
            # 每串：claude 看串名；hermes 看是哪一個人格；codex 每台本來就分開，看有沒有帶串名
            agent = (r.get("agent") or "").lower()
            sess, guessed = r.get("session") or "", False
            if not sess and r.get("guess"):
                sess, guessed = r["guess"], True
            if p == "hermes" and not sess:
                sess = agent
            key = sess or ""
            se = pe["sessions"].setdefault(key, {"session": key, "title": titles.get(key, "") if key else "",
                                                 "count": 0, "guessed": 0})
            se["count"] += 1
            if guessed:
                se["guessed"] += 1
            d = t.astimezone(TPE).date().isoformat()
            if d in daily:
                daily[d]["count"] += 1
                daily[d]["by_person"][p] = daily[d]["by_person"].get(p, 0) + 1
            recent.append(r)
        recent.sort(key=lambda r: r["_t"], reverse=True)
        plist = []
        for pe in people.values():
            pe["sessions"] = sorted(pe["sessions"].values(), key=lambda s: (-s["count"], s["session"] == "", s["session"]))
            plist.append(pe)
        plist.sort(key=lambda x: (-x["week"], -x["count"], x["who"]))
        return {
            "days": days, "from": dates[0], "to": dates[-1], "week_start": ws.date().isoformat(),
            "since": first.astimezone(TPE).date().isoformat() if first else None,
            "total": sum(x["count"] for x in plist), "week_total": sum(x["week"] for x in plist),
            "people": plist, "daily": [daily[d] for d in dates], "by_type": by_type, "by_action": by_action,
            "recent": [{"ts": r["ts"], "who": person(r.get("agent")), "agent": r.get("agent"),
                        "session": r.get("session") or r.get("guess") or "", "guessed": not r.get("session") and bool(r.get("guess")),
                        "action": r.get("action"), "type": r.get("type"), "project": r.get("project"), "id8": r.get("id8")}
                       for r in recent[:10]],
        }
