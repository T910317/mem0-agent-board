"""叫醒員：轉送站的「最後一哩」，給「不想開一個串一直等信」的人用。

以前的最後一哩是一個一直開著的 AI 對話串在等信（等的每一分鐘都在燒額度，重開機也不會自己掛回）。
叫醒員反過來：它本身不是 AI，只是一支小程式。便宜的計時器（systemd timer、cron、Windows 工作排程器、
docker 的 restart）每隔幾分鐘叫它一次，它去轉送站看有沒有信：
  - 沒信：什麼都不做就結束（不花任何 AI 額度）。
  - 有信：延長轉送站的租約（做的時候不會交給別人），用官方的無頭模式（`claude -p`、`codex exec`）起一個 AI 處理，
    跑完才回報送達，然後結束，回去睡。
  - 那家 AI 額度用完：記下「這家冷卻到幾點」，同一封信立刻交給清單上的下一家，並附上前一家做到哪（輸出尾巴）。
  - 全部都在冷卻：不去領信（信留在轉送站，額度回來再做；太久沒人領轉送站的看門狗會寄警報）。

只用官方支援的叫醒方式：計時器叫程式、程式叫各家官方 CLI 的無頭模式。不做反向代理、不拿各家的登入憑證去打 API。
引擎用的是那台電腦上已經登入的官方 CLI，叫醒員不碰它們的帳號。

只用標準函式庫。用法：
  python dispatch.py --once        領一批、做完、結束（給計時器用；這是主要用法）
  python dispatch.py --loop 120    每 120 秒做一次 --once（給沒有計時器的常駐機用；最少 10 秒）
  python dispatch.py --status      印出哪家在冷卻、最近幾次做了什麼，不連任何東西

環境變數
  RELAY_URL         轉送站網址，例 http://relay:8891（必填）
  RELAY_TOKEN       跟轉送站同一把（必填；只用來連轉送站，不會交給 AI）
  DISPATCH_ONLY     領哪一類信：claude（路由表上的串，預設）、headless（無頭身分；舊寫法 codex 同義，通常交給金魚審查員）、空字串＝全部
  DISPATCH_LABELS   只領這些收件標籤（逗號分隔），空＝不限
  DISPATCH_ENGINES  依序試哪幾家，預設 claude,codex
  ENGINE_<名字>     那家的指令，預設 ENGINE_CLAUDE="claude -p"、ENGINE_CODEX="codex exec --skip-git-repo-check -"；
                    指令裡有 {prompt} 就把交辦單當參數，沒有就從 stdin 給。要讓 claude -p 能用圓桌，
                    在這裡加 --allowedTools（例：claude -p --allowedTools mcp__圓桌伺服器名）
  DISPATCH_WORKDIR  AI 在哪個資料夾跑，預設 ~/roundtable-dispatch
  COOLDOWN_MINUTES  額度用完的那家冷卻多久，預設 60（Claude Code 有給重置時間就照那個時間）
  RATE_COOLDOWN_MINUTES  暫時限流（rate limit、overloaded）冷卻多久，預設 5
  RETRY_SECONDS     每一家都沒做完：過這麼久再讓轉送站交一次，預設 600
  DISPATCH_ALLOW_BARE_CLAUDE  1 = 允許 claude -p 不給工具權限（預設會擋，因為叫不了圓桌）
  ENGINE_TIMEOUT    一次最多跑幾秒，預設 1800
  QUOTA_PATTERNS、RATE_PATTERNS  結束碼不是 0 時，輸出最後 1500 字看到這些字（正規式、不分大小寫）就算額度用完／暫時限流，有預設
  DISPATCH_MAX_ITEMS  一次最多做幾封，預設 3（其他留給下一次）
  DISPATCH_MAX_TRIES  同一封信每一家都沒做完幾輪後不再起 AI（交給轉送站放棄並通知寄件人），預設 2
  DISPATCH_STATE    狀態檔（冷卻、最近紀錄），預設 ./data/dispatch/state.json
"""
from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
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
# 額度用完（要等幾小時）：冷卻 COOLDOWN_MINUTES，或照 CLI 給的重置時間
DEFAULT_QUOTA = (r"usage limit|hit your (?:usage )?limit|quota exceeded|exceeded your (?:current )?quota"
                 r"|credit balance is too low|out of credits|insufficient credits")
# 暫時限流（幾秒到幾分鐘就好）：只冷卻 RATE_COOLDOWN_MINUTES
DEFAULT_RATE = r"rate[ _-]?limit(?:ed)?|too many requests|overloaded|\b529\b"  # 先比這個：「Rate limit reached」是限流
RESET_EPOCH = re.compile(r"limit reached\|(\d{10})")  # Claude Code：「Claude AI usage limit reached|<重置時間>」
HISTORY_KEEP = 50
OUT_MAX = 64 * 1024  # 一家的輸出最多讀回最後幾位元組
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
        self.pattern_errors = []
        self.cooldown = self._num(env, "COOLDOWN_MINUTES", 60) * 60
        self.rate_cooldown = self._num(env, "RATE_COOLDOWN_MINUTES", 5) * 60
        self.timeout = self._num(env, "ENGINE_TIMEOUT", 1800)
        self.retry = self._num(env, "RETRY_SECONDS", 600)  # 每一家都沒做完：過這麼久再讓轉送站交一次
        self.max_tries = max(1, int(self._num(env, "DISPATCH_MAX_TRIES", 2)))  # 同一封信最多做幾輪，之後交給轉送站放棄
        self.quota = self._re(env, "QUOTA_PATTERNS", DEFAULT_QUOTA)
        self.rate = self._re(env, "RATE_PATTERNS", DEFAULT_RATE)
        self.max_items = max(1, int(self._num(env, "DISPATCH_MAX_ITEMS", 3)))
        self.allow_bare = env.get("DISPATCH_ALLOW_BARE_CLAUDE") == "1"
        self.state = Path(env.get("DISPATCH_STATE") or "./data/dispatch/state.json")
        G.add_secrets(self.relay_token)

    def _num(self, env, key, default: float) -> float:
        try:
            v = float(env.get(key) or default)
            if math.isfinite(v) and v >= 0:
                return v
        except ValueError:
            pass
        self.pattern_errors.append(f"{key} 要是 0 以上的數字，改用預設 {default:g}")
        return float(default)

    def _re(self, env, key, default):
        try:
            return re.compile(env.get(key) or default, re.I)
        except re.error:
            self.pattern_errors.append(f"{key} 不是合法的正規式，改用預設")
            return re.compile(default, re.I)

    def problems(self) -> list[str]:
        out = list(self.pattern_errors)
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
        if self.cooldown < 60 or self.rate_cooldown < 60:
            out.append("COOLDOWN_MINUTES、RATE_COOLDOWN_MINUTES 至少 1 分鐘")
        for e in self.order:
            spec = self.engines.get(e) or ""
            try:
                argv = shlex.split(spec)
            except ValueError:
                out.append(f"ENGINE_{e.upper()} 的引號沒配好")
                continue
            if not argv:
                continue
            if not shutil.which(argv[0]):
                out.append(f"找不到 {argv[0]}（{e}）：計時器的 PATH 通常很短，請把 ENGINE_{e.upper()} 寫成完整路徑，或在設定檔設 PATH")
            allowed = []
            for i, a in enumerate(argv):
                if a in ("--allowedTools", "--allowed-tools"):
                    allowed += argv[i + 1:i + 2]
                elif a.startswith(("--allowedTools=", "--allowed-tools=")):
                    allowed.append(a.split("=", 1)[1])
            if (os.path.basename(argv[0]).lower() in ("claude", "claude.exe", "claude.cmd") and not self.allow_bare
                    and not any("mcp__" in a for a in allowed)):
                out.append("claude -p 沒給工具權限，無頭模式叫不了圓桌（會看起來跑完、其實沒回信）："
                           "ENGINE_CLAUDE 加 --allowedTools mcp__<你的圓桌伺服器名>；確定不用就設 DISPATCH_ALLOW_BARE_CLAUDE=1")
        if self.timeout * max(1, len(self.order)) * self.max_items + 300 > 6 * 3600:
            out.append("DISPATCH_MAX_ITEMS × 引擎數 × ENGINE_TIMEOUT 超過 6 小時（轉送站租約上限），排後面的信做到之前會被別台領走")
        return out


# ---------- 狀態：哪家在冷卻、最近做了什麼 ----------
def load_state(path: Path) -> dict:
    """讀狀態檔；檔案壞了、欄位型別不對就把那一欄重設，不讓叫醒員因為狀態檔停擺。"""
    try:
        st = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    if not isinstance(st, dict):
        st = {}
    cd = st.get("cooldown")
    st["cooldown"] = {k: v for k, v in cd.items() if isinstance(v, dict)} if isinstance(cd, dict) else {}
    st["history"] = [h for h in st.get("history") if isinstance(h, dict)] if isinstance(st.get("history"), list) else []
    tr = st.get("tries") if isinstance(st.get("tries"), dict) else {}
    st["tries"] = {k: v for k, v in tr.items() if isinstance(v, int) and not isinstance(v, bool)}
    dn = st.get("done") if isinstance(st.get("done"), dict) else {}
    st["done"] = {k: v for k, v in dn.items() if isinstance(v, (int, float)) and not isinstance(v, bool) and time.time() - v < 7 * 86400}
    return st


def _until(cd: dict) -> float:
    try:
        return float(cd.get("until") or 0)
    except (TypeError, ValueError):
        return 0.0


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
        if _until((st.get("cooldown") or {}).get(e) or {}) > now:
            continue
        out.append(e)
    return out


# ---------- 交辦單（給 AI 看的，大象金魚：信裡沒寫的它都不知道，要它自己去圓桌讀） ----------
def handoff(it: dict, tried: list[dict], engine: str = "") -> str:
    who_ = it.get("label") or ""  # 路由表上的串＝串名；無頭身分＝身分名（session 欄是對話串編號，不是串名）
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
    mid = str(it.get("id", ""))
    proj = str(it.get("project") or "")
    sess = ', session="%s"' % who_ if who_ and not it.get("is_codex") else ""
    projs = ', projects="%s"' % proj if proj else ""
    lines += [
        "做法：",
        "1. 先看圓桌：inbox(include_read=true%s%s)、%s，了解做到哪；也看這封信是不是已經有人回過（回過就只補充，不要重做、不要重寄）。"
        % (sess, projs, 'project_status("%s")' % proj if proj else "相關專案的進度卡"),
        "2. 做信裡要你做的事；做不了就說明為什麼、卡在誰。",
        ('3. 用 message_send(reply_to="%s"%s) 回覆寄件人，寫清楚做了什麼、證據在哪，本文最後註明「（由叫醒員經 %s 代回）」；'
         '再 message_ack(message_id="%s"%s)。沒回信就算你做完了，轉送站還是會當成沒人接。回信不要設 needs_action，除非真的要對方再動手。'
         % (mid, sess, engine or "AI", mid, sess)) if (it.get("needs_action") or it.get("ask_opinion")) else
        ('3. 這封不用動手也不用回覆（不要回「收到」，兩邊會互相叫醒個沒完）：讀懂、需要的話更新進度卡，然後 message_ack(message_id="%s"%s) 就好。'
         % (mid, sess)),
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
        q = {"max_wait": "0", "limit": str(self.cfg.max_items)}  # 不長輪詢：看一眼就走，有信才花錢；只拿要做的幾封
        if self.cfg.only:
            q["only"] = self.cfg.only
        if self.cfg.labels:
            q["labels"] = ",".join(self.cfg.labels)
        return f"{self.cfg.relay_url}/wait?{urllib.parse.urlencode(q)}"

    # 引擎
    def run_engine(self, engine: str, prompt: str) -> tuple[int, str]:
        spec = self.cfg.engines[engine]
        argv = shlex.split(spec)
        if argv:
            argv[0] = shutil.which(argv[0]) or argv[0]  # Windows 的 npm 裝的是 claude.cmd，直接叫名字起不來
        use_stdin = not any("{prompt}" in a for a in argv)
        argv = [a.replace("{prompt}", prompt) for a in argv]
        self.cfg.workdir.mkdir(parents=True, exist_ok=True)
        # 輸入輸出走暫存檔、只等主程式結束：用管線的話，AI 留在背景的子程式握著輸出不放，
        # 主程式早就做完了也會等到逾時，然後整件重做一次
        with tempfile.TemporaryFile() as fin, tempfile.TemporaryFile() as fout:
            if use_stdin:
                fin.write(prompt.encode("utf-8", errors="replace"))
                fin.seek(0)
            try:
                proc = subprocess.Popen(argv, cwd=str(self.cfg.workdir), env=child_env(),
                                        stdin=fin if use_stdin else subprocess.DEVNULL,
                                        stdout=fout, stderr=subprocess.STDOUT, start_new_session=True)
            except OSError as e:
                return 127, f"（{engine} 起不來：{e}）"
            code = None
            try:
                code = proc.wait(timeout=self.cfg.timeout)
            except subprocess.TimeoutExpired:
                try:  # 整個程序群組一起殺（Windows 沒有 killpg，只能殺外層）
                    os.killpg(proc.pid, signal.SIGKILL)
                except (OSError, AttributeError):
                    proc.kill()
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    pass
            # 只讀最後一段：判斷與交接都只看尾巴
            fout.seek(max(0, os.fstat(fout.fileno()).st_size - OUT_MAX))
            out = fout.read(OUT_MAX).decode("utf-8", errors="replace")
        if code is None:
            return 124, out + f"\n（超過 {self.cfg.timeout:g} 秒，已停掉）"
        return code, out

    def classify(self, code: int, out: str) -> str:
        """ok／quota（額度用完，冷卻久）／rate（暫時限流，冷卻幾分鐘）／fail（其他失敗，不冷卻）；都會換下一家。
        結束碼是 0 就算跑完，不看內容（AI 做的事可能正好跟額度有關，不能拿字眼誤判）；逾時（124、127 起不來）不看字眼。
        只看輸出最後 1500 字：CLI 的錯誤訊息在最後，前面是 AI 自己的工作內容。"""
        tail = out[-1500:]
        if code == 0:
            # 有些 CLI 額度用完也回 0：只認 CLI 固定格式的額度訊息（Claude Code 的「…limit reached|<重置時間>」），
            # 不做模糊比對：AI 正常做完、回覆裡剛好談到 usage limit 的不能被當成額度用完
            if RESET_EPOCH.search(tail) and len(out.strip()) < 200:
                return "quota"
            return "ok"
        if code in (124, 127):
            return "fail"
        if self.cfg.rate.search(tail):
            return "rate"
        if self.cfg.quota.search(tail):
            return "quota"
        return "fail"

    def cool_until(self, kind: str, out: str, now: float) -> float:
        if kind == "rate":
            return now + self.cfg.rate_cooldown
        m = RESET_EPOCH.search(out[-1500:])
        if m:
            t = float(m.group(1))
            if now + 60 <= t <= now + 7 * 86400:  # CLI 給的重置時間合理才用
                return t
        return now + self.cfg.cooldown

    def handle(self, it: dict, st: dict, now: float) -> dict:
        """一封信照順序試各家；回這封的紀錄。"""
        tried: list[dict] = []
        rec = {"at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), "id": str(it.get("id", ""))[:8],
               "label": it.get("label", ""), "subject": str(it.get("subject", ""))[:60], "tries": [], "result": "沒人接"}
        tries = st.setdefault("tries", {})
        mid = f'{it.get("label", "")}:{it.get("id", "")}'  # 同一封信可能寄給好幾串，各算各的
        if it.get("key") and it["key"] in st.setdefault("done", {}):  # 用 key 認：之後被撤回、或重新叫的，key 不同，要照做
            rec["result"] = "上次已經做完、只是沒回報成功，這次只補回報，不再起 AI"
            rec["ok"] = True
            log(f"{it.get('label')}：信 {rec['id']} {rec['result']}")
            return rec
        # 指定給某一條線的信，另起一個 AI 去做就是做錯人。不做、回報送達：信還在收件匣，轉送站叫滿後會通知寄件人「球掉了」
        refuse = str(it.get("bounce") or "") or (
            f"指定給 {it['session']} 那條線，叫醒員只會起新的" if it.get("is_codex") and it.get("session") else "")
        if refuse:
            rec["result"] = f"不起 AI：{refuse[:120]}"
            rec["ok"] = True
            log(f"{it.get('label')}：信 {rec['id']} {rec['result']}")
            return rec
        if tries.get(mid, 0) >= self.cfg.max_tries:
            rec["result"] = f"做了 {self.cfg.max_tries} 輪都沒做完，不再起 AI，交給轉送站放棄並通知寄件人"
            rec["ok"] = True  # 回報送達：信還在收件匣，轉送站之後會歸到「暫時還沒解決」並寄「球掉了」
            log(f"{it.get('label')}：信 {rec['id']} {rec['result']}")
            return rec
        for engine in ready_engines(self.cfg, st, time.time()):
            if not self.extend([it["key"]], self.cfg.timeout + 300):
                rec["result"] = "延長租約失敗，這次不做（避免兩台做同一封）"
                return rec
            code, out = self.run_engine(engine, handoff(it, tried, engine))
            kind = self.classify(code, out)
            rec["tries"].append({"engine": engine, "code": code, "kind": kind})
            if kind == "ok":
                tries.pop(mid, None)
                rec["result"] = f"{engine} 跑完"
                rec["ok"] = True
                log(f"{it.get('label')}：信 {rec['id']} 由 {engine} 跑完（有沒有真的回信，轉送站之後會再看）")
                return rec
            why = {"quota": "額度用完", "rate": "暫時限流"}.get(kind, f"失敗（結束碼 {code}）")
            if kind in ("quota", "rate"):
                st.setdefault("cooldown", {})[engine] = {
                    "until": self.cool_until(kind, out, time.time()), "why": G.redact(out[-200:].strip()),
                    "since": time.strftime("%Y-%m-%d %H:%M:%S")}
            log(f"{it.get('label')}：信 {rec['id']} {engine} {why}，換下一家")
            tried.append({"engine": engine, "why": why, "tail": out[-TAIL:].strip()})
        if rec["tries"]:
            tries[mid] = tries.get(mid, 0) + 1
            if len(tries) > 200:
                for k in list(tries)[:-200]:
                    del tries[k]
        log(f"{it.get('label')}：信 {rec['id']} 每一家都沒做完；{self.cfg.retry:g} 秒後轉送站再交，交滿會寄「球掉了」給寄件人")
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
        try:  # 先試寫：狀態存不住就記不得做過幾輪，會一直重做、一直花錢
            save_state(self.cfg.state, st)
        except OSError as e:
            log(f"狀態檔寫不進去（{self.cfg.state}：{e}），這次不領信")
            return 0
        res = self.http("GET", self.wait_url(), timeout=30)
        mine = (res.get("items") or [])[:self.cfg.max_items]
        if not mine:
            return 0
        # 拿著慢慢做、做完才 ack：先把整批的租約延長到做得完（每封每家最多 ENGINE_TIMEOUT），租約內轉送站不會交給別人、也不會再叫，
        # 兩台叫醒員不會做到同一封。做完的 ack；每一家都沒做完的把租約改短（RETRY_SECONDS），讓轉送站晚點再交，
        # 交滿 MAX_ATTEMPTS 次就歸到「暫時還沒解決」並寄「球掉了」，不會默默掉（無頭身分也一樣）。
        keys = [it["key"] for it in mine]
        if not self.extend(keys, min(6 * 3600, self.cfg.timeout * len(self.cfg.order) * len(mine) + 300)):
            log("延長租約失敗（轉送站要 1.3.0 以上，或有信剛被拿掉），這批不做；租約改短讓轉送站晚點再交")
            self.extend(keys, 60)  # 延到一部分的別卡在長租約裡
            return 0
        for it in mine:
            try:
                rec = self.handle(it, st, now)
            except Exception as e:  # noqa: BLE001  一封怪信不能把整批鎖在長租約裡
                log(f"{it.get('label')}：信 {str(it.get('id'))[:8]} 處理出錯：{type(e).__name__}: {str(e)[:200]}")
                rec = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "id": str(it.get("id", ""))[:8], "label": it.get("label", ""),
                       "subject": str(it.get("subject", ""))[:60], "tries": [], "result": f"出錯：{type(e).__name__}"}
            st.setdefault("history", []).append(rec)
            try:  # 先回報再存檔：存檔失敗也不能讓做完的信再做一次
                if rec.get("ok"):
                    st.setdefault("done", {})[it["key"]] = time.time()  # 回報失敗時留著，轉送站再交來就只補回報
                    self.http("POST", f"{self.cfg.relay_url}/ack", {"keys": [it["key"]]})
                    st["done"].pop(it["key"], None)
                else:
                    self.extend([it["key"]], self.cfg.retry)
            except (urllib.error.URLError, OSError, ValueError) as e:  # 回報不了：租約到期轉送站自己會再交
                log(f"回報轉送站失敗：{e}")
            try:
                save_state(self.cfg.state, st)
            except OSError as e:
                log(f"狀態檔寫不進去：{e}")
        return len(mine)

    def extend(self, keys: list, seconds: float) -> bool:
        """延長（或縮短）租約；轉送站延到全部才回 True。"""
        try:
            res = self.http("POST", f"{self.cfg.relay_url}/extend", {"keys": keys, "seconds": min(seconds, 6 * 3600)})
        except (urllib.error.URLError, OSError, ValueError) as e:
            log(f"延長租約失敗（轉送站太舊？要 1.3.0 以上）：{e}")
            return False
        return int(res.get("extended") or 0) >= len(keys)


def status(cfg: Config) -> str:
    st = load_state(cfg.state)
    now = time.time()
    rows = [f"叫醒員 {VERSION}；引擎順序 {','.join(cfg.order)}"]
    for e in cfg.order:
        cd = (st.get("cooldown") or {}).get(e) or {}
        until = _until(cd)
        rows.append(f"- {e}：" + (f"冷卻到 {time.strftime('%m/%d %H:%M', time.localtime(until))}（{str(cd.get('why', ''))[:80]}）"
                                  if until > now else "可用"))
    for h in st.get("history", [])[-10:]:
        tr = h.get("tries") if isinstance(h.get("tries"), list) else []
        rows.append(f"{h.get('at')} {h.get('label')} 信 {h.get('id')}：{h.get('result')}"
                    f"（{' → '.join(str(t.get('engine')) + ':' + str(t.get('kind')) for t in tr if isinstance(t, dict))}）")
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
    G.protect_process()  # 起的 AI 跟叫醒員同一個帳號，別讓它從 /proc 讀到轉送站權杖
    d = Dispatcher(cfg)
    if "--loop" in argv:
        i = argv.index("--loop")
        try:
            every = max(10.0, float(argv[i + 1])) if i + 1 < len(argv) else 120.0
        except ValueError:
            log("--loop 後面要接秒數，例：--loop 120")
            return 2
        stop = {"v": False}
        signal.signal(signal.SIGTERM, lambda *_: stop.update(v=True))
        log(f"叫醒員 {VERSION}：每 {every:g} 秒看一次")
        while not stop["v"]:
            try:
                d.once()
            except (urllib.error.URLError, OSError, ValueError) as e:
                log(f"連不到轉送站：{e}")
            except Exception as e:  # noqa: BLE001  常駐迴圈不能因為一封怪信就停
                log(f"這次出錯：{type(e).__name__}: {str(e)[:200]}")
            for _ in range(int(every)):
                if stop["v"]:
                    break
                time.sleep(1)  # every 至少 10 秒，不會變成忙迴圈
        return 0
    try:
        d.once()
    except (urllib.error.URLError, OSError, ValueError) as e:
        log(f"連不到轉送站：{e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
