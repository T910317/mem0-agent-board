"""SSH 鑰匙盤點（君子協定，2026-12-13）：純函式，不碰儲存層。

每個 AI 上圓桌後，自己把手上持有的 SSH 鑰匙「公鑰指紋」報上來，並寫這把鑰匙通哪幾台主機、屬於哪個 cluster。
目的不是發權限（完整 ACL 留到 3.5），而是讓 AI 自己查得到「我手上有哪些鑰匙、通得到哪幾台」，不用跑去問使用者。

安全底線：
- 只收「指紋」或「公鑰那一行」（.pub 檔），公鑰會在這裡當場算成 SHA256 指紋，公鑰本體與註解一律不存。
- 任何欄位看起來像私鑰（PEM 標頭、OpenSSH／PuTTY 私鑰格式、很長一段 base64）整筆拒收、什麼都不存，
  錯誤訊息也不引用使用者給的內容（不會把私鑰抄進回應、紀錄或錯誤）。
- 防的是「不小心貼錯」（整塊私鑰、整行、整串 base64／hex，或拆成一段段的常見寫法）。
  手上有私鑰的 AI 存心把它切成很碎的小片段偷渡，這裡擋不完（它用 message_send 也一樣送得出去），
  那是信任問題，不在君子協定的範圍；指紋欄格式本身也無法分辨「43 碼的指紋」和「43 碼的別的東西」。
"""
import base64
import binascii
import hashlib
import re

FP_SHOW = 8            # 顯示用：SHA256: 後面前幾碼（跟 ssh-keygen -lf 印出來的開頭一樣，終端機一眼對得上）
MAX_KEYS_PER_AGENT = 20
MAX_HOSTS_PER_KEY = 30
NOTE_MAX = 80

KEY_ALGOS = ("ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
             "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com", "ssh-dss")
ALGO_SHORT = {"ssh-ed25519": "ED25519", "ssh-rsa": "RSA", "ssh-dss": "DSA",
              "ecdsa-sha2-nistp256": "ECDSA", "ecdsa-sha2-nistp384": "ECDSA", "ecdsa-sha2-nistp521": "ECDSA",
              "sk-ssh-ed25519@openssh.com": "ED25519-SK", "sk-ecdsa-sha2-nistp256@openssh.com": "ECDSA-SK"}
ALGO_WORDS = {"ED25519", "RSA", "DSA", "ECDSA", "ED25519-SK", "ECDSA-SK"}

# 私鑰的長相：PEM 標頭、OpenSSH 私鑰檔（base64 開頭 openssh-key-v1）、PuTTY 私鑰檔、PKCS#8 等
# 只認「格式特徵」，不認一般英文：note 寫 "private key at ~/.ssh/id_ed25519" 這種說明不會被誤擋
_PRIVATE_MARKS = re.compile(
    r"-----\s*BEGIN[^\n]{0,40}PRIVATE|PRIVATE[\s_-]*KEY\s*-----|BEGIN\s+OPENSSH|BEGIN\s+(RSA|DSA|EC|ENCRYPTED)\b|"
    r"b3BlbnNzaC1rZXktdjE|PuTTY-User-Key-File|Private-Lines|Private-MAC|Private-Key\s*:|\bpriv\s*:|"
    r"privateExponent|\bprime[12]\b|\"d\"\s*:|\"kty\"", re.I)
# 會被原樣存下來的欄位（hosts、cluster、note）：連續 24 個以上 base64／hex 字元就當成可能是鑰匙本體拒收。
# ed25519 私鑰最短的寫法（32 位元組 base64 44 字、hex 64 字、PKCS#8 64 字）都會撞到；正常主機名、路徑、說明不會這麼長一串。
_SECRETISH = re.compile(r"[A-Za-z0-9+/=]{24,}")
_HEX_PAIRS = re.compile(r"(?:\b[0-9a-fA-F]{2}[:\s-]){6,}")  # aa:bb:cc… 或 aa bb cc…（openssl 印私鑰的樣子）
_TOKEN = re.compile(r"[A-Za-z0-9]+")
RANDOM_BUDGET = 24  # 所有存下來的欄位加起來，「像亂碼」的英數片段總長到這個數就拒收


def _classes(tok: str) -> int:
    """字元類別（數字／大寫／小寫）切換幾次：亂碼切得很頻繁，正常字（pve-node01、MyServer、id_ed25519）切得少。"""
    k = [0 if c.isdigit() else 1 if c.isupper() else 2 for c in tok]
    return sum(1 for a, b in zip(k, k[1:]) if a != b)


def _randomish_len(text: str) -> int:
    """把私鑰拆碎（夾冒號、空白、-、_、逗號）塞進主機名／備註也算：看每個英數片段像不像亂碼，總長加起來。"""
    total = 0
    for tok in _TOKEN.findall(text or ""):
        n, sw = len(tok), _classes(tok)
        hexy = n >= 4 and all(c in "0123456789abcdefABCDEF" for c in tok) and any(c.isdigit() for c in tok) \
            and any(c.isalpha() for c in tok)
        if (n >= 10 and sw >= 5) or (5 <= n < 10 and sw >= 3) or (3 <= n < 5 and sw >= 2) or (hexy and sw >= 2):
            total += n
    return total
SHA256_RE = re.compile(r"SHA256:([A-Za-z0-9+/]{43})(?![A-Za-z0-9+/])")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")  # 主機名或 IP（不收帳號@、不收路徑）
CLUSTER_RE = HOST_RE
_ALGO_TAIL = re.compile(r"\(([A-Z0-9-]{2,12})\)\s*$")

PRIVATE_REFUSED = ("看起來像私鑰，整筆已拒收，什麼都沒有存。請只給公鑰（.pub 檔裡那一行）或 "
                   "ssh-keygen -lf 印出來的指紋（SHA256:…）；私鑰絕對不要貼到任何地方。")


class SshKeyError(ValueError):
    """給 AI 看的錯誤；訊息一律不含使用者輸入的原文。"""


def looks_private(s: str) -> bool:
    s = s or ""
    return bool(_PRIVATE_MARKS.search(s))


def _guard(*fields: str) -> None:
    """私鑰特徵：任何欄位都查。"""
    for f in fields:
        if looks_private(f):
            raise SshKeyError(PRIVATE_REFUSED)


def _guard_stored(*fields: str) -> None:
    """會原樣存下來、顯示在公告欄的欄位：再多擋一層「一長串 base64／hex」。"""
    if any(_SECRETISH.search(f or "") or _HEX_PAIRS.search(f or "") for f in fields) \
            or sum(_randomish_len(f) for f in fields) >= RANDOM_BUDGET:
        raise SshKeyError("hosts／cluster／note 裡有像鑰匙內容的亂碼（一長串英數、或拆成一段段的 hex／base64），整筆已拒收、沒有存；"
                          "這幾欄只寫主機名、cluster 名、放在哪（例如 995 上的 ~/.ssh/id_ed25519）")


def fp_from_public_key(line: str) -> tuple:
    """公鑰一行（演算法 base64 [註解]）→ (SHA256:..., 演算法短名)。註解丟掉。格式不對就拒收（不引用原文）。"""
    parts = (line or "").strip().split()
    # authorized_keys 那種前面有選項的不收：要乾淨的 .pub 一行
    if len(parts) < 2 or parts[0] not in KEY_ALGOS:
        raise SshKeyError("public_key 要是 .pub 檔裡那一行（例如 ssh-ed25519 AAAA… 註解），格式不對；或改給 fingerprint")
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except (binascii.Error, ValueError):
        raise SshKeyError("public_key 的第二段不是合法的 base64，請整行原樣複製 .pub 檔")
    algo = parts[0].encode()
    if len(blob) < 4 + len(algo) or int.from_bytes(blob[:4], "big") != len(algo) or blob[4:4 + len(algo)] != algo:
        raise SshKeyError("public_key 內容跟開頭的演算法對不起來，請整行原樣複製 .pub 檔")
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return fp, ALGO_SHORT.get(parts[0], parts[0])


def parse_fingerprint(s: str) -> tuple:
    """指紋（SHA256:…，也可以整行貼 ssh-keygen -lf 的輸出）→ (正規化指紋, 演算法短名或空)。只收 SHA256（同一把不會因為格式不同變兩筆）。"""
    s = (s or "").strip()
    m = SHA256_RE.search(re.sub(r"(?i)\bsha256:", "SHA256:", s))
    if not m:
        raise SshKeyError("fingerprint 要長得像 SHA256:（後面 43 碼）；用 ssh-keygen -lf 你的鑰匙.pub 可以印出來"
                          "（舊的 MD5 格式不收，請改用 SHA256）")
    fp = "SHA256:" + m.group(1)
    tail = _ALGO_TAIL.search(s)
    algo = tail.group(1) if tail and tail.group(1) in ALGO_WORDS else ""
    return fp, algo


def split_hosts(s: str) -> list:
    out = []
    for h in re.split(r"[\s,，、;；]+", (s or "").strip()):
        if not h:
            continue
        if not HOST_RE.match(h):
            raise SshKeyError("hosts 只能寫主機名或 IP（英數與 . _ -，每個 63 字內，用逗號或空白隔開），不要寫帳號@或路徑")
        hl = h.lower()
        if hl not in out:
            out.append(hl)
    if len(out) > MAX_HOSTS_PER_KEY:
        raise SshKeyError(f"一把鑰匙最多寫 {MAX_HOSTS_PER_KEY} 台主機；整個 cluster 請用 cluster 欄位")
    return out


def clean_cluster(s: str) -> str:
    s = (s or "").strip()
    if s and not CLUSTER_RE.match(s):
        raise SshKeyError("cluster 只能是英數與 . _ -（63 字內），例如 pve-main")
    return s.lower()


def clean_note(s: str) -> str:
    s = " ".join((s or "").split())
    if len(s) > NOTE_MAX:
        raise SshKeyError(f"note 最多 {NOTE_MAX} 字（例如：995 上的 ~/.ssh/id_ed25519）")
    return s


def normalize(fingerprint: str = "", public_key: str = "", hosts: str = "", cluster: str = "", note: str = "") -> dict:
    """驗證一筆上報，回 {fp, algo, hosts[], cluster, note}。先擋私鑰、再解析；任何錯誤都不引用原文。"""
    _guard(fingerprint, public_key, hosts, cluster, note)
    _guard_stored(hosts, cluster, note)
    if (fingerprint or "").strip().split(" ", 1)[0] in KEY_ALGOS and not (public_key or "").strip():
        fingerprint, public_key = "", fingerprint  # 把 .pub 那一行貼到 fingerprint 欄：當成 public_key 收
    if bool((fingerprint or "").strip()) == bool((public_key or "").strip()):
        raise SshKeyError("fingerprint 和 public_key 二選一給一個（只給公開的那部分）")
    if (public_key or "").strip():
        if "\n" in public_key.strip():
            raise SshKeyError("public_key 一次只給一行（一把鑰匙）")
        fp, algo = fp_from_public_key(public_key)
    else:
        fp, algo = parse_fingerprint(fingerprint)
    hs, cl = split_hosts(hosts), clean_cluster(cluster)
    if not hs and not cl:
        raise SshKeyError("請寫這把鑰匙通哪幾台（hosts）或哪個 cluster（cluster），不然盤點沒有意義")
    return {"fp": fp, "algo": algo, "hosts": hs, "cluster": cl, "note": clean_note(note)}


def short(fp: str) -> str:
    """顯示用前綴：SHA256:abcdefgh。"""
    if fp.startswith("SHA256:"):
        return fp[:7 + FP_SHOW]
    return fp[:FP_SHOW]


def norm_fp_prefix(s: str) -> str:
    """移除用的前綴：SHA256: 大小寫不拘（後面的 base64 大小寫有分）。"""
    s = (s or "").strip()
    return "SHA256:" + s[7:] if s[:7].lower() == "sha256:" else s


def clusters_of(entries: list) -> dict:
    """所有人報的合起來：cluster 名 → 已知主機（排序）。cluster 由 AI 上報時自己寫（使用者 12/13 選 A）。"""
    out: dict = {}
    for e in entries:
        c = e.get("cluster") or ""
        if c:
            out.setdefault(c, set()).update(e.get("hosts") or [])
    return {k: sorted(v) for k, v in out.items()}


def reach(entries: list, clusters: dict) -> dict:
    """某身分的鑰匙清單 → {"hosts": 直接寫的主機, "clusters": {名: 成員}, "all": 全部通得到的主機}。
    只要通得到 cluster 裡任一台，就算整個 cluster 都回得去（使用者的實際用法）；會一路推下去
    （通到 c1 的某台，那台也在 c2 裡，c2 也算），直到不再多出主機。"""
    direct, cl = set(), {}
    for e in entries:
        direct.update(e.get("hosts") or [])
        c = e.get("cluster") or ""
        if c:
            cl[c] = clusters.get(c, [])
    allh = set(direct)
    for members in cl.values():
        allh.update(members)
    grew = True
    while grew:
        grew = False
        for c, members in clusters.items():
            if c not in cl and allh.intersection(members):
                cl[c] = members
                allh.update(members)
                grew = True
    return {"hosts": sorted(direct), "clusters": {k: cl[k] for k in sorted(cl)}, "all": sorted(allh)}
