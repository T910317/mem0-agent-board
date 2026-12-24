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
import hashlib
import ipaddress
import json
import os
import re
import secrets
import unicodedata
import subprocess
import tempfile
import threading
import time

import pve_snap as _snap
import secret_rules
import ssh_keys as _sshk

MODES = ("ro", "rw")
# 第三種：as-<帳號>＝用那台機器上「既有的某個帳號」登入（例如 as-hermes）。給人或要用服務帳號身分做事的場合。
# root 不給（管理員等級另案）；兩個訪客帳號走 ro／rw，不走這條。
_AS_RE = re.compile(r"^as-([a-z_][a-z0-9_-]{0,31})$")
_AS_DENY = frozenset({"root", "toor", "admin", "claude-ro", "claude-rw"})


# 第四種：admin＝管理員等級，用那台的 root 登入。三道額外的鎖：那台要在 hosts 裡明寫 "admin": true、
# 一張最多 ADMIN_MAX_MINUTES 分鐘、一定要寫原因。主體是 root@主機。
ADMIN = "admin"
ADMIN_MAX_MINUTES = 5
ADMIN_REASON_MIN = 3
# 「先審再發」還沒開放：審查者的「通過」目前只認圓桌權杖、沒要求簽名。鎖住時，review 名單上的身分一律不發證（是擋下，不是放行）。
# 只能改程式打開，權限表和環境變數都開不了；等審查者也要簽名之後再改成 True。
REVIEW_READY = False


def mode_ok(mode: str) -> bool:
    if mode in MODES or mode == ADMIN:
        return True
    m = _AS_RE.fullmatch(mode or "")   # fullmatch：結尾夾換行也不算
    return bool(m) and m.group(1) not in _AS_DENY

DEFAULT_MINUTES = 10
HARD_MAX_MINUTES = 60
REASON_MAX = 120
RATE_PER_HOUR = 30
_AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_GROUP_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
GROUP_MARK = "@"  # 權限表裡 "@名字" 代表一組；身分名和主機名本來就不能有 @，不會撞名

_recent: dict = {}
_rate_lock = threading.Lock()  # 身分 → 最近一小時的簽發時間（記憶體裡，重開就清；只是防失控迴圈，不是安全邊界）


class CertError(ValueError):
    """logged：寫進紀錄的說法。沒給就跟回給申請人的一樣；給申請人的話裡有「你能領哪些機器」時要另外給。"""
    def __init__(self, msg: str, logged: str = ""):
        super().__init__(msg)
        self.logged = logged or msg


def paths() -> tuple:
    return (os.environ.get("RT_SSH_CA_KEY", "/ssh-ca/ca_key"), os.environ.get("RT_SSH_ACL", "/ssh-ca/acl.json"))


def enabled() -> bool:
    ca, acl = paths()
    return os.path.isfile(ca) and os.path.isfile(acl)


def _no_dup(pairs):
    d = {}
    for k, v in pairs:
        if k in d:
            raise CertError("權限表裡同一層有重複的欄位名（JSON 只會留最後一個），整份權限表先停用")
        d[k] = v
    return d


def _no_const(_c):
    raise CertError("權限表不能有 Infinity／NaN")


MIN_PREFIX = {4: 16, 6: 48}  # from 最寬只到 /16（IPv4）、/48（IPv6）：打錯成 /2、0.0.0.0/0 這種等於不限來源，拒收


def _cidrs(v) -> str:
    """from 欄：逗號隔開的 IP 或 CIDR。任何一段不合法就整份權限表報錯（寧可拒簽，也不要悄悄變成不限來源）。"""
    if not isinstance(v, str):
        raise CertError("權限表 hosts.<主機>.from 要是一段文字（例如 192.0.2.99/32）")
    out = []
    for part in v.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            net = ipaddress.ip_network(part, strict=True)  # 192.0.2.99/2 這種主機位元不為零的打錯寫法直接拒
        except ValueError:
            raise CertError("權限表 hosts.<主機>.from 有一段不是合法的 IP／CIDR（例如 192.0.2.99/32），整份權限表先停用")
        if net.prefixlen < MIN_PREFIX[net.version]:
            raise CertError("權限表 hosts.<主機>.from 的網段太寬（IPv4 最寬 /16、IPv6 最寬 /48），整份權限表先停用")
        out.append(str(net))
    if not out:
        raise CertError("權限表 hosts.<主機>.from 是空的；不限制來源就整個拿掉")
    return ",".join(out)


def _host_key(h) -> str:
    try:
        return _sshk.norm_host(str(h))
    except ValueError:
        raise CertError("權限表裡有不合法的主機名，整份權限表先停用")


def _agent_key(a) -> str:
    a = str(a).strip()
    if not a.isascii() or not _AGENT_RE.match(a.lower()):  # 先擋非 ASCII：有些怪字轉小寫後會變成普通英文字母，跟別人撞名
        raise CertError("權限表裡有不合法的身分名，整份權限表先停用")
    return a.lower()


def _groups(raw, field: str, norm) -> dict:
    """groups（身分組）或 host_groups（主機組）：{"組名": ["成員", …]}。組裡不能再放組、不能是空的、組名不能重複。"""
    if not isinstance(raw, dict):
        raise CertError(f"權限表的 {field} 要是 JSON 物件，例如 {{\"ops\": [\"codex-mini\"]}}")
    out = {}
    for name, members in raw.items():
        n = str(name).strip().lower()
        if not _GROUP_RE.match(n):
            raise CertError(f"權限表 {field} 的組名只能用小寫英數、- 和 _（定義時不寫 @，引用時才寫 @組名），整份權限表先停用")
        if n in out:
            raise CertError(f"權限表 {field} 裡同一個組名出現兩次（大小寫不同也算），整份權限表先停用")
        if not isinstance(members, list) or not members or not all(isinstance(m, str) for m in members):
            raise CertError(f"權限表 {field}.<組名> 要是一串名字，而且不能是空的，整份權限表先停用")
        ms = [norm(m) for m in members]  # 成員寫 @別組 會在這裡因為名字不合法被擋：組裡不能再放組
        if len(set(ms)) != len(ms):
            raise CertError(f"權限表 {field} 裡有一組把同一個成員寫了兩次，整份權限表先停用")
        out[n] = ms
    return out


CLOUD = ("claude", "codex", "gemini", "agy")  # 審查者只能是這幾家雲端模型的身分；本地模型不能審
COMMAND_MAX = 500


def _review(raw, agent_groups: dict, grants: dict) -> dict:
    """review 欄（選填）：哪些身分每次領證都要先由雲端模型審過。{"agents": ["@local", "名字"], "by": "gemini"}"""
    if not isinstance(raw, dict) or set(raw) != {"agents", "by"} or not isinstance(raw["by"], str):
        raise CertError("權限表的 review 要剛好有 agents（名單）和 by（一位審查者），整份權限表先停用")
    if not isinstance(raw["agents"], list) or not raw["agents"] or not all(isinstance(a, str) for a in raw["agents"]):
        raise CertError("權限表 review.agents 要是一串身分名或 @組名，而且不能是空的，整份權限表先停用")
    who = set()
    for a in raw["agents"]:
        a = a.strip().lower()
        if a in agent_groups:
            raise CertError("權限表 review.agents 裡有一個身分名跟 groups 的組名一樣（要引用那一組請寫 @組名），整份權限表先停用")
        who.update(_members(a, agent_groups, "groups") if a.startswith(GROUP_MARK) else [_agent_key(a)])
    by = _agent_key(raw["by"])
    if by.split("-", 1)[0] not in CLOUD:
        raise CertError(f"權限表 review.by 只能是雲端模型的身分（{'、'.join(CLOUD)} 開頭），整份權限表先停用")
    if any(a.split("-", 1)[0] == by.split("-", 1)[0] for a in who):
        raise CertError("權限表 review.by 不能跟被審的身分同一家，整份權限表先停用")
    for a in who:  # 這兩種登入後能替自己留長期鑰匙，審一次等於永久放行
        if any(m not in MODES for ms in grants.get(a, {}).values() for m in ms):
            raise CertError("權限表 review.agents 裡的身分只能給 ro、rw，不能給 admin 或 as-帳號，整份權限表先停用")
    return {"agents": who, "by": by}


def clean_command(s: str) -> str:
    """要審的命令：審查者看到什麼，機器就跑什麼，所以看不見的字一律不收（換行可以）。"""
    s = (s or "").replace("\r\n", "\n").strip()
    if not s:
        raise CertError("你這個身分領證要先經過雲端審查：請把要在那台執行的命令完整寫在 command（審過之後只能跑這一段）")
    if len(s) > COMMAND_MAX:
        raise CertError(f"command 最多 {COMMAND_MAX} 字；太長就拆成幾次，一次審一段")
    if any((unicodedata.category(c)[0] in "CZ" and c not in " \n") or c in _FILLERS for c in s):
        raise CertError("command 裡有看不見或特殊空白的字元，請拿掉（只收一般空格和換行）")
    if _sshk.looks_private(s) or secret_rules.find(s):
        raise CertError("command 看起來帶著密碼或鑰匙，已拒絕（沒有回顯）")
    return s


def bound_command(command: str) -> str:
    """寫死在憑證裡的內容。先關掉兩個「審查者沒看到、連線時才塞進來」的入口：標準輸入、用戶端另外帶的命令。"""
    return "unset SSH_ORIGINAL_COMMAND; exec </dev/null\n" + command


# ── 簽名領證（選填）── 權限表 keys 登記了公鑰的身分，每次領證都要用自己的私鑰簽整份申請。圓桌權杖被別人抄走，沒有私鑰還是領不到證。
# 用 OpenSSH 現成的 SSHSIG（ssh-keygen -Y sign／verify）。不另外出題：簽名裡綁了這次的臨時公鑰，別人把整份抄去重送，
# 拿到的憑證也要搭配原主手上的臨時私鑰才能用。
SIG_NAMESPACE = "roundtable-ssh-cert"
SIG_SKEW_S = 300              # 簽了超過這麼久不收；同一份申請在這段時間內也只收一次
SIG_AHEAD_S = 60              # 簽名時間比圓桌快超過這麼久也不收：不能先簽好一疊留著以後用
SIG_MAX = 2000
CASE_MAX_S = 60 * 60          # 一個案子（第一張＋之後的延長）從第一張算起最多這麼久
_ID_KEY_RE = re.compile(r"^ssh-ed25519 [A-Za-z0-9+/]{68}$")
_SIG_RE = re.compile(r"-----BEGIN SSH SIGNATURE-----\n[A-Za-z0-9+/=\n]+\n-----END SSH SIGNATURE-----\n?")
_CASE_RE = re.compile(r"^[0-9a-f]{16}$")
_seen_sigs: dict = {}         # 申請內容的雜湊 → 收到的時間（只在記憶體；比這次開機更早簽的一律不收，重開後也不能重送）
_UP_SINCE = time.monotonic()  # 用「開了多久」比，不受校時影響
_cases: dict = {}             # 案號 → {agent, host, mode, start, expires, renewals, reason}；只在記憶體，重開就要重新申請
_sig_lock = threading.Lock()


def _keys(raw, grants: dict) -> dict:
    """keys 欄（選填）：{"codex-mini": "ssh-ed25519 AAAA…"}；換鑰匙期間可以寫一串，最多兩把。同一把不能登記給兩個身分。"""
    if not isinstance(raw, dict):
        raise CertError("權限表的 keys 要是 JSON 物件，例如 {\"codex-mini\": \"ssh-ed25519 AAAA…\"}")
    out, seen = {}, set()
    for name, v in raw.items():
        a = _agent_key(name)
        if a not in grants:  # 名字打錯或寫成組名的話，真正那位會變成不用簽名
            raise CertError("權限表 keys 裡有一個身分在 grants 裡找不到（名字要一模一樣，不能寫組名），整份權限表先停用")
        vs = v if isinstance(v, list) else [v]
        if a in out or not 1 <= len(vs) <= 2 or not all(isinstance(x, str) for x in vs):
            raise CertError("權限表 keys 裡一個身分只能寫一次，公鑰一到兩把，整份權限表先停用")
        ks = []
        for x in vs:
            k = " ".join(x.split()[:2])
            if _sshk.looks_private(x) or not _ID_KEY_RE.fullmatch(k):
                raise CertError("權限表 keys 只收 ssh-ed25519 公鑰（.pub 檔那一行），整份權限表先停用")
            try:
                _sshk.fp_from_public_key(k)
            except ValueError:
                raise CertError("權限表 keys 有一把公鑰不完整，整份權限表先停用") from None
            if k in seen:
                raise CertError("權限表 keys 裡同一把公鑰登記了兩次，這樣分不出是誰，整份權限表先停用")
            seen.add(k)
            ks.append(k)
        out[a] = ks
    return out


def signed_text(host: str, public_key: str, mode: str, minutes: int, reason: str, command: str, case: str, signed_at: int) -> bytes:
    """要簽的內容：申請的每一欄，照送出去的原樣。client/rt_client.py 有同一份寫法，要改一起改。"""
    return json.dumps({"v": 1, "host": host, "public_key": public_key, "mode": mode, "minutes": minutes, "reason": reason,
                       "command": command, "case": case, "signed_at": signed_at},
                      sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def _verify(keys: list, signature: str, data: bytes, signed_at: int) -> str:
    """簽名對得上就回那把鑰匙的指紋；過期、重送、對不上都丟 CertError。"""
    sig = (signature or "").replace("\r\n", "\n").strip() + "\n"
    if len(sig) > SIG_MAX or not _SIG_RE.fullmatch(sig):
        raise CertError("簽名的格式不對（要 ssh-keygen -Y sign 產生的那一段）")
    if isinstance(signed_at, bool) or not isinstance(signed_at, int) or not -SIG_AHEAD_S <= time.time() - signed_at <= SIG_SKEW_S:
        raise CertError("簽名過期了，或這台的時間不準；請校時後重新簽一次")
    if time.time() - signed_at > time.monotonic() - _UP_SINCE + 5:
        raise CertError("圓桌剛重開，重開前簽的不收；請重新簽一次再領")
    with tempfile.TemporaryDirectory(prefix="rt-sig-") as d:
        allowed, sigf = os.path.join(d, "allowed"), os.path.join(d, "sig")
        with open(allowed, "w", encoding="ascii") as f:
            f.writelines(f'agent{i} namespaces="{SIG_NAMESPACE}" {k}\n' for i, k in enumerate(keys))
        with open(sigf, "w", encoding="ascii") as f:
            f.write(sig)
        for i, k in enumerate(keys):
            try:
                r = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", allowed, "-I", f"agent{i}", "-n", SIG_NAMESPACE, "-s", sigf],
                                   input=data, capture_output=True, timeout=15)
            except (OSError, subprocess.TimeoutExpired):
                raise CertError("驗不了簽名：圓桌主機叫不動 ssh-keygen，這次不發") from None
            if r.returncode == 0:
                break
        else:
            raise CertError("簽名對不上你這個身分登記的公鑰，不發證（申請內容被改過，或用錯私鑰）")
    h = hashlib.sha256(data).hexdigest()
    with _sig_lock:
        now = time.time()
        for x in [x for x, at in _seen_sigs.items() if now - at > 2 * SIG_SKEW_S]:
            del _seen_sigs[x]
        if h in _seen_sigs:
            raise CertError("這份簽名用過了；請重新簽一次再領")
        _seen_sigs[h] = now
    return _sshk.fp_from_public_key(k)[0]


def _case_open(case: str, agent: str, host: str, mode: str, why: str) -> dict:
    """延長：案號要是自己的、同一台、同一等級、還沒過期、總長沒超過上限。"""
    with _sig_lock:
        now = time.time()
        c = _cases.get(case) if _CASE_RE.fullmatch(case) else None
        if c is None or (c["agent"], c["host"], c["mode"]) != (agent, host, mode):
            raise CertError("找不到這個案號，或跟原來的身分、機器、等級不一樣；請不帶 case 重新申請")
        if now >= c["expires"]:
            raise CertError("上一張已經過期，不能延長；請不帶 case 重新申請，寫明還要做什麼")
        left = int((c["start"] + CASE_MAX_S - now) // 60)
        if left < 1:
            raise CertError(f"這個案子已經滿 {CASE_MAX_S // 60} 分鐘，不能再延長；請不帶 case 重新申請，寫明還要做什麼")
        return {**c, "left": left, "reason": why or c["reason"]}


def _members(ref: str, groups: dict, field: str) -> list:
    name = ref[len(GROUP_MARK):]
    if name not in groups:
        raise CertError(f"權限表用了 {field} 裡沒有定義的組（@ 後面的名字要跟定義的一模一樣），整份權限表先停用")
    return groups[name]


def load_acl(path: str) -> dict:
    """權限表（JSON）。每次簽發都重讀，使用者改完不用重開。格式：
    {"max_minutes": 15,
     "hosts": {"w680": {"from": "192.0.2.99/32"}},          # 選填：這台的憑證只准從哪些位址用
     "grants": {"claude-chat": {"w680": ["ro"]}, "codex-ops": {"w680": ["ro", "rw"]}}}
    分組（選填）：groups＝身分組、host_groups＝主機組，在 grants 和 hosts 裡用 "@組名" 引用，讀進來時就地展開成
    「身分 → 主機 → 模式」，後面的查表完全不知道有組這回事：
     "groups": {"ops": ["codex-mini", "claude-mini"]}, "host_groups": {"spark": ["gpu-a", "gpu-b"]},
     "hosts": {"@spark": {"from": "192.0.2.99/32"}}, "grants": {"@ops": {"@spark": ["ro", "rw"]}}
    管理員等級（選填）：hosts 的主機或主機組寫 "admin": true（一定要同時有 from），grants 才能給 "admin"。
    雲端審查（選填）：review＝{"agents": ["@local"], "by": "gemini"}，名單上的身分每次領證都要先審過（見 clean_command、issue）。
    簽名領證（選填）：keys＝{"codex-mini": "ssh-ed25519 AAAA…"}，登記了的身分每次領證都要用自己的私鑰簽；
    "require_signature": true＝沒登記公鑰的身分一律不發（全員測通後才打開）。
    同一個身分從好幾處拿到的權限合起來算（只會加、沒有「扣掉」的寫法）；同一台的 from 只能有一處寫。
    任何一處寫錯（型別不對、主機名不合法、正規化後重名、from 解析不過、用了沒定義的組）整份報錯、一張都不簽：
    寫錯時寧可全停，也不要悄悄放寬。
    """
    try:
        with open(path, encoding="utf-8-sig") as f:
            raw = json.load(f, object_pairs_hook=_no_dup, parse_constant=_no_const)
    except CertError:
        raise
    except (OSError, ValueError, RecursionError):  # 巢狀幾萬層的 JSON 會讓解析器爆掉：一樣當成讀不懂
        raise CertError("權限表讀不到或不是合法的 JSON；請使用者檢查 RT_SSH_ACL") from None
    if not isinstance(raw, dict):
        raise CertError("權限表最外層要是 JSON 物件")
    if set(raw) - {"max_minutes", "hosts", "grants", "groups", "host_groups", "review", "keys", "require_signature"}:
        raise CertError("權限表最外層只能有 max_minutes、hosts、grants、groups、host_groups、review、keys、require_signature（有打錯字的欄位），整份權限表先停用")
    g_raw, h_raw = raw.get("grants", {}), raw.get("hosts", {})
    if not isinstance(g_raw, dict) or not isinstance(h_raw, dict):
        raise CertError("權限表的 grants、hosts 都要是 JSON 物件")
    agent_groups = _groups(raw.get("groups", {}), "groups", _agent_key)
    host_groups = _groups(raw.get("host_groups", {}), "host_groups", _host_key)
    grants = {}
    seen_agents = set()
    for agent, hosts in g_raw.items():
        a = str(agent).strip().lower()
        if a in seen_agents:
            raise CertError("權限表 grants 裡同一個身分或同一組出現兩次（大小寫不同也算），整份權限表先停用")
        seen_agents.add(a)
        if not isinstance(hosts, dict):
            raise CertError("權限表 grants 裡有不合法的身分名或格式，整份權限表先停用")
        members = _members(a, agent_groups, "groups") if a.startswith(GROUP_MARK) else [_agent_key(agent)]
        if members[0] in agent_groups and not a.startswith(GROUP_MARK):
            raise CertError("權限表 grants 裡有一個身分名跟 groups 的組名一樣（要引用那一組請寫 @組名），整份權限表先停用")
        g = {}
        seen_hosts = set()
        for h, modes in hosts.items():
            hk = str(h).strip().lower()
            targets = _members(hk, host_groups, "host_groups") if hk.startswith(GROUP_MARK) else [_host_key(h)]
            key = hk if hk.startswith(GROUP_MARK) else targets[0]
            if key in host_groups:
                raise CertError("權限表 grants 裡有一台主機名跟 host_groups 的組名一樣（要引用那一組請寫 @組名），整份權限表先停用")
            if key in seen_hosts:
                raise CertError("權限表 grants 裡同一台主機或同一組主機出現兩次（大小寫不同也算），整份權限表先停用")
            seen_hosts.add(key)
            ms = modes if isinstance(modes, list) else [modes]
            ms = [str(m).strip().lower() for m in ms]
            if not ms or any(not mode_ok(m) for m in ms):
                raise CertError("權限表的模式只能是 ro、rw、as-帳號（不能是 root）或 admin，整份權限表先停用")
            for hn in targets:  # 同一台從「單獨寫」和「主機組」各拿到一些：合起來算
                g[hn] = sorted(set(g.get(hn, [])) | set(ms))
        for m in members:  # 同一個身分從「單獨寫」和「所屬的組」各拿到一些：合起來算
            mine = grants.setdefault(m, {})
            for hn, ms in g.items():
                mine[hn] = sorted(set(mine.get(hn, [])) | set(ms))
    hosts_cfg = {}
    seen_cfg = set()
    for h, cfg in h_raw.items():
        hk = str(h).strip().lower()
        grouped = hk.startswith(GROUP_MARK)
        targets = _members(hk, host_groups, "host_groups") if grouped else [_host_key(h)]
        key = hk if grouped else targets[0]
        if key in host_groups:
            raise CertError("權限表 hosts 裡有一台主機名跟 host_groups 的組名一樣（要引用那一組請寫 @組名），整份權限表先停用")
        if key in seen_cfg:
            raise CertError("權限表 hosts 裡同一台主機或同一組主機出現兩次（大小寫不同也算），整份權限表先停用")
        seen_cfg.add(key)
        if not isinstance(cfg, dict):
            raise CertError("權限表 hosts.<主機> 要是 JSON 物件，例如 {\"from\": \"192.0.2.99/32\"}")
        if not cfg:
            raise CertError("權限表 hosts.<主機> 是空的；不限制來源就整台拿掉，不要留空物件")
        if set(cfg) - {"from", "snapshot", "admin"}:
            raise CertError("權限表 hosts.<主機> 只能有 from、snapshot、admin 這三個欄位（有打錯字的欄位，例如大小寫），整份權限表先停用")
        if grouped and "snapshot" in cfg:
            raise CertError("權限表 hosts 裡的主機組只能設 from、admin；snapshot 綁的是單一台 VM，要寫在那一台自己的名字下，整份權限表先停用")
        if "admin" in cfg and not isinstance(cfg["admin"], bool):
            raise CertError("權限表 hosts.<主機>.admin 只能是 true 或 false（不要加引號），整份權限表先停用")
        one = {"from": _cidrs(cfg["from"]) if "from" in cfg else ""}
        if "snapshot" in cfg:
            try:
                one["snapshot"] = _snap.parse_cfg(cfg["snapshot"])
            except _snap.SnapError as e:
                raise CertError(f"{e}，整份權限表先停用") from None
        for hn in targets:
            if not any(hn in g for g in grants.values()):
                raise CertError("權限表 hosts 裡有一台主機在 grants 裡找不到（名字要寫得一模一樣），整份權限表先停用")
            have = hosts_cfg.setdefault(hn, {"from": ""})
            if one["from"]:
                if have["from"]:  # 兩邊都寫了來源限制：不猜哪個算數
                    raise CertError("權限表 hosts 裡有一台主機的 from 寫了兩次（自己一次、所屬的主機組一次，或兩個主機組各一次），整份權限表先停用")
                have["from"] = one["from"]
            if "snapshot" in one:
                have["snapshot"] = one["snapshot"]
            if "admin" in cfg:  # 同一台從兩處拿到不一樣的答案（組說開、自己說不開）：不猜哪個算數
                if have.get("admin", cfg["admin"]) is not cfg["admin"]:
                    raise CertError("權限表 hosts 裡有一台主機的 admin 一處寫 true、一處寫 false（自己和所屬的主機組，或兩個主機組），整份權限表先停用")
                have["admin"] = cfg["admin"]
    for one in hosts_cfg.values():  # root 等級的證一定要綁來源：被抄走也只能從指定的位址用
        if one.get("admin") is True and not one["from"]:
            raise CertError("權限表 hosts 裡開了 admin 的主機一定要寫 from（管理員證只准從哪些位址用），整份權限表先停用")
    for hosts in grants.values():  # 管理員等級要兩邊都寫：grants 給了，那台卻沒在 hosts 標 admin＝多半是手滑，整份停用
        for hn, ms in hosts.items():
            if ADMIN in ms and hosts_cfg.get(hn, {}).get("admin") is not True:
                raise CertError("權限表 grants 給了 admin，但那台主機沒有在 hosts 裡寫 \"admin\": true（兩邊都要寫），整份權限表先停用")
    mx = raw.get("max_minutes", DEFAULT_MINUTES)
    if isinstance(mx, bool) or not isinstance(mx, int) or not 1 <= mx <= HARD_MAX_MINUTES:
        raise CertError(f"權限表 max_minutes 要是 1～{HARD_MAX_MINUTES} 的整數")
    review = _review(raw["review"], agent_groups, grants) if "review" in raw else {"agents": set(), "by": ""}
    need = raw.get("require_signature", False)
    if not isinstance(need, bool):
        raise CertError("權限表 require_signature 只能是 true 或 false（不要加引號），整份權限表先停用")
    return {"grants": grants, "hosts": hosts_cfg, "max_minutes": mx, "review": review,
            "keys": _keys(raw["keys"], grants) if "keys" in raw else {}, "require_signature": need}


def check(acl: dict, agent: str, host: str, mode: str) -> None:
    if not mode_ok(mode):
        raise CertError("mode 只能是 ro（唯讀）、rw（可寫）、as-帳號（用那台既有的帳號登入；不能是 root）或 admin（管理員）")
    if mode == ADMIN and acl["hosts"].get(host, {}).get("admin") is not True:  # 先看這台開不開放，再看這個身分有沒有
        raise CertError(f"{host} 沒有開放管理員等級（權限表 hosts 裡這台要明寫 \"admin\": true）。"
                        "要開請在專案聊天問使用者，AI 不能自己改權限表。")
    allowed = acl["grants"].get(agent, {}).get(host, [])
    if mode not in allowed:
        have = acl["grants"].get(agent, {})
        mine = "、".join(f"{h}({'/'.join(m)})" for h, m in sorted(have.items())) or "沒有任何一台"
        raise CertError(f"權限表沒有授權 {agent} 用 {mode} 進 {host}（你目前能領：{mine}）。"
                        "要開權限請在專案聊天問使用者，AI 不能自己改權限表。",
                        logged="權限表沒有授權")


def rate_ok(agent: str, now: float = None) -> bool:
    now = now or time.time()
    with _rate_lock:
        return _rate_ok(agent, now)


def _rate_ok(agent: str, now: float) -> bool:
    q = [t for t in _recent.get(agent, []) if now - t < 3600]
    if len(q) >= RATE_PER_HOUR:
        _recent[agent] = q
        return False
    q.append(now)
    _recent[agent] = q
    return True


_FILLERS = frozenset("\u3164\u115f\u1160\uffa0\u2800")  # 看起來是空白、分類卻是文字的字


def clean_reason(s: str) -> str:
    s = "".join(" " if unicodedata.category(c) in ("Cc", "Cf") or c in _FILLERS else c for c in (s or ""))  # 控制字元、零寬字元不進紀錄
    s = " ".join(s.split())
    if len(s) > REASON_MAX:
        raise CertError(f"reason 最多 {REASON_MAX} 字")
    if _sshk.looks_private(s) or _sshk.secretish(s) or secret_rules.find(s):
        raise CertError("reason 看起來像鑰匙內容，已拒絕（沒有回顯）")
    return s


def clean_public_key(public_key: str) -> tuple:
    """公鑰合不合格。回傳 (型別＋內容那兩段, 指紋)；私鑰、DSA、太短的 RSA 一律拒收。"""
    line = (public_key or "").strip()
    if _sshk.looks_private(line):
        raise CertError("這看起來是私鑰！私鑰永遠不要交出去，只給 .pub 檔那一行（已拒絕，沒有存也沒有回顯）")
    fp, _algo = _sshk.fp_from_public_key(line)
    parts = line.split()
    if parts[0] == "ssh-dss":
        raise CertError("不收 DSA 鑰匙；請用 ssh-keygen -t ed25519 產生")
    if parts[0] == "ssh-rsa" and len(parts[1]) < 360:  # 2048 位元的 RSA 公鑰 base64 約 372 碼；1024 位元約 200 碼
        raise CertError("RSA 鑰匙太短；請用 ssh-keygen -t ed25519 產生")
    return f"{parts[0]} {parts[1]}", fp  # 註解丟掉


def sign(ca_key: str, public_key: str, agent: str, host: str, mode: str, minutes: int, src: str = "",
         command: str = "", ssh_keygen: str = "ssh-keygen") -> dict:
    """用 CA 簽公鑰。回傳 {cert, principal, serial, key_id, fingerprint, valid_minutes}。"""
    key, fp = clean_public_key(public_key)
    clean = key + "\n"
    # as-帳號的主體寫成「帳號@主機」：主機名和帳號名都可能有減號，用減號串起來會撞名
    # （主機 a-as-b 的帳號 c、主機 a 的帳號 b-as-c 會變成同一串）；@ 兩邊都不可能出現，也不會跟 <主機>-ro／-rw 撞。
    am = _AS_RE.fullmatch(mode)
    principal = f"root@{host}" if mode == ADMIN else f"{am.group(1)}@{host}" if am else f"{host}-{mode}"
    serial = secrets.randbits(62)
    key_id = f"roundtable:{agent}:{principal}:{serial}"
    args = [ssh_keygen, "-q", "-s", ca_key, "-I", key_id, "-n", principal, "-V", f"-1m:+{minutes}m",
            "-z", str(serial), "-O", "clear"]
    if src:
        args += ["-O", f"source-address={src}"]
    # 只能跑一段命令的證不給終端機：不然連線的人還是能從 /dev/tty 塞進審查者沒看到的東西
    args += ["-O", f"force-command={bound_command(command)}" if command else "permit-pty"]
    with tempfile.TemporaryDirectory(prefix="rt-cert-") as d:
        pub = os.path.join(d, "k.pub")
        with open(pub, "w", encoding="ascii") as f:
            f.write(clean)
        try:
            r = subprocess.run(args + [pub], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            raise CertError("簽發失敗：圓桌主機叫不動 ssh-keygen（請使用者檢查映像有沒有裝 openssh-client）")
        cert_path = os.path.join(d, "k-cert.pub")
        if r.returncode != 0 or not os.path.isfile(cert_path):
            raise CertError("簽發失敗：CA 鑰匙讀不到或格式不對（請使用者檢查 RT_SSH_CA_KEY；細節不回顯）")
        with open(cert_path, encoding="ascii") as f:
            cert = f.read().strip()
    return {"cert": cert, "principal": principal, "serial": serial, "key_id": key_id, "fingerprint": fp,
            "valid_minutes": minutes}


def _minutes(want: int, acl: dict, mode: str) -> int:
    return min(want, acl["max_minutes"], ADMIN_MAX_MINUTES) if mode == ADMIN else min(want, acl["max_minutes"])


def take_snapshot(cfg, agent, host, mode, reason):
    return _snap.take(cfg, agent, host, mode, reason)


REVIEW_LOCKED = "你這個身分要先經過雲端審查才能領證，但審查功能還沒開放，現在一律不發。請先做別的，要開放得由使用者決定"


def _reviewed(acl: dict, agent: str, host: str, mode: str, command: str, why: str, gate) -> str:
    """不在名單上回空字串；在名單上就一定要審過，回審查信編號。"""
    if agent not in acl["review"]["agents"]:
        return ""
    if not REVIEW_READY:
        raise CertError(REVIEW_LOCKED)
    if sum(unicodedata.category(c)[0] in "LN" for c in why) < ADMIN_REASON_MIN:
        raise CertError("你這個身分領證要先經過雲端審查：reason 要寫為什麼、做壞了怎麼退回")
    cmd = clean_command(command)
    rid = gate(acl["review"]["by"], agent, host, mode, cmd, why) if gate else ""
    if not rid:
        raise CertError("這次沒有經過雲端審查，不發證")
    return rid


def issue(agent: str, host: str, public_key: str, mode: str = "ro", minutes: int = 0, reason: str = "",
          command: str = "", gate=None, signature: str = "", signed_at: int = 0, case: str = "") -> dict:
    """工具的主體：檢查 → 查表 →（名單上的身分）雲端審查 → 簽。呼叫端負責記稽核紀錄。
    gate(審查者, 身分, 主機, 模式, 命令, 原因)：審過才回審查信編號，其他情況一律丟 CertError。"""
    for name, v, mx in (("command", command, 4 * COMMAND_MAX), ("host", host, 260), ("public_key", public_key, 16384), ("reason", reason, 4 * REASON_MAX),
                        ("signature", signature, SIG_MAX), ("case", case, 64)):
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
    mode_raw = mode
    mode = (mode or "ro").strip().lower()
    why = clean_reason(reason)
    want = int(minutes or DEFAULT_MINUTES)
    if want < 1:
        raise CertError("minutes 至少 1")
    if mode == ADMIN and sum(unicodedata.category(c)[0] in "LN" for c in why) < ADMIN_REASON_MIN:
        raise CertError(f"領管理員等級一定要寫 reason（要做什麼，至少 {ADMIN_REASON_MIN} 個字），這次不發")
    pub = clean_public_key(public_key)[0]  # 不合格的公鑰先擋：不吃額度，更不能等拍完快照（還清掉舊快照）才說不行
    if not rate_ok(agent):  # 在查權限表之前：被拒的請求也算次數，亂試會被擋
        raise CertError(f"一小時內最多領 {RATE_PER_HOUR} 張，請稍後再試（或檢查是不是迴圈在一直領）")
    data = signed_text(host, public_key, mode_raw, minutes, reason, command, case, signed_at)
    acl = load_acl(acl_path)
    if any(pub in ks for ks in acl["keys"].values()):
        raise CertError("public_key 要用這次臨時產生的，不能拿登記的身分鑰匙來領證")
    id_fp = ""
    if agent in acl["keys"]:
        if not signature:
            raise CertError("你這個身分登記過公鑰，領證要用自己的私鑰簽名（用 rt_client.py ssh 會自動簽；見 docs/ssh-certs.md）")
        id_fp = _verify(acl["keys"][agent], signature, data, signed_at)
    elif acl["require_signature"]:
        raise CertError("現在領證一律要簽名，你這個身分還沒登記公鑰；請使用者把你的公鑰加進權限表")
    elif signature:
        raise CertError("你這個身分還沒登記公鑰，圓桌驗不了這個簽名；請使用者把你的公鑰加進權限表")
    check(acl, agent, h, mode)
    renew = None
    if case:
        if mode == ADMIN or agent in acl["review"]["agents"]:
            raise CertError("管理員等級和要先審查的身分不能延長，請重新申請")
        renew = _case_open(case, agent, h, mode, why)
        why = renew["reason"]
    elif id_fp and sum(unicodedata.category(c)[0] in "LN" for c in why) < ADMIN_REASON_MIN:
        raise CertError(f"領證要寫 reason（要做什麼，至少 {ADMIN_REASON_MIN} 個字），這次不發")
    reviewer = acl["review"]["by"]
    review_id = _reviewed(acl, agent, h, mode, command, why, gate)
    command = clean_command(command) if review_id else ""
    snap = None
    scfg = acl["hosts"].get(h, {}).get("snapshot")
    if scfg:  # 進場前先拍快照：拍不成就不發證（先過權限表才拍，沒授權的人叫不動 PVE）
        try:
            snap = take_snapshot(scfg, agent, h, mode, why)
        except _snap.SnapError as e:
            err = CertError(f"進場前快照沒拍成，這次不發證：{e}")
            err.snapshot = getattr(e, "snapshot", None)
            raise err from None
    try:
        # 簽之前全部重看一次：等快照可能等上一分多鐘，這段時間使用者若收回權限，要照新的權限表；延長的剩餘時間也要重算
        acl = load_acl(acl_path)
        check(acl, agent, h, mode)
        if agent in acl["review"]["agents"] and (not review_id or acl["review"]["by"] != reviewer):
            raise CertError("權限表剛改了雲端審查的規定（要先審，或換了審查者），請重新領一次")
        if (acl["keys"].get(agent) or acl["require_signature"]) and id_fp not in \
                [_sshk.fp_from_public_key(k)[0] for k in acl["keys"].get(agent, [])]:
            raise CertError("權限表上你的公鑰剛改過，請重新領一次")
        mins = _minutes(want, acl, mode)
        if renew:
            mins = min(mins, _case_open(case, agent, h, mode, why)["left"])
        out = sign(ca, public_key, agent, h, mode, mins, acl["hosts"].get(h, {}).get("from", ""), command)
    except CertError as e:
        e.snapshot = snap  # 快照已經拍了：讓呼叫端記一筆
        raise
    out.update({"host": h, "mode": mode, "reason": why, "expires_at": int(time.time()) + mins * 60, "snapshot": snap,
                "command": command, "review_id": review_id, "signed_by": id_fp, "case": "", "renewals": 0})
    if mode != ADMIN and not review_id:
        now = time.time()
        with _sig_lock:
            for k in [k for k, c in _cases.items() if now - c["start"] > 2 * CASE_MAX_S]:  # 沒人延長的舊案也要清
                del _cases[k]
            if renew:
                c = _cases.setdefault(case, {k: v for k, v in renew.items() if k != "left"})
                c.update({"expires": max(c["expires"], now + mins * 60), "renewals": c["renewals"] + 1})
            else:
                case = secrets.token_hex(8)
                c = _cases[case] = {"agent": agent, "host": h, "mode": mode, "start": now, "expires": now + mins * 60,
                                    "renewals": 0, "reason": why}
            out.update({"case": case, "renewals": c["renewals"], "case_ends_at": int(c["start"]) + CASE_MAX_S})
    return out
