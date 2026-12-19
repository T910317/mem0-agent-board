#!/usr/bin/env python3
"""把這台機器的狀態推給圓桌的 DGX Spark 頁（POST /hoststat/report）。

給 systemd timer 每分鐘跑一次（見同資料夾 rt-hoststat.service／.timer），只讀不改：
nvidia-smi、/proc（記憶體、負載、CPU 忙碌）、/sys 溫度、df、smartctl（SSD 健康與壽命）、
模型服務的 /v1/models（只看有沒有回應，401 也算活著，不帶金鑰）。
任何一項讀不到就略過並寫進 notes，不會整包失敗。只用 Python 標準函式庫。

設定（環境變數，通常放 /etc/rt-hoststat.env）：
  RT_URL            圓桌網址，例如 http://192.168.100.93:8890
  RT_TOKEN_FILE     權杖檔（預設 /etc/rt-hoststat.token，權限 600）
  HOST_KEY          代號，例如 gb10-2cfb
  HOST_ROLE         一句話角色，例如「主節點・跑 DeepSeek 1214」
  DISKS             要看的掛載點與名稱，例如 "/=內建 SSD,/mnt/scratch=外接 SSD"
  SERVICE_URL       模型服務，例如 http://127.0.0.1:8888/v1/models（沒設＝不看）
  SERVICE_NAME / SERVICE_MODEL  顯示用
加 --dry-run 只印出要送的 JSON。
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

NOTES = []


def run(cmd, timeout=8):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.stdout if p.returncode in (0, 4) or p.stdout else None  # smartctl 有警告時回非 0 但照樣有輸出
    except (OSError, subprocess.TimeoutExpired):
        return None


def f(v):
    try:
        v = float(str(v).strip())
        return v
    except (TypeError, ValueError):
        return None  # nvidia-smi 的 [N/A]、Not Supported


def gpu():
    fields = "name,temperature.gpu,utilization.gpu,utilization.memory,power.draw,power.limit,memory.used,memory.total,clocks.sm,clocks_throttle_reasons.active"
    out = run(["nvidia-smi", "--query-gpu=" + fields, "--format=csv,noheader,nounits"])
    if out is None:
        NOTES.append("nvidia-smi 讀不到")
        return []
    res = []
    for line in out.strip().splitlines():
        c = [x.strip() for x in line.split(",")]
        if len(c) < 10:
            continue
        g = {"name": c[0], "temp": f(c[1]), "util": f(c[2]), "mem_util": f(c[3]), "power": f(c[4]),
             "power_limit": f(c[5]), "mem_used": f(c[6]), "mem_total": f(c[7]), "clock_sm": f(c[8])}
        try:
            th = int(c[9], 16)
            # 只標真的在降頻的原因（閒置降頻 0x1 不算）
            why = [n for b, n in ((0x4, "功耗上限"), (0x8, "硬體降頻"), (0x20, "溫度(軟)"), (0x40, "溫度(硬)"),
                                  (0x80, "電源煞車")) if th & b]
            if why:
                g["throttle"] = "、".join(why)
        except ValueError:
            pass
        res.append({k: v for k, v in g.items() if v is not None})
    return res


def mem():
    m = {}
    try:
        for line in open("/proc/meminfo"):
            k, v = line.split(":", 1)
            m[k] = int(v.split()[0]) / 1024  # MiB
    except OSError:
        NOTES.append("記憶體讀不到")
        return {}
    total, avail = m.get("MemTotal"), m.get("MemAvailable")
    return {"total": total, "avail": avail, "used": total - avail if total and avail else None,
            "swap_used": (m.get("SwapTotal", 0) - m.get("SwapFree", 0))}


def cpu():
    c = {"cores": os.cpu_count()}
    try:
        c["load1"], c["load5"], c["load15"] = os.getloadavg()
    except OSError:
        pass

    def stat():
        a = open("/proc/stat").readline().split()[1:]
        a = list(map(int, a))
        return sum(a), a[3] + (a[4] if len(a) > 4 else 0)
    try:
        t0, i0 = stat()
        time.sleep(0.5)
        t1, i1 = stat()
        c["util"] = round(100 * (1 - (i1 - i0) / max(1, t1 - t0)), 1)
    except (OSError, ValueError):
        pass
    temps = []
    for z in sorted(os.listdir("/sys/class/thermal")) if os.path.isdir("/sys/class/thermal") else []:
        try:
            kind = open(f"/sys/class/thermal/{z}/type").read().strip().lower()
            t = int(open(f"/sys/class/thermal/{z}/temp").read()) / 1000
            if 0 < t < 150 and "gpu" not in kind:
                temps.append(t)
        except (OSError, ValueError):
            continue
    if temps:
        c["temp"] = max(temps)
    return {k: v for k, v in c.items() if v is not None}


def parent_dev(src):
    """/dev/nvme0n1p2 → /dev/nvme0n1；/dev/sda1 → /dev/sda；LVM、dm 交給 lsblk 找。"""
    out = run(["lsblk", "-no", "PKNAME", src])
    names = [x.strip() for x in (out or "").splitlines() if x.strip()]
    if names:
        dev = "/dev/" + names[-1]
        deeper = run(["lsblk", "-no", "PKNAME", dev])
        deeper = [x.strip() for x in (deeper or "").splitlines() if x.strip()]
        return "/dev/" + deeper[-1] if deeper else dev
    return re.sub(r"(nvme\d+n\d+)p\d+$|(sd[a-z]+)\d+$", lambda m: m.group(1) or m.group(2), src)


def smart(dev):
    d = {}
    out = None
    for extra in ([], ["-d", "sat"], ["-d", "sntasmedia"], ["-d", "sntrealtek"], ["-d", "sntjmicron"]):
        out = run(["smartctl", "-j", "-a"] + extra + [dev], timeout=15)
        try:
            j = json.loads(out or "")
        except ValueError:
            j = None
        if j and (j.get("smart_status") or j.get("nvme_smart_health_information_log") or j.get("ata_smart_attributes")):
            break
        j = None
    if out is None and not shutil.which("smartctl"):
        return {"note": "沒裝 smartctl（apt install smartmontools）"}
    if not j:
        return {"note": "外接盒不讓讀健康資料"}
    d["model"] = j.get("model_name")
    passed = (j.get("smart_status") or {}).get("passed")
    d["health"] = "ok" if passed is True else "bad" if passed is False else "unknown"
    nv = j.get("nvme_smart_health_information_log")
    if nv:
        d["wear_used"] = nv.get("percentage_used")
        d["spare"] = nv.get("available_spare")
        d["media_errors"] = nv.get("media_errors")
        if nv.get("data_units_written") is not None:
            d["written_tb"] = nv["data_units_written"] * 512000 / 1e12
        if nv.get("critical_warning"):
            d["health"] = "warn" if d["health"] == "ok" else d["health"]
    else:  # SATA：常見的壽命屬性
        for a in (j.get("ata_smart_attributes") or {}).get("table", []):
            if a.get("id") in (169, 173, 177, 231, 233) and a.get("value") is not None and "wear_used" not in d:
                d["wear_used"] = max(0, 100 - a["value"])
    d["temp"] = (j.get("temperature") or {}).get("current")
    d["power_on_hours"] = (j.get("power_on_time") or {}).get("hours")
    return {k: v for k, v in d.items() if v is not None}


def disks():
    res = []
    spec = os.environ.get("DISKS", "/=內建 SSD")
    for part in [p for p in spec.split(",") if p.strip()]:
        mount, _, label = part.partition("=")
        mount = mount.strip()
        if not os.path.ismount(mount):
            res.append({"mount": mount, "label": label.strip() or mount, "note": "沒掛上"})
            continue
        u = shutil.disk_usage(mount)
        src = (run(["findmnt", "-no", "SOURCE", mount]) or "").strip().split("[")[0]
        d = {"mount": mount, "label": label.strip() or mount, "size": u.total, "used": u.used, "avail": u.free}
        if src.startswith("/dev/"):
            dev = parent_dev(src)
            d["dev"] = dev
            d.update(smart(dev))
        res.append(d)
    return res


def service():
    url = os.environ.get("SERVICE_URL", "").strip()
    if not url:
        return None
    s = {"name": os.environ.get("SERVICE_NAME", "模型服務"), "model": os.environ.get("SERVICE_MODEL", "") or None}
    t = time.monotonic()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=5) as r:
            s["code"] = r.status
    except urllib.error.HTTPError as e:
        s["code"] = e.code  # 401／403＝有在跑，只是要金鑰
    except Exception as e:
        s["up"] = False
        s["note"] = type(e).__name__
    s["ms"] = round((time.monotonic() - t) * 1000)
    if "up" not in s:
        s["up"] = s["code"] < 500
    return {k: v for k, v in s.items() if v is not None}


def my_ip(target):
    try:
        host = re.sub(r"^https?://", "", target).split("/")[0].rsplit(":", 1)[0]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((host, 9))
            return s.getsockname()[0]
    except OSError:
        return None


def main():
    rt = os.environ.get("RT_URL", "").rstrip("/")
    host = os.environ.get("HOST_KEY") or socket.gethostname().lower()
    try:
        uptime = float(open("/proc/uptime").read().split()[0])
    except OSError:
        uptime = None
    report = {"host": host, "role": os.environ.get("HOST_ROLE") or None, "hostname": socket.gethostname(),
              "ip": my_ip(rt) if rt else None, "uptime_s": uptime, "collector": "1",
              "cpu": cpu(), "mem": mem(), "gpu": gpu(), "disks": disks(), "service": service()}
    report["notes"] = NOTES
    report = {k: v for k, v in report.items() if v not in (None, [], {})}
    body = json.dumps(report, ensure_ascii=False).encode("utf-8")
    if "--dry-run" in sys.argv or not rt:
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0
    token = open(os.environ.get("RT_TOKEN_FILE", "/etc/rt-hoststat.token")).read().strip()
    req = urllib.request.Request(rt + "/hoststat/report", data=body, method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
    except urllib.error.HTTPError as e:
        print(f"圓桌回 {e.code}：{e.read()[:200]!r}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"送不到圓桌：{type(e).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
