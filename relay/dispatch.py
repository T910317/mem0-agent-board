"""叫醒員：轉送站的「最後一哩」，給「不想開一個串一直等信」的人用。

以前的最後一哩是一個一直開著的 AI 對話串在等信（等的每一分鐘都在燒額度，重開機也不會自己掛回）。
叫醒員反過來：它本身不是 AI，只是一支小程式。便宜的計時器（systemd timer、cron、Windows 工作排程器、
docker 的 restart）每隔幾分鐘叫它一次，它去轉送站看有沒有信：
  - 沒信：什麼都不做就結束（不花任何 AI 額度）。
  - 有信：用官方的無頭模式（`claude -p`、`codex exec`）起一個 AI 處理這封信，處理完就結束，回去睡。
  - 那家 AI 額度用完：記下「這家冷卻到幾點」，同一封信立刻交給清單上的下一家，並附上前一家做到哪（輸出尾巴）。
  - 全部都在冷卻：不去領信（信留在轉送站，額度回來再做；太久沒人領轉送站的看門狗會寄警報）。

只用官方支援的叫醒方式：計時器叫程式、程式叫各家官方 CLI 的無頭模式。不做反向代理、不拿各家的登入憑證去打 API。
引擎用的是那台電腦上已經登入的官方 CLI，叫醒員不碰它們的帳號。

只用標準函式庫。用法：
  python dispatch.py --once        領一批、做完、結束（給計時器用；這是主要用法）
  python dispatch.py --loop 120    每 120 秒做一次 --once（給 docker restart=always 用）
  python dispatch.py --status      印出哪家在冷卻、最近幾次做了什麼，不連任何東西

環境變數
  RELAY_URL         轉送站網址，例 http://relay:8891（必填）
  RELAY_TOKEN       跟轉送站同一把（必填；只用來連轉送站，不會交給 AI）
  DISPATCH_ONLY     領哪一類信：claude（路由表上的串，預設）、headless（無頭身分；通常交給金魚審查員）、空字串＝全部
  DISPATCH_LABELS   只領這些收件標籤（逗號分隔），空＝不限
  DISPATCH_ENGINES  依序試哪幾家，預設 claude,codex
  ENGINE_<名字>     那家的指令，預設 ENGINE_CLAUDE="claude -p"、ENGINE_CODEX="codex exec --skip-git-repo-check -"；
                    指令裡有 {prompt} 就把交辦單當參數，沒有就從 stdin 給。要讓 claude -p 能用圓桌，
                    在這裡加 --allowedTools（例：claude -p --allowedTools mcp__圓桌伺服器名）
  DISPATCH_WORKDIR  AI 在哪個資料夾跑，預設 ~/roundtable-dispatch
  COOLDOWN_MINUTES  額度用完的那家冷卻多久，預設 60
  ENGINE_TIMEOUT    一次最多跑幾秒，預設 1800
  QUOTA_PATTERNS    看到這些字（正規式、不分大小寫）又結束碼不是 0，就算「額度用完」，有預設
  DISPATCH_MAX_ITEMS  一次最多做幾封，預設 3（其他留給下一次）
  DISPATCH_STATE    狀態檔（冷卻、最近紀錄），預設 ./data/dispatch/state.json
"""
from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import goldfish as G  # noqa: E402  只借遮罩（redact、add_secrets）

VERSION = "0.1.0"
DEFAULT_ENGINES = {
    "claude": "claude -p",
    "codex": "codex exec --skip-git-repo-check -",
}
DEFAULT_QUOTA = (r"usage limit|rate[ _-]?limit|quota|limit reached|hit your limit|too many requests|\b429\b"
                 r"|credit balance|out of credits|insufficient credits|resets? at|try again (?:at|in|later)")
HISTORY_KEEP = 50
TAIL = 1500  # 交給下一家的「前一家做到哪」最多幾字
# 交給 AI 的環境變數不帶這些（叫醒員自己的權杖）
DROP_ENV_PREFIX = ("RELAY_TOKEN", "RT_TOKEN", "GOLDFISH_TOKENS", "MCP_TOKEN_")


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


class Config:
    def __init__(self, env: dict | None = None):
        env = os.environ if env is None else env
        self.relay_url = (env.get("RELAY_URL") or "").rstrip("/")
        self.relay_token = env.get("RELAY_TOKEN") or ""
        self.only = (env.get("DISPATCH_ONLY", "claude") or "").strip().lower()
        self.labels = [x.strip() for x in (env.get("DISPATCH_LABELS") or "").split(",") if x.strip()]
        self.order = [x.strip().lower() for x in (env.get("DISPATCH_ENGINES") or "claude,codex").split(",") if x.strip()]
        self.engines = dict(DEFAULT_ENGINES)
        for k, v in env.items():
            if k.startswith("ENGINE_") and k != "ENGINE_TIMEOUT" and (v or "").strip():
                self.engines[k[len("ENGINE_"):].lower()] = v.strip()
        self.workdir = Path(os.path.expanduser(env.get("DISPATCH_WORKDIR") or "~/roundtable-dispatch"))
        self.cooldown = float(env.get("COOLDOWN_MINUTES") or 60) * 60
        self.timeout = float(env.get("ENGINE_TIMEOUT") or 1800)
        try:
            self.quota = re.compile(env.get("QUOTA_PATTERNS") or DEFAULT_QUOTA, re.I)
        except re.error:
            self.quota = re.compile(DEFAULT_QUOTA, re.I)
        self.max_items = max(1, int(env.get("DISPATCH_MAX_ITEMS") or 3))
        self.state = Path(env.get("DISPATCH_STATE") or "./data/dispatch/state.json")
        G.add_secrets(self.relay_token)

    def problems(self) -> list[str]:
        out = []
        if not self.relay_url:
            out.append("沒設 RELAY_URL（轉送站網址）")
        if not self.relay_token:
            out.append("沒設 RELAY_TOKEN（跟轉送站同一把）")
        if self.only not in ("", "claude", "headless", "codex"):
            out.append("DISPATCH_ONLY 只能是 claude、headless 或空字串")
        if not self.order:
            out.append("DISPATCH_ENGINES 至少要有一家")
        missing = [e for e in self.order if e not in self.engines]
        if missing:
            out.append(f"這幾家沒有指令：{','.join(missing)}（設 ENGINE_{missing[0].upper()}）")
        if self.cooldown < 60:
            out.append("COOLDOWN_MINUTES 至少 1 分鐘")
        return out


# ---------- 狀態：哪家在冷卻、最近做了什麼 ----------
def load_state(path: Path) -> dict:
    try:
        st = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(st, dict):
            st.setdefault("cooldown", {})
            st.setdefault("history", [])
            return st
    except (OSError, ValueError):
        pass
    return {"cooldown": {}, "history": []}


def save_state(path: Path, st: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    st["history"] = st.get("history", [])[-HISTORY_KEEP:]
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def ready_engines(cfg: Config, st: dict, now: float) -> list[str]:
    """現在能用的引擎（照順序，跳過還在冷卻的）。"""
    out = []
    for e in cfg.order:
        cd = (st.get("cooldown") or {}).get(e) or {}
        if float(cd.get("until") or 0) > now:
            continue
        out.append(e)
    return out


# ---------- 交辦單（給 AI 看的，大象金魚：信裡沒寫的它都不知道，要它自己去圓桌讀） ----------
def handoff(it: dict, tried: list[dict]) -> str:
    who_ = it.get("session") or it.get("label") or ""
    lines = [
        "你是被叫醒員臨時叫起來處理一封圓桌信的 AI。你之前沒有任何上下文，所有前情都在圓桌（Lh317 MCP）裡。",
        f"你代替的收件串／身分：{who_}（收件標籤 {it.get('label', '')}）",
        f"信件編號：{it.get('id', '')}",
        f"寄件人：{it.get('from', '')}",
        f"主旨：{it.get('subject', '')}",
        f"為什麼叫你：{it.get('reason', '')}",
    ]
    if it.get("project"):
        lines.append(f"專案：{it['project']}")
    if it.get("ref"):
        lines.append(f"附的路徑／材料：{it['ref']}")
    if it.get("reply_to"):
        lines.append(f"這封是回覆：{it['reply_to']}")
    if it.get("recall"):
        lines.append("注意：寄件人已撤回這封信。照它做的事請停手，回一封說明停在哪裡就好。")
    lines += ["", "信的內文：", G.redact(str(it.get("text") or "（沒有內文）")), ""]
    if tried:
        lines.append("前面已經有別家 AI 試過，沒做完（通常是額度用完）。它們最後的輸出尾巴如下，請接著做，不要從頭重來：")
        for t in tried:
            lines.append(f"--- {t['engine']}（{t['why']}）---")
            lines.append(G.redact(t.get("tail") or "（沒有輸出）"))
        lines.append("")
    lines += [
        "做法：",
        f"1. 先看圓桌：inbox(session=\"{who_}\"{', projects=\"' + it['project'] + '\"' if it.get('project') else ''})、"
        + (f"project_status(\"{it['project']}\")" if it.get("project") else "相關專案的進度卡")
        + "，了解做到哪。",
        "2. 做信裡要你做的事；做不了就說明為什麼、卡在誰。",
        f"3. 用 message_send(reply_to=\"{it.get('id', '')}\") 回覆寄件人，寫清楚做了什麼、證據在哪。",
        "4. 中途如果可能做不完（額度、時間），先把「做到哪、下一步」寫進進度卡（project_set_status），下一家 AI 才接得下去。",
        "5. 合併、發版、刪除、對外寄信、動金鑰這類不能回頭的事，不要自己做，寄給 user 請他決定。",
    ]
    return "\n".join(lines)


def acquire_lock(path: Path):
    """拿到鎖回檔案物件；別人拿著回 False；這台不支援（Windows 沒有 fcntl）回 None（不鎖照跑）。"""
    try:
        import fcntl
    except ImportError:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    return f


def child_env() -> dict:
    return {k: v for k, v in os.environ.items() if not k.startswith(DROP_ENV_PREFIX)}


class Dispatcher:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    # 轉送站
    def http(self, method: str, url: str, body: dict | None = None, timeout: float = 20) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.cfg.relay_token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")

    def wait_url(self) -> str:
        q = {"max_wait": "0"}  # 不長輪詢：看一眼就走，有信才花錢
        if self.cfg.only:
            q["only"] = self.cfg.only
        if self.cfg.labels:
            q["labels"] = ",".join(self.cfg.labels)
        return f"{self.cfg.relay_url}/wait?{urllib.parse.urlencode(q)}"

    # 引擎
    def run_engine(self, engine: str, prompt: str) -> tuple[int, str]:
        spec = self.cfg.engines[engine]
        argv = shlex.split(spec)
        use_stdin = not any("{prompt}" in a for a in argv)
        argv = [a.replace("{prompt}", prompt) for a in argv]
        self.cfg.workdir.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.Popen(argv, cwd=str(self.cfg.workdir), env=child_env(),
                                    stdin=subprocess.PIPE if use_stdin else subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                    errors="replace", start_new_session=True)
        except OSError as e:
            return 127, f"（{engine} 起不來：{e}）"
        try:
            out, _ = proc.communicate(input=prompt if use_stdin else None, timeout=self.cfg.timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            out, _ = proc.communicate()
            return 124, (out or "") + f"\n（超過 {self.cfg.timeout:g} 秒，已停掉）"
        return proc.returncode, out or ""

    def classify(self, code: int, out: str) -> str:
        """ok／quota（額度用完，換下一家並冷卻這家）／fail（其他失敗，換下一家但不冷卻）。
        結束碼是 0 就算做完，不看內容（AI 做的事可能正好跟額度有關，不能拿字眼誤判）。"""
        if code == 0:
            return "ok"
        if self.cfg.quota.search(out[-4000:]):
            return "quota"
        return "fail"

    def handle(self, it: dict, st: dict, now: float) -> dict:
        """一封信照順序試各家；回這封的紀錄。"""
        tried: list[dict] = []
        rec = {"at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), "id": str(it.get("id", ""))[:8],
               "label": it.get("label", ""), "subject": str(it.get("subject", ""))[:60], "tries": [], "result": "沒人接"}
        for engine in ready_engines(self.cfg, st, time.time()):
            code, out = self.run_engine(engine, handoff(it, tried))
            kind = self.classify(code, out)
            rec["tries"].append({"engine": engine, "code": code, "kind": kind})
            if kind == "ok":
                rec["result"] = f"{engine} 做完"
                log(f"{it.get('label')}：信 {rec['id']} 由 {engine} 做完")
                return rec
            why = "額度用完" if kind == "quota" else f"失敗（結束碼 {code}）"
            if kind == "quota":
                st.setdefault("cooldown", {})[engine] = {
                    "until": time.time() + self.cfg.cooldown, "why": G.redact(out[-200:].strip()),
                    "since": time.strftime("%Y-%m-%d %H:%M:%S")}
            log(f"{it.get('label')}：信 {rec['id']} {engine} {why}，換下一家")
            tried.append({"engine": engine, "why": why, "tail": out[-TAIL:].strip()})
        log(f"{it.get('label')}：信 {rec['id']} 每一家都沒做完；信還在收件匣，轉送站之後會再叫，叫滿會通知寄件人")
        return rec

    def once(self) -> int:
        """計時器叫一次就跑一次；上一次還沒跑完（AI 還在做）就直接結束，不疊兩個。"""
        lock = acquire_lock(self.cfg.state.with_suffix(".lock"))
        if lock is False:
            log("上一次還在跑，這次跳過")
            return 0
        try:
            return self._once()
        finally:
            if lock:
                lock.close()

    def _once(self) -> int:
        st = load_state(self.cfg.state)
        now = time.time()
        if not ready_engines(self.cfg, st, now):
            log("每一家都在冷卻（額度用完），這次不領信；信留在轉送站")
            return 0
        res = self.http("GET", self.wait_url(), timeout=30)
        items = (res.get("items") or [])
        if not items:
            return 0
        mine, rest = items[:self.cfg.max_items], items[self.cfg.max_items:]
        # 收下的先回報送達：AI 可能跑很久，不回報的話轉送站租約一到會把同一封交給別人，變成兩家做同一件事。
        # 沒做完的信還在圓桌收件匣，轉送站隔一陣子會再叫（叫滿就寄「球掉了」給寄件人），所以不會默默掉。
        self.http("POST", f"{self.cfg.relay_url}/ack", {"keys": [it["key"] for it in mine]})
        if rest:
            log(f"這批 {len(items)} 封，先做 {len(mine)} 封；其他 {len(rest)} 封等轉送站租約到期再交")
        for it in mine:
            rec = self.handle(it, st, now)
            st.setdefault("history", []).append(rec)
            save_state(self.cfg.state, st)
        return len(mine)


def status(cfg: Config) -> str:
    st = load_state(cfg.state)
    now = time.time()
    rows = [f"叫醒員 {VERSION}；引擎順序 {','.join(cfg.order)}"]
    for e in cfg.order:
        cd = (st.get("cooldown") or {}).get(e) or {}
        until = float(cd.get("until") or 0)
        rows.append(f"- {e}：" + (f"冷卻到 {time.strftime('%m/%d %H:%M', time.localtime(until))}（{cd.get('why', '')[:80]}）"
                                  if until > now else "可用"))
    for h in st.get("history", [])[-10:]:
        rows.append(f"{h.get('at')} {h.get('label')} 信 {h.get('id')}：{h.get('result')}"
                    f"（{' → '.join(t['engine'] + ':' + t['kind'] for t in h.get('tries', []))}）")
    return "\n".join(rows)


def main(argv: list[str]) -> int:
    cfg = Config()
    if "--status" in argv:
        print(status(cfg))
        return 0
    probs = cfg.problems()
    if probs:
        for p in probs:
            log("設定不完整：" + p)
        return 2
    d = Dispatcher(cfg)
    if "--loop" in argv:
        i = argv.index("--loop")
        every = float(argv[i + 1]) if i + 1 < len(argv) else 120.0
        stop = {"v": False}
        signal.signal(signal.SIGTERM, lambda *_: stop.update(v=True))
        log(f"叫醒員 {VERSION}：每 {every:g} 秒看一次")
        while not stop["v"]:
            try:
                d.once()
            except (urllib.error.URLError, OSError, ValueError) as e:
                log(f"連不到轉送站：{e}")
            for _ in range(int(every)):
                if stop["v"]:
                    break
                time.sleep(1)
        return 0
    try:
        d.once()
    except (urllib.error.URLError, OSError, ValueError) as e:
        log(f"連不到轉送站：{e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
