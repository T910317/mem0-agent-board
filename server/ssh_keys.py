"""SSH 鑰匙盤點（君子協定，2026-12-13）：純函式，不碰儲存層。

每個 AI 上圓桌後，自己把手上持有的 SSH 鑰匙「公鑰指紋」報上來，並寫這把鑰匙通哪幾台主機、屬於哪個 cluster。
目的不是發權限（完整 ACL 留到 3.5），而是讓 AI 自己查得到「我手上有哪些鑰匙、通得到哪幾台」，不用跑去問使用者。

安全底線：
- 只收「指紋」或「公鑰那一行」（.pub 檔），公鑰會在這裡當場算成 SHA256 指紋，公鑰本體與註解一律不存。
- 任何欄位有私鑰的格式特徵（PEM 標頭、OpenSSH／PuTTY／openssl／JWK）整筆拒收；會原樣存下來的 hosts、cluster、note
  另外檢查「像鑰匙內容的亂碼」（見 secretish）；fingerprint、public_key 只取算出來的指紋，原文不存。整筆拒收時什麼都不存，
  錯誤訊息也不引用使用者給的內容（不會把私鑰抄進回應、紀錄或錯誤）。
- 防的是「不小心貼錯」（整塊私鑰、整行、整串 base64／hex，或拆成一段段的常見寫法）。
  手上有私鑰的 AI 存心把它切成很碎的小片段、或拆成好幾台「主機名」偷渡，這裡擋不完（它用 message_send 也一樣送得出去），
  那是信任問題，不在君子協定的範圍；指紋欄格式本身也無法分辨「43 碼的指紋」和「43 碼的別的東西」。
"""
import base64
import binascii
import hashlib
import ipaddress
import re
import unicodedata

import secret_rules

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
    r"(?<!-)-{4,}\s*BEGIN[^\n]{0,40}PRIVATE|PRIVATE[\s_-]{0,3}KEY\s*-{4}|(?<!-)-{4,}\s*BEGIN\s+(OPENSSH|RSA|DSA|EC|ENCRYPTED)\b|"
    r"b3BlbnNzaC1rZXktdjE|PuTTY-User-Key-File|Private-Lines\s*:|Private-MAC\s*:|Private-Key\s*:\s*\(|"
    r"\b(priv|prime[12]|privateExponent|exponent[12]|coefficient)\s*:\s*(?:[0-9a-f]{2}:){3}|\"d\"\s*:\s*\"[A-Za-z0-9_-]{20}|"
    r"\"kty\"\s*:", re.I)
# 會被原樣存下來的欄位（hosts、cluster、note）：找「像鑰匙內容的亂碼」。貼錯時常見的樣子：一整串、aa:bb:cc…、
# 每幾碼空一格或換行縮排。三條規則（任一條中就拒）：
# 1. hex：一串片段（中間夾空白或 : , - _ . /）接起來全是 hex、有數字也有字母、9 種以上不同字元、總長 24 以上。
#    一般文字幾乎不會整串都是 0-9a-f；單一欄位裡 db-01 db-02 這種重複短詞用到的字元很少，不會中。
# 2. 長亂碼：單一個不含空白的片段（base64url 的 - _ 也算在片段裡）20 碼以上，大小寫數字都有、字元類別切換頻繁。
#    MacBookPro、id_rsa_GitLab_CI 這種產品名、檔名太短或切換不夠頻繁，不會中。
# 3. 等長切塊：6 段以上幾乎等長的短片段（或 2 段以上等長、每段 8 碼以上），接起來 24 碼以上且大小寫數字都有、切換頻繁。
#    一般句子的單字長短不一，不會中。
# 另外不管長相，連續 40 個以上英數（不含 - _ /）一律拒。
_RUN = re.compile(r"[A-Za-z0-9+=]+(?:[\s:,\-_./]+[A-Za-z0-9+=]+)*")  # 片段與分隔字元不重疊，不會回溯爆炸
_PIECE = re.compile(r"[A-Za-z0-9+=]+")
_WORD = re.compile(r"[A-Za-z0-9+=_-]+")
_CHUNK = re.compile(r"[A-Za-z0-9+/=_-]+")
_LONG_RUN = re.compile(r"[A-Za-z0-9+=]{40,}")
RUN_MIN = 24
WORD_MIN = 20
SWITCH_RATE = 0.40


def _kind(c: str) -> int:
    return 0 if c.isdigit() else 1 if c.isupper() else 2 if c.islower() else 3


def _mixed_switchy(s: str) -> bool:
    s = "".join(c for c in s if c.isalnum())
    kinds = [_kind(c) for c in s]
    if not (0 in kinds and 1 in kinds and 2 in kinds) or len(set(s)) < 12:
        return False
    sw = sum(1 for a, b in zip(kinds, kinds[1:]) if a != b)
    return len(kinds) > 1 and sw / (len(kinds) - 1) >= SWITCH_RATE


_PATH_PART = re.compile(r"^[A-Z]?[a-z]{3,}$")


def _pathish(chunk: str) -> bool:
    """含 / 而且有一段是普通單字（HomeLab、Keys、home）：當成路徑，不當 base64。"""
    return "/" in chunk and any(_PATH_PART.match(p) for p in re.split(r"[/_-]", chunk))


_WORDLIKE = re.compile(r"[A-Z]?[a-z]{3,}|[A-Z][a-z]{2}|[A-Z]{2,}(?![a-z])")


def _name_seg(x: str) -> bool:
    """一段像取名的：字母後面接編號（ProLiant、DL380、node3、RACK07、8GB），大小寫最多切換 3 次。"""
    if not re.fullmatch(r"[A-Za-z]+\d*|\d+[A-Za-z]{0,2}", x):
        return False
    k = [c.isupper() for c in x if c.isalpha()]
    return sum(1 for a, b in zip(k, k[1:]) if a != b) <= 3


def _wordy_segments(w: str) -> bool:
    """用 - _ 分成 3 段以上，而且每段都像取名（字母開頭的至少 2 段）。"""
    segs = [x for x in re.split(r"[-_]", w) if x]
    return len(segs) >= 3 and all(len(x) <= 10 and _name_seg(x) for x in segs) and sum(1 for x in segs if x[0].isalpha()) >= 2


def _wordy(w: str) -> bool:
    """看起來是人取的名字，不當亂碼：
    - 用 - 或 _ 分成 3 段以上、每段 1～10 碼、長短不一（HP-ProLiant-DL380-Gen10、dc1-RACK07-U22-node3）；
      隨機 base64url 幾乎不會剛好長這樣；
    - 或四成以上的英數是像單字的片段（AzureDevOps_ProdDeployKey01）。"""
    segs = [x for x in re.split(r"[-_]", w) if x]
    alpha_led = sum(1 for x in segs if x[0].isalpha())
    if len(segs) >= 3 and all(len(x) <= 10 and _name_seg(x) for x in segs) and alpha_led >= 2:
        return True
    alnum = sum(c.isalnum() for c in w)
    return alnum > 0 and sum(len(m) for m in _WORDLIKE.findall(w)) * 5 >= alnum * 2  # 四成以上


def _fleet(chunks: list) -> bool:
    """一排機群名（Web01 Web02…、Dev1 Stg1 Prd1…、node-A1 node-B2…）：六成以上的段，字母開頭的前兩碼跟別段一樣。
    隨機 base64 切塊幾乎不會這樣。"""
    pre = [c[:2].lower() for c in chunks if len(c) >= 2 and c[0].isalpha()]
    shared = sum(1 for p in pre if pre.count(p) >= 2)
    return shared * 5 >= len(chunks) * 3


def _looks_random(run: str) -> bool:
    pieces = _PIECE.findall(run)
    joined = "".join(pieces)
    if len(joined) >= RUN_MIN and all(c in "0123456789abcdefABCDEF" for c in joined) \
            and any(c.isdigit() for c in joined) and any(c.isalpha() for c in joined) and len(set(joined.lower())) >= 9:
        return True
    words = _WORD.findall(run)
    chunks_all = [c for c in _CHUNK.findall(run) if not _pathish(c)]
    # 一整串 24 碼以上、中間沒有分隔的 base64（或 32 碼以上、分段又不像取名的）（含 base64url 的 - _）：只看亂不亂，不給「像取名」的豁免
    if any(len(c) >= 24 and "-" not in c.strip("-") and "_" not in c.strip("_") and _mixed_switchy(c) for c in chunks_all) or \
            any(len(c) >= 32 and _mixed_switchy(c) and not _wordy_segments(c) for c in chunks_all):
        return True
    if any(len(w) >= WORD_MIN and _mixed_switchy(w) and not _wordy(w) for w in words + chunks_all):
        return True
    chunks = _CHUNK.findall(run)  # 切塊看「段」：只按空白和 : , . 切（base64 自己的 + / - _ 算在段裡）
    if len(joined) >= RUN_MIN and len(chunks) >= 2:
        body = chunks[:-1] if len(chunks) > 2 else chunks  # 最後一段可能比較短
        lens = {len(p) for p in body}
        even = max(lens) - min(lens) <= 1
        if even and (len(chunks) >= 6 or min(lens) >= 8) and _mixed_switchy(joined) and not _fleet(chunks):
            return True
    return False


_IP_LIKE = re.compile(r"(?<![0-9A-Fa-f:.])[0-9A-Fa-f:.]{3,45}(?![0-9A-Fa-f:.])")  # 不回溯；有 : 或 . 才當候選


def _drop_ips(text: str) -> str:
    """備註裡的 IPv4／IPv6 位址先拿掉再看亂碼（完整寫法的 IPv6 天生就是 32 碼 hex）。"""
    def sub(m):
        if ":" not in m.group(0) and "." not in m.group(0):
            return m.group(0)
        raw = m.group(0)
        for t in (raw, raw.rstrip("."), raw.strip(".:")):  # 先試原樣：IPv6 開頭/結尾的 :: 不能先剝掉
            try:
                ipaddress.ip_address(t)
                return " "
            except ValueError:
                continue
        return raw
    return _IP_LIKE.sub(sub, text)


def secretish(text: str) -> bool:
    text = _drop_ips(text or "")
    return bool(_LONG_RUN.search(text)) or any(_looks_random(m.group(0)) for m in _RUN.finditer(text))


SHA256_RE = re.compile(r"SHA256:([A-Za-z0-9+/]{43})(?![A-Za-z0-9+/])")
HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9][A-Za-z0-9_-]{0,62}(\.[A-Za-z0-9_-]{1,63})*\.?$")  # 主機名（FQDN 253 字、每段 63）或 IPv4；不收帳號@、路徑
CLUSTER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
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
    """會原樣存下來、顯示在公告欄的欄位：再多擋一層「像鑰匙內容的亂碼」（見 secretish）。"""
    if any(secretish(f) or secret_rules.find(f or "") for f in fields):
        raise SshKeyError("hosts／cluster／note 裡有像鑰匙內容的亂碼（一長串英數、或拆成一段段的 hex／base64），整筆已拒收、沒有存；"
                          "這幾欄只寫主機名、cluster 名、放在哪（例如 995 上的 ~/.ssh/id_ed25519）")


def _is_ip(h: str) -> bool:
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        return False


def _guard_hosts(hs: list) -> None:
    """主機清單：IP 不看（IPv6 天生就是一串 hex）；其他每台單獨看像不像亂碼。"""
    # 每台各看各的，不跨主機接起來看：成排的機群名（db01…db10、k8sWorker1…）接起來很容易像亂碼，
    # 而「把私鑰拆成好幾台主機名」不是不小心貼錯會出現的樣子（屬於存心偷渡，不在範圍內）
    if any(secretish(h) or secret_rules.find(h) for h in hs if not _is_ip(h)):
        raise SshKeyError("hosts 裡有像鑰匙內容的亂碼（一長串英數、或拆成好幾段的 hex／base64），整筆已拒收、沒有存；"
                          "hosts 只寫主機名或 IP")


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
    if len(blob) <= 4 + len(algo) or int.from_bytes(blob[:4], "big") != len(algo) or blob[4:4 + len(algo)] != algo:
        raise SshKeyError("public_key 內容跟開頭的演算法對不起來，請整行原樣複製 .pub 檔")
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return fp, ALGO_SHORT.get(parts[0], parts[0])


def parse_fingerprint(s: str) -> tuple:
    """指紋（SHA256:…，也可以整行貼 ssh-keygen -lf 的輸出）→ (正規化指紋, 演算法短名或空)。只收 SHA256（同一把不會因為格式不同變兩筆）。"""
    s = (s or "").strip()
    m = SHA256_RE.search(re.sub(r"(?i)\bsha256:", "SHA256:", s))
    if not m:
        raise SshKeyError("fingerprint 要長得像 SHA256:（後面 43 碼）；用 ssh-keygen -lf 你的鑰匙.pub 可以印出來"
                          "（舊的 MD5 格式不收，也不要寫進 note；請改用 SHA256：ssh-keygen -lf -E sha256）")
    fp = "SHA256:" + m.group(1)
    tail = _ALGO_TAIL.search(s)
    algo = tail.group(1) if tail and tail.group(1) in ALGO_WORDS else ""
    return fp, algo


def norm_host(h: str) -> str:
    """主機名／IPv4（照原樣轉小寫）或 IPv6（轉標準寫法）；都不是就拒收（不引用原文）。"""
    h = (h or "").strip()
    if "%" in h:
        raise SshKeyError("hosts 的 IPv6 不要帶 %網卡（scope id），寫位址本身就好")
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]  # [2001:db8::1] 這種寫法
    try:
        return str(ipaddress.ip_address(h))  # IPv4／IPv6 都轉成標準寫法（::ffff:1.2.3.4 這類照 ipaddress 的寫法）
    except ValueError:
        pass
    if HOST_RE.match(h) and not re.fullmatch(r"\d+(\.\d+)+\.?", h):  # 數字點號卻不是合法 IPv4（192.168.001.010）不收；995 這種別名照收
        return h.lower().rstrip(".")
    raise SshKeyError("hosts 只能寫主機名、IPv4 或 IPv6（主機名是英數與 . _ -，每段 63 字內；用逗號或空白隔開），不要寫帳號@、:埠號或路徑")


_HOST_SPLIT = re.compile(r"[\s,，、;；]+")


def split_hosts(s: str) -> list:
    out = []
    for h in _HOST_SPLIT.split((s or "").strip()):
        if not h:
            continue
        hl = norm_host(h)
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
    # 只收看得見的字（跟布告欄一樣）：零寬字元、方向控制、私用區、tag 字元會讓公告欄顯示跟實際內容不同
    if any(unicodedata.category(c) in ("Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp") for c in s):
        raise SshKeyError("note 只能用看得見的字（不收零寬字元、方向控制字元等）")
    if len(s) > NOTE_MAX:
        raise SshKeyError(f"note 最多 {NOTE_MAX} 字（例如：995 上的 ~/.ssh/id_ed25519）")
    return s


# 先卡長度再跑任何檢查（正規式遇到超長輸入會很慢，而工具是同步跑的，會卡住整台伺服器）
MAX_LEN = {"fingerprint": 1200, "public_key": 16384, "hosts": MAX_HOSTS_PER_KEY * 260, "cluster": 200, "note": 4 * NOTE_MAX,
           "agent": 200, "host": 260}


def check_len(**fields) -> None:
    for k, v in fields.items():
        if not isinstance(v, str) or len(v) > MAX_LEN[k]:
            raise SshKeyError(f"{k} 太長或格式不對（上限 {MAX_LEN[k]} 字），整筆已拒收、沒有存")


def normalize(fingerprint: str = "", public_key: str = "", hosts: str = "", cluster: str = "", note: str = "") -> dict:
    """驗證一筆上報，回 {fp, algo, hosts[], cluster, note}。先卡長度、再擋私鑰、再解析；任何錯誤都不引用原文。"""
    check_len(fingerprint=fingerprint or "", public_key=public_key or "", hosts=hosts or "", cluster=cluster or "", note=note or "")
    _guard(fingerprint, public_key, hosts, cluster, note)
    _guard_stored(cluster, " ".join((note or "").split()))  # 看收合空白後、實際會存的樣子
    fparts = (fingerprint or "").split()
    if len(fparts) >= 2 and fparts[0] in KEY_ALGOS and fparts[1].startswith("AAAA") and "SHA256:" not in fingerprint.upper() and not (public_key or "").strip():
        fingerprint, public_key = "", fingerprint  # 把 .pub 那一行貼到 fingerprint 欄：當成 public_key 收
    if bool((fingerprint or "").strip()) == bool((public_key or "").strip()):
        raise SshKeyError("fingerprint 和 public_key 二選一給一個（只給公開的那部分）")
    if (public_key or "").strip():
        if len(public_key.strip().splitlines()) > 1:
            raise SshKeyError("public_key 一次只給一行（一把鑰匙）")
        fp, algo = fp_from_public_key(public_key)
    else:
        fp, algo = parse_fingerprint(fingerprint)
    hs, cl = split_hosts(hosts), clean_cluster(cluster)
    _guard_hosts([h.strip("[]") for h in _HOST_SPLIT.split((hosts or "").strip()) if h])  # 看原文（轉小寫前），大小寫混雜是亂碼的特徵
    if not hs and not cl:
        raise SshKeyError("請寫這把鑰匙通哪幾台（hosts）或哪個 cluster（cluster），不然盤點沒有意義")
    return {"fp": fp, "algo": algo, "hosts": hs, "cluster": cl, "note": clean_note(note)}


def short(fp: str) -> str:
    """顯示用前綴：SHA256:abcdefgh。"""
    if fp.startswith("SHA256:"):
        return fp[:7 + FP_SHOW]
    return fp[:FP_SHOW]


def norm_fp_prefix(s: str) -> str:
    """移除用的前綴：SHA256: 大小寫不拘（後面的 base64 大小寫有分）；整行貼 ssh-keygen -lf 的輸出也認。"""
    s = (s or "").strip()
    m = re.search(r"(?i)sha256:([A-Za-z0-9+/]{6,43})", s)
    if m:
        return "SHA256:" + m.group(1)
    if s[:7].lower() == "sha256:":
        return "SHA256:" + s[7:]
    return "SHA256:" + s if s and ":" not in s else s  # 公告欄上看到的 8 碼（沒帶 SHA256:）也認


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
    host_to_cl: dict = {}
    for c, members in clusters.items():
        for h in members:
            host_to_cl.setdefault(h, []).append(c)
    allh = set(direct)
    todo = list(direct)
    for members in cl.values():
        for h in members:
            if h not in allh:
                allh.add(h)
                todo.append(h)
    while todo:  # 廣度優先：每台主機、每個 cluster 各只看一次
        h = todo.pop()
        for c in host_to_cl.get(h, ()):
            if c in cl:
                continue
            cl[c] = clusters[c]
            for m in clusters[c]:
                if m not in allh:
                    allh.add(m)
                    todo.append(m)
    return {"hosts": sorted(direct), "clusters": {k: cl[k] for k in sorted(cl)}, "all": sorted(allh)}
