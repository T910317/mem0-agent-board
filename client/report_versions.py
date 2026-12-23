#!/usr/bin/env python3
"""把這台電腦裝了什麼、幾版，報給圓桌的版本看板（versions_report）。只看不改，不會升級任何程式。只用 Python 標準函式庫。

  python3 report_versions.py --dry-run      只印出會送什麼，不送
  python3 report_versions.py                送出；每天排程跑一次就好，超過兩天沒送，看板會標紅
  python3 report_versions.py --refresh      先讓 Homebrew 更新目錄（brew update，也會更新 brew 自己）再比，不然「最新版」可能是舊的

會看的東西（有才看）：
  Homebrew 套件與 App、npm 全域套件、常見的 AI 命令列工具、macOS 的 /Applications、Debian／Ubuntu 待更新的套件數。
只送名稱與版本號；不送路徑、設定、帳號，也不送環境變數。
工具的最新版會去問 registry.npmjs.org（只送套件名）；加 --offline 就不問。

選填設定 ~/.config/roundtable/versions.json：
  {"machine": "mini",
   "tools": {"mytool": "npm 套件名，或空字串"},
   "skip": ["不想報的名稱"],
   "policy": {"gh": "auto", "node": "ask"},
   "watch": [{"name": "用量上報", "path": "~/logs/upload.log", "hours": 2}]}
  policy：auto＝排程會更新、self＝程式自己會更新、ask＝只提醒。
  watch：盯排程有沒有真的在跑。檔案超過這麼多小時沒更新就報「停了」；程式版本是新的、排程卻死了，靠這個才看得到。
圓桌連線設定同 rt_client.py（RT_URL／RT_TOKEN）。圓桌要設 RT_VERSION_BOARD=1 才收。
"""
import argparse
import json
import os
import platform
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rt_client  # noqa: E402

CONF = Path.home() / ".config" / "roundtable" / "versions.json"
# 命令列工具 → 查最新版用的 npm 套件（空的就只報版本）。會一執行就自己更新的工具不放進來
TOOLS = {"claude": "@anthropic-ai/claude-code", "codex": "@openai/codex", "gemini": "@google/gemini-cli",
         "opencode": "opencode-ai", "grok": "@xai-official/grok", "gh": "", "git": "", "node": "", "uv": ""}
MORE_PATH = ("/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin"))  # 排程的 PATH 通常很短
VER = re.compile(r"\d+(?:\.\d+)+(?:-[A-Za-z][A-Za-z0-9.]*)?")


def run(*cmd, timeout=120, nil=""):
    """跑一個唯讀指令，回標準輸出；沒裝、逾時、或失敗又沒輸出就回 nil。npm outdated 有落後時結束碼也是 1，所以有輸出就照收。"""
    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
                           env=dict(os.environ, LC_ALL="C", HOMEBREW_NO_AUTO_UPDATE="1", HOMEBREW_NO_ENV_HINTS="1"))
    except (OSError, subprocess.SubprocessError):
        return nil
    if p.returncode and not p.stdout.strip():
        return nil
    return p.stdout.decode("utf-8", errors="replace")


def as_json(text: str) -> dict:
    try:
        d = json.loads(text)
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def brew(refresh: bool) -> list:
    if not shutil.which("brew"):
        return []
    if refresh:
        run("brew", "update", timeout=300)
    old = as_json(run("brew", "outdated", "--greedy", "--json=v2"))
    out = []
    for kind, flag in (("formulae", "--formula"), ("casks", "--cask")):
        latest = {d.get("name"): d for d in old.get(kind) or [] if isinstance(d, dict)}
        for ln in run("brew", "list", flag, "--versions").splitlines():
            name, *vers = ln.split()
            if not vers:
                continue
            it = {"name": name, "current": vers[-1], "latest": vers[-1], "source": "brew"}
            if name in latest:
                it["latest"] = str(latest[name].get("current_version") or "")
                if latest[name].get("pinned"):
                    it["note"] = "釘住不更新"
            elif not old:
                it.pop("latest")  # 查不到落後清單，不要假裝是最新
            out.append(it)
    return out


def npm() -> list:
    if not shutil.which("npm"):
        return []
    have = as_json(run("npm", "ls", "-g", "--depth=0", "--json")).get("dependencies") or {}
    raw = run("npm", "outdated", "-g", "--json", nil=None)
    old = as_json(raw or "")
    known = raw is not None and (not raw.strip() or bool(old))  # 沒輸出＝都是最新；逾時或看不懂＝不知道
    out = []
    for name, d in have.items():
        cur = d.get("version") if isinstance(d, dict) else None
        if not cur:
            continue
        it = {"name": name, "current": cur, "source": "npm"}
        o = old.get(name)
        o = o[0] if isinstance(o, list) and o else o
        if isinstance(o, dict) and o.get("latest"):
            it["latest"] = o["latest"]
        elif known and "error" not in old:
            it["latest"] = cur
        out.append(it)
    return out


def npm_latest(pkg: str) -> str:
    try:
        url = "https://registry.npmjs.org/" + urllib.parse.quote(pkg, safe="@") + "/latest"
        with urllib.request.urlopen(url, timeout=15) as r:
            return str(json.loads(r.read(4 << 20)).get("version") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def cli(tools: dict, offline: bool) -> list:
    out = []
    for name, pkg in tools.items():
        exe = shutil.which(name)
        if not exe:
            continue
        real = os.path.realpath(exe)
        if "/node_modules/" in real or "/Cellar/" in real:
            continue  # npm、Homebrew 那邊已經報過同一份
        m = VER.search(run(exe, "--version", timeout=30))
        if not m:
            out.append({"name": name, "source": "cli", "note": "問不到版本"})
            continue
        it = {"name": name, "current": m.group(0), "source": "cli"}
        lat = npm_latest(pkg) if pkg and not offline else ""
        if lat:
            it["latest"] = lat
        out.append(it)
    return out


def apps() -> list:
    out = []
    for root in (Path("/Applications"), Path.home() / "Applications"):
        for app in sorted(root.glob("*.app")) if root.is_dir() else []:
            try:
                info = plistlib.loads((app / "Contents" / "Info.plist").read_bytes())
            except Exception:  # 壞掉或沒權限讀的 App 略過
                continue
            ver = info.get("CFBundleShortVersionString")
            if not ver or str(info.get("CFBundleIdentifier", "")).startswith("com.apple."):
                continue
            it = {"name": app.stem, "current": str(ver), "source": "app"}
            if info.get("SUFeedURL") or (app / "Contents" / "Resources" / "app-update.yml").exists():
                it["policy"] = "self"
            out.append(it)
    return out


def apt() -> list:
    if not shutil.which("apt"):
        return []
    text = run("apt", "list", "--upgradable", nil=None)
    if text is None:
        return [{"name": "系統套件", "source": "apt", "note": "問不到待更新數"}]  # 不要假裝是最新
    n = sum("[upgradable" in ln for ln in text.splitlines())
    it = {"name": "系統套件", "source": "apt", "current": "全部最新" if not n else f"{n} 項待更新", "pending": n}
    if Path("/var/run/reboot-required").exists():
        it.update(note="更新裝好了，要重開機才生效", pending=max(n, 1))
    return [it]


def watch(rows, now: float) -> list:
    out = []
    for w in rows if isinstance(rows, list) else []:
        if not isinstance(w, dict) or not w.get("name") or not w.get("path"):
            continue
        it = {"name": str(w["name"]), "source": "排程"}
        try:
            age = (now - Path(str(w["path"])).expanduser().stat().st_mtime) / 3600
            it["current"] = f"{age:.0f} 小時前跑過" if age >= 1 else "一小時內跑過"
            if age > float(w.get("hours") or 24):
                it.update(failed=True, note="排程可能停了")
        except (OSError, ValueError, TypeError):
            it.update(failed=True, note="找不到它的紀錄檔")
        out.append(it)
    return out


def collect(conf: dict, refresh=False, offline=False) -> list:
    tools = dict(TOOLS, **{str(k): str(v or "") for k, v in (conf.get("tools") or {}).items()})
    items = brew(refresh) + npm() + cli(tools, offline) + apt() + watch(conf.get("watch"), time.time())
    if platform.system() == "Darwin":
        items.append({"name": "macOS", "current": platform.mac_ver()[0], "source": "系統", "policy": "ask"})
        items += apps()
    skip, policy = set(conf.get("skip") or []), conf.get("policy") or {}
    for it in items:
        if it["name"] in policy:
            it["policy"] = policy[it["name"]]
    return [it for it in items if it["name"] not in skip]


def main() -> int:
    ap = argparse.ArgumentParser(description="回報這台電腦的程式版本給圓桌")
    ap.add_argument("--machine", default="")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    os.environ["PATH"] = os.pathsep.join([os.environ.get("PATH", ""), *MORE_PATH])
    conf = {}
    if CONF.exists():
        try:
            conf = json.loads(CONF.read_text(encoding="utf-8"))
            if not isinstance(conf, dict):
                raise ValueError
        except (OSError, ValueError):
            print(f"{CONF} 讀不懂，先修好再跑", file=sys.stderr)
            return 1
    name = a.machine or conf.get("machine") or socket.gethostname().split(".")[0]
    machine = re.sub(r"[^a-z0-9_-]+", "-", str(name).lower()).strip("-_")[:32]
    rep = {"machine": machine, "items": collect(conf, a.refresh, a.offline)}
    if a.dry_run:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        return 0
    ep = rt_client.endpoint()
    if not ep[1]:
        print("沒有圓桌權杖，設 RT_TOKEN 或 RT_TOKEN_FILE", file=sys.stderr)
        return 1
    try:
        res = rt_client.call(ep, "versions_report", {"report": rep})
    except Exception as e:  # 不印例外全文，免得帶出網址
        print(f"送不出去：{type(e).__name__}", file=sys.stderr)
        return 1
    r = res[0] if res else {}
    if not r.get("ok"):
        print(r.get("error") or "圓桌沒有回應", file=sys.stderr)
        return 1
    print(f"{machine}：送了 {r['items']} 項，落後 {r['behind']} 項，出事 {r['failed']} 項")
    return 0


if __name__ == "__main__":
    sys.exit(main())
