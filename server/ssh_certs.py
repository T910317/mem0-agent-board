"""一次性 SSH 鑰匙（2026-12-17）：圓桌查權限表，簽一張「只開一台、幾分鐘就過期」的 SSH 憑證。

流程（比喻：圓桌是櫃台，憑證是蓋了章的臨時通行證）：
1. AI 在自己那台臨時產生一把鑰匙（私鑰留在自己身上，從不交給圓桌）。
2. 把公鑰那一行交給 ssh_cert_request，說要去哪台、要唯讀（ro）還是可寫（rw）。
3. 圓桌查權限表（RT_SSH_ACL，只有使用者能改的檔案；AI 沒有任何工具能改它），
   有授權才用 CA 私鑰（RT_SSH_CA_KEY，只放在圓桌主機）簽一張憑證：
   - 只寫一個「主體」<主機>-<ro|rw>，那台機器的 sshd 只認這個主體 → 拿去別台沒用
   - 有效時間預設 10 分鐘、上限看權限表（最多 60）
   - 拿掉轉送埠、轉送代理、X11 等額外能力，只留終端機
4. AI 拿私鑰＋憑證直接 ssh 過去。每次簽發都在圓桌留一筆紀錄（誰、哪台、ro/rw、幾點到期、為什麼）。

這裡是純函式＋一次 ssh-keygen 子程序，不碰儲存層；兩個檔案任一個不存在＝功能關著。
"""
import json
import os
import re
import secrets
import subprocess
import tempfile
import time

import ssh_keys as _sshk

MODES = ("ro", "rw")
DEFAULT_MINUTES = 10
HARD_MAX_MINUTES = 60
REASON_MAX = 120
RATE_PER_HOUR = 30
_AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

_recent: dict = {}  # 身分 → 最近一小時的簽發時間（記憶體裡，重開就清；只是防失控迴圈，不是安全邊界）


class CertError(ValueError):
    pass


def paths() -> tuple:
    return (os.environ.get("RT_SSH_CA_KEY", "/ssh-ca/ca_key"), os.environ.get("RT_SSH_ACL", "/ssh-ca/acl.json"))


def enabled() -> bool:
    ca, acl = paths()
    return os.path.isfile(ca) and os.path.isfile(acl)


def load_acl(path: str) -> dict:
    """權限表（JSON）。每次簽發都重讀，使用者改完不用重開。格式：
    {"max_minutes": 15,
     "hosts": {"w680": {"from": "192.168.100.99/32"}},          # 選填：這台的憑證只准從哪些位址用
     "grants": {"claude-chat": {"w680": ["ro"]}, "codex-vm228": {"w680": ["ro", "rw"]}}}
    """
    try:
        with open(path, encoding="utf-8-sig") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        raise CertError("權限表讀不到或不是合法的 JSON；請使用者檢查 RT_SSH_ACL")
    if not isinstance(raw, dict):
        raise CertError("權限表最外層要是 JSON 物件")
    grants = {}
    for agent, hosts in (raw.get("grants") or {}).items():
        if not isinstance(hosts, dict):
            continue
        a = str(agent).strip().lower()
        if not _AGENT_RE.match(a):
            continue
        g = {}
        for h, modes in hosts.items():
            try:
                hn = _sshk.norm_host(str(h))
            except ValueError:
                continue
            ms = [m for m in (modes if isinstance(modes, list) else [modes]) if m in MODES]
            if ms:
                g[hn] = sorted(set(ms))
        grants[a] = g
    hosts_cfg = {}
    for h, cfg in (raw.get("hosts") or {}).items():
        try:
            hn = _sshk.norm_host(str(h))
        except ValueError:
            continue
        frm = str((cfg or {}).get("from") or "").strip() if isinstance(cfg, dict) else ""
        if frm and not re.fullmatch(r"[0-9a-fA-F:.,/]{3,200}", frm):
            frm = ""  # 寫壞了就當沒限制來源，但主體與時效照樣限制
        hosts_cfg[hn] = {"from": frm}
    try:
        mx = int(raw.get("max_minutes") or DEFAULT_MINUTES)
    except (TypeError, ValueError):
        mx = DEFAULT_MINUTES
    return {"grants": grants, "hosts": hosts_cfg, "max_minutes": max(1, min(mx, HARD_MAX_MINUTES))}


def check(acl: dict, agent: str, host: str, mode: str) -> None:
    if mode not in MODES:
        raise CertError("mode 只能是 ro（唯讀）或 rw（可寫）")
    allowed = acl["grants"].get(agent, {}).get(host, [])
    if mode not in allowed:
        have = acl["grants"].get(agent, {})
        mine = "、".join(f"{h}({'/'.join(m)})" for h, m in sorted(have.items())) or "沒有任何一台"
        raise CertError(f"權限表沒有授權 {agent} 用 {mode} 進 {host}（你目前能領：{mine}）。"
                        "要開權限請在專案聊天問使用者，AI 不能自己改權限表。")


def rate_ok(agent: str, now: float = None) -> bool:
    now = now or time.time()
    q = [t for t in _recent.get(agent, []) if now - t < 3600]
    if len(q) >= RATE_PER_HOUR:
        _recent[agent] = q
        return False
    q.append(now)
    _recent[agent] = q
    return True


def clean_reason(s: str) -> str:
    s = " ".join((s or "").split())
    if len(s) > REASON_MAX:
        raise CertError(f"reason 最多 {REASON_MAX} 字")
    if _sshk.looks_private(s) or _sshk.secretish(s):
        raise CertError("reason 看起來像鑰匙內容，已拒絕（沒有回顯）")
    return s


def sign(ca_key: str, public_key: str, agent: str, host: str, mode: str, minutes: int, src: str = "",
         ssh_keygen: str = "ssh-keygen") -> dict:
    """用 CA 簽公鑰。回傳 {cert, principal, serial, key_id, fingerprint, valid_minutes}。"""
    line = (public_key or "").strip()
    if _sshk.looks_private(line):
        raise CertError("這看起來是私鑰！私鑰永遠不要交出去，只給 .pub 檔那一行（已拒絕，沒有存也沒有回顯）")
    fp, _algo = _sshk.fp_from_public_key(line)
    parts = line.split()
    clean = f"{parts[0]} {parts[1]}\n"  # 註解丟掉
    principal = f"{host}-{mode}"
    serial = secrets.randbits(62)
    key_id = f"roundtable:{agent}:{principal}:{serial}"
    args = [ssh_keygen, "-q", "-s", ca_key, "-I", key_id, "-n", principal, "-V", f"-1m:+{minutes}m",
            "-z", str(serial), "-O", "clear", "-O", "permit-pty"]
    if src:
        args += ["-O", f"source-address={src}"]
    with tempfile.TemporaryDirectory(prefix="rt-cert-") as d:
        pub = os.path.join(d, "k.pub")
        with open(pub, "w", encoding="ascii") as f:
            f.write(clean)
        try:
            r = subprocess.run(args + [pub], capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            raise CertError("簽發失敗：圓桌主機叫不動 ssh-keygen（請使用者檢查映像有沒有裝 openssh-client）")
        cert_path = os.path.join(d, "k-cert.pub")
        if r.returncode != 0 or not os.path.isfile(cert_path):
            raise CertError("簽發失敗：CA 鑰匙讀不到或格式不對（請使用者檢查 RT_SSH_CA_KEY；細節不回顯）")
        with open(cert_path, encoding="ascii") as f:
            cert = f.read().strip()
    return {"cert": cert, "principal": principal, "serial": serial, "key_id": key_id, "fingerprint": fp,
            "valid_minutes": minutes}


def issue(agent: str, host: str, public_key: str, mode: str = "ro", minutes: int = 0, reason: str = "") -> dict:
    """工具的主體：檢查 → 查表 → 簽。呼叫端負責記稽核紀錄。"""
    for name, v, mx in (("host", host, 260), ("public_key", public_key, 16384), ("reason", reason, 4 * REASON_MAX)):
        if len(v or "") > mx:
            raise CertError(f"{name} 太長")
    if not enabled():
        raise CertError("一次性鑰匙還沒啟用：圓桌主機上沒有 CA 鑰匙或權限表（見 docs/ssh-certs.md）")
    ca, acl_path = paths()
    agent = (agent or "").strip().lower()
    if not _AGENT_RE.match(agent):
        raise CertError("身分名稱不對，無法查權限表")
    try:
        h = _sshk.norm_host(host)
    except ValueError:
        raise CertError("host 要寫權限表上的主機名或 IP（不要帶帳號@或:埠號）")
    mode = (mode or "ro").strip().lower()
    why = clean_reason(reason)
    acl = load_acl(acl_path)
    check(acl, agent, h, mode)
    want = int(minutes or DEFAULT_MINUTES)
    if want < 1:
        raise CertError("minutes 至少 1")
    mins = min(want, acl["max_minutes"])
    if not rate_ok(agent):
        raise CertError(f"一小時內最多領 {RATE_PER_HOUR} 張，請稍後再試（或檢查是不是迴圈在一直領）")
    out = sign(ca, public_key, agent, h, mode, mins, acl["hosts"].get(h, {}).get("from", ""))
    out.update({"host": h, "mode": mode, "reason": why, "expires_at": int(time.time()) + mins * 60})
    return out
