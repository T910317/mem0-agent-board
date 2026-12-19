"""機器狀態（DGX Spark 頁 /board/spark 的資料來源）。

每台機器用排程每分鐘跑一次 tools/hoststat/report.py，把 nvidia-smi、溫度、記憶體、
SSD 健康與剩餘空間、模型服務活著沒，整理成一小包 JSON 推來 POST /hoststat/report。
伺服器只收「白名單欄位」、數字限範圍、字串限長度，存最新一筆加最近 3 小時的小折線，
寫進 MONITOR_DIR/hoststat.json（重啟不會整頁變空白）。

為什麼用「推」不用「拉」：圓桌不必拿 SSH 鑰匙去敲機器的門；某台超過 STALE_SEC 秒沒寄來，
頁面就直接標「沒回報」，順便告訴你哪台掉線。收件口只認 RT_HOSTSTAT_TOKEN（只能寫機器狀態，
讀不到記憶、發不了信）；沒設這把權杖整個功能就是關著（404）。
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time

DIR = os.environ.get("MONITOR_DIR", "/metrics")
STALE_SEC = int(os.environ.get("RT_HOSTSTAT_STALE", "180") or 180)
MAX_HOSTS = 8
MAX_BODY = 32 * 1024
MIN_GAP = 10          # 同一台兩次回報至少隔幾秒（擋迴圈狂送）
HIST_KEEP = 3 * 3600  # 小折線保留多久
HOST_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")

# 欄位白名單：("num", 下限, 上限) / ("str", 最長) / ("bool",) / dict＝子物件 / ["list", 最多幾筆, 子結構]
_N = lambda lo, hi: ("num", lo, hi)
_S = lambda n: ("str", n)
_B = ("bool",)
GPU = {"name": _S(60), "temp": _N(-50, 200), "util": _N(0, 100), "mem_util": _N(0, 100), "power": _N(0, 5000),
       "power_limit": _N(0, 5000), "mem_used": _N(0, 1e7), "mem_total": _N(0, 1e7), "clock_sm": _N(0, 1e5),
       "fan": _N(0, 100), "throttle": _S(120)}
DISK = {"mount": _S(80), "dev": _S(60), "model": _S(80), "label": _S(40), "size": _N(0, 1e17), "used": _N(0, 1e17),
        "avail": _N(0, 1e17), "health": _S(12), "wear_used": _N(0, 255), "spare": _N(0, 100), "temp": _N(-50, 200),
        "written_tb": _N(0, 1e6), "power_on_hours": _N(0, 1e7), "media_errors": _N(0, 1e12), "note": _S(160)}
SCHEMA = {
    "label": _S(40), "role": _S(60), "ip": _S(45), "hostname": _S(64), "os": _S(80), "uptime_s": _N(0, 1e10),
    "collector": _S(20),
    "cpu": {"load1": _N(0, 1e4), "load5": _N(0, 1e4), "load15": _N(0, 1e4), "cores": _N(0, 4096), "temp": _N(-50, 200),
            "util": _N(0, 100)},
    "mem": {"total": _N(0, 1e8), "used": _N(0, 1e8), "avail": _N(0, 1e8), "swap_used": _N(0, 1e8)},
    "gpu": ["list", 8, GPU],
    "disks": ["list", 8, DISK],
    "service": {"name": _S(60), "model": _S(80), "up": _B, "code": _N(0, 999), "ms": _N(0, 1e6), "note": _S(160)},
    "notes": ["list", 10, _S(200)],
}
_HEALTH = {"ok", "warn", "bad", "unknown"}
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def _clean(v, spec):
    if isinstance(spec, dict):
        if not isinstance(v, dict):
            return None
        out = {}
        for k, sub in spec.items():
            if k in v:
                c = _clean(v[k], sub)
                if c is not None and c != {} and c != []:
                    out[k] = c
        return out
    if isinstance(spec, list):
        if not isinstance(v, list):
            return None
        out = [c for c in (_clean(x, spec[2]) for x in v[:spec[1]]) if c not in (None, {})]
        return out
    kind = spec[0]
    if kind == "num":
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return None
        return v if spec[1] <= v <= spec[2] else None
    if kind == "str":
        if not isinstance(v, str):
            return None
        return _CTRL.sub(" ", v).strip()[:spec[1]] or None
    if kind == "bool":
        return v if isinstance(v, bool) else None
    return None


def clean_report(data) -> dict:
    """只留白名單欄位；健康字樣只收 ok/warn/bad/unknown。"""
    out = _clean(data, SCHEMA) or {}
    for d in out.get("disks", []):
        if d.get("health") not in _HEALTH:
            d.pop("health", None)
    return out


class HostStat:
    def __init__(self, path: str | None = None, now=time.time):
        self.path = path or os.path.join(DIR, "hoststat.json")
        self.now = now
        self.lock = threading.Lock()
        self.hosts: dict = {}
        self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            hosts = data.get("hosts", {}) if isinstance(data, dict) else {}
            for k, v in list(hosts.items())[:MAX_HOSTS]:
                if HOST_RE.match(k) and isinstance(v, dict):
                    self.hosts[k] = {"at": float(v.get("at") or 0), "data": clean_report(v.get("data") or {}),
                                     "hist": [h for h in v.get("hist", []) if isinstance(h, list) and len(h) == 4][-200:],
                                     "first": float(v.get("first") or v.get("at") or 0)}
        except FileNotFoundError:
            pass
        except Exception as e:  # 壞檔不擋服務：當作沒有資料，下一次回報重寫
            print(f"[機器狀態] 讀 {self.path} 失敗，當作空的：{type(e).__name__}", flush=True)

    def _save(self):
        tmp = self.path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"schema": 1, "hosts": self.hosts}, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except Exception as e:
            print(f"[機器狀態] 寫 {self.path} 失敗：{type(e).__name__}", flush=True)
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def report(self, payload) -> dict:
        """收一包回報。回 {"ok": True} 或 {"ok": False, "status": 4xx, "error": "..."}。"""
        if not isinstance(payload, dict):
            return {"ok": False, "status": 400, "error": "要 JSON 物件"}
        host = payload.get("host")
        if not isinstance(host, str) or not HOST_RE.match(host):
            return {"ok": False, "status": 400, "error": "host 要是小寫英數與減號（例如 gb10-2cfb）"}
        now = self.now()
        with self.lock:
            old = self.hosts.get(host)
            if old is None and len(self.hosts) >= MAX_HOSTS:
                return {"ok": False, "status": 409, "error": f"最多 {MAX_HOSTS} 台"}
            if old and now - old["at"] < MIN_GAP:
                return {"ok": False, "status": 429, "error": "太頻繁"}
            data = clean_report(payload)
            g = (data.get("gpu") or [{}])[0]
            point = [int(now), g.get("temp"), g.get("util"), g.get("power")]
            hist = [h for h in (old or {}).get("hist", []) if now - h[0] <= HIST_KEEP] + [point]
            first = old["first"] if old and now - old["at"] <= STALE_SEC else now  # 這一段連續在線從何時開始
            self.hosts[host] = {"at": now, "data": data, "hist": hist[-200:], "first": first}
            self._save()
        return {"ok": True}

    def forget(self, host: str) -> bool:
        with self.lock:
            gone = self.hosts.pop(host, None) is not None
            if gone:
                self._save()
            return gone

    def view(self) -> dict:
        now = self.now()
        out = []
        with self.lock:
            for key in sorted(self.hosts):
                h = self.hosts[key]
                age = max(0, now - h["at"])
                out.append({"key": key, "age_s": round(age), "fresh": age <= STALE_SEC, "at": h["at"],
                            "online_since": h.get("first"), "data": h["data"], "hist": h["hist"]})
        return {"now": now, "stale_after_s": STALE_SEC, "hosts": out}
