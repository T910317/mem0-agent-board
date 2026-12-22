"""共享文字的寫入前檢查。只回傳分類，保留一般說明、範例與提交指紋。"""
import re
import unicodedata
from bisect import bisect_left

_EN_KEY = (r"(?:password|passwd|passphrase|pwd|secret|api[_-]?key|access[_-]?key|private[_-]?key|auth[_-]?token|token"
           r"|credentials?|(?<![A-Za-z])pass(?![A-Za-z]))")
_ZH_KEY = r"(?:密碼|密码|口令|權杖|权杖|金鑰|金钥|密鑰|密钥|私鑰|私钥|通行碼|通關碼|PIN碼|PIN 碼)"
_SEP = r"(?P<sep>[:=：＝]|->|→|\bis\b|\bwas\b)"
_Q = r"(?P<q>\\?[\"'`「『“‘【])?"
# 必須看完整值才可套用遮罩、檔名及環境變數的排除。值字元不含引號或空白。
_VAL = _Q + r"(?P<v>[A-Za-z0-9\u4e00-\u9fff!@#$%^&*()_+\-=.~/?]{4,}+)"

# 鍵名結尾是這些，講的是設定或用量，不是值本身
_NONSECRET_SUFFIX = re.compile(r"(?i)[_-](?:count|counts|policy|path|paths|file|files|usage|used|len|length|limit|limits|ttl|"
                               r"window|budget|hash|algo|algorithm|at|name|names|env|var|type|format|rule|rules|size|max|min)$")
# 中文鍵名和值之間出現這些，講的是檔案、指紋這類說明
_ZH_DESC = re.compile(r"指紋|檔|路徑|名稱|名字|長度|規則|政策|雜湊|演算法|格式")
_PASSWORD_KEYS = re.compile(r"(?i)pass(?:word|wd|phrase)?(?![a-z])|pwd|密碼|密码|口令|通行碼|通關碼|(?<![A-Za-z])pin(?![A-Za-z])")
_HAN = re.compile(r"[\u4e00-\u9fff]")
_SYMBOL_SEP = r"(?:[:=：＝]|->|→)"
# 空白不含鍵名或值，直接一次吃完；避免長空白截在 400 字後反而漏掉真正的值。
_EN_ASSIGN = (r"(?i)(?P<k>" + _EN_KEY + r"[A-Za-z0-9_\-]{0,32})\\?[\"'`]?[ \t]{0,8388608}+"
              + _SEP + r"[ \t]{0,8388608}+")
_ZH_ASSIGN = (r"(?i)(?P<k>" + _ZH_KEY + r")\\?[\"'`]?[ \t]{0,8388608}+(?:（[^）\n]{0,6}）|\([^)\n]{0,6}\))?[ \t]{0,8388608}+"
              r"(?P<g>(?:(?!" + _ZH_KEY + r")[\u4e00-\u9fff \t]){0,6}?)"
              r"(?P<sep>(?:是|為|一律用|\bis\b|\bwas\b)[ \t]{0,8388608}+(?:" + _SYMBOL_SEP + r")?|" + _SYMBOL_SEP + r")[ \t]{0,8388608}+")
_VALUE_START = _Q + r"(?P<v>[^\r\n])"
_CLOSING = {"\"": "\"", "'": "'", "`": "`", "「": "」", "『": "』", "“": "”", "‘": "’", "【": "】"}
_PLACEHOLDER = re.compile(r"(?:〔.*〕|<.*>|＜.*＞|（.*）|\(.*\)|\[.*\]|【.*】|《.*》|\{.*\})")
_QUOTED = re.compile(r"[^\r\n\"'`「」『』“”‘’【】]*+")
_UNQUOTED = re.compile(r"[^\s,;，。；\"'`「」『』“”‘’【】]+")
_ASCII_VALUE = re.compile(r"[A-Za-z0-9!@#$%^&*()_+\-=.~/?]{4,}+")
_NO_PASSWORD = re.compile(r"(?:跳過|不用(?:輸入)?|略過|免)$")
_SSH_IDENTITY_COMMAND = re.compile(r"ssh\s+-i\s+(?:~/|/)[^\s]+\s+([a-z_][a-z0-9_\-]*@[a-z0-9.\-]+)", re.I)
# 短片語可當作密碼；較長的引號內容仍逐段辨識憑證，不因整篇文字的長度判定。
_QUOTED_PHRASE_LIMIT = 400
_MASKED_PUBLIC = re.compile(r"(?:sk-(?:ant-|proj-)?|gh[pousr]_|github_pat_|xox[abposr]-|hf_)"
                            r"[*•xX….]{4,}+(?![A-Za-z0-9_*•.…\-])")

_FILEISH = re.compile(r"(?i)(?:ed25519|id_rsa|id_ecdsa|\.(?:pem|key|pub|json|env|txt|md|py|ps1|yml|yaml|conf)$)")
_ENVNAME = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
_USAGE = re.compile(r"(?i)\d+(?:[.,]\d+)?(?:[kmg](?:/\w+)?|/\w+)")
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}(?::\d{2}){0,2})?")
_SNAKE = re.compile(r"[a-z]+(?:_[a-z]+)+")
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_ENV_READ = re.compile(r"(?:process\.env\.|\$)[A-Za-z_][A-Za-z0-9_]*")
_NAME = re.compile(r"(?:[a-z][a-z0-9]*-[0-9]+[a-z]*(?:-[a-z0-9]+)*|[a-z][a-z0-9]*[0-9][a-z0-9]*-[a-z]+)")
_BRANCH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+")
_SHORT_HEX = re.compile(r"[0-9a-fA-F]{7,40}")
_MACHINE_OR_QUARTER = re.compile(r"(?:[A-Z][A-Z0-9]{3,}|[0-9]{4}Q[1-4])")
_TOOLS = {"1password", "keepass", "keepassxc", "keepass2", "bitwarden", "vaultwarden", "lastpass", "sha1", "sha256",
          "sha384", "sha512", "md5", "argon2", "argon2id", "argon2i", "bcrypt", "scrypt", "pbkdf2", "oauth", "oauth2",
          "rsa2048", "rsa4096", "aes128", "aes256", "hmac", "totp", "webauthn", "passkey", "yubikey"}


def _looks_secret(v: str, strong: bool = False, key: str = "") -> bool:
    """沒有賦值符號：值要同時有英文字母與數字，或夠長（16 字以上）才算。
    有賦值符號（strong）：另外也算純數字 PIN（密碼類鍵名、4 碼以上），以及帶符號或中間有大寫的純字母（8 字以上）。"""
    v = v.rstrip(".,;)?")
    if len(v) < 4:
        return False
    if _MASKED_PUBLIC.fullmatch(v):
        return False
    low = v.lower()
    # 變數讀取可放行；有賦值時，UUID 和一般名稱仍可能是憑證。
    if _ENV_READ.fullmatch(v):
        return False
    if not strong and (_UUID.fullmatch(v) or _NAME.fullmatch(v) or _SHORT_HEX.fullmatch(v) or _BRANCH.fullmatch(v)
                       or _MACHINE_OR_QUARTER.fullmatch(v)):
        return False
    if strong and v.isdigit() and _PASSWORD_KEYS.search(key):
        return True
    # 路徑、鑰匙檔名、環境變數名字、用量、時間、工具名、蛇形名字、重複字元都不算值
    if (v[0] in "/~." or _FILEISH.search(v) or _ENVNAME.fullmatch(v) or _USAGE.fullmatch(v) or _ISO.fullmatch(v)
            or low in _TOOLS or _SNAKE.fullmatch(v) or (not v[0].isalnum() and len(set(v)) == 1)):
        return False
    if len(v) >= 16:
        return True
    has_d = any(c.isdigit() for c in v)
    has_a = any(c.isalpha() for c in v)
    if len(v) >= 6 and has_d and has_a:
        return True
    if not strong:
        return False
    if re.fullmatch(r"[\u4e00-\u9fff]{4,}", v):
        return True
    if v.isdigit():
        return bool(_PASSWORD_KEYS.search(key)) and len(v) >= 4
    if has_a and not has_d and len(v) >= 8:
        has_sym = any(c in "!@#$%^&*+=?~" for c in v)
        inner_upper = any(c.isupper() for c in v[1:]) and any(c.islower() for c in v)
        return has_sym or inner_upper
    return False


def _quote_positions(text):
    # 每次 find 各自建立；同一行反引號的奇偶次數用二分搜尋，不反覆重掃前文。
    return ([m.start() for m in re.finditer("`", text)],
            [-1] + [m.start() for m in re.finditer("\n", text)])


def _chinese_hit(m, positions=None, plain_without_han=None) -> bool:
    k = m.group("k")
    if _NONSECRET_SUFFIX.search(k) or _ZH_DESC.search(m.groupdict().get("g") or ""):
        return False
    text, start = m.string, m.start("v")
    quote = m.group("q") or ""
    password = bool(_PASSWORD_KEYS.search(k))
    if quote:
        if quote == "`":
            ticks, lines = positions if positions is not None else _quote_positions(text)
            qpos = m.start("q")
            line_start = lines[bisect_left(lines, qpos) - 1] + 1
            if (bisect_left(ticks, qpos) - bisect_left(ticks, line_start)) % 2:
                return False  # markdown 行內程式碼的收尾
        end = _QUOTED.match(text, start).end()
        if text[end:end + 1] != _CLOSING[quote[-1]]:
            return False
        if quote.startswith("\\"):
            if end == start or text[end - 1] != "\\":
                return False
            end -= 1
        value = text[start:end]
        if re.search(r"\\[nr]", value):
            return False
    else:
        # 其他不帶引號的值已用 _VAL 查過。這裡只補等號後的中文密碼。
        if not password or m.group("sep").strip()[-1:] not in ("=", "＝"):
            return False
        if plain_without_han is not None and plain_without_han[0] <= start < plain_without_han[1]:
            return False
        value_match = _UNQUOTED.match(text, start)
        if value_match is None:
            return False
        end = value_match.end()
        if not _HAN.search(text, start, end):
            # 同一段可能含很多鍵名；後面的匹配可直接沿用這段沒有中文字的結果。
            if plain_without_han is not None:
                plain_without_han[:] = start, end
            return False
        return end - start >= 4 and not _PLACEHOLDER.fullmatch(value_match.group())
    if _PLACEHOLDER.fullmatch(value.strip()):
        return False
    if not _HAN.search(value):
        if quote.endswith("`") and any(ch.isspace() for ch in value):
            no_password = _NO_PASSWORD.search(text[max(0, m.start("k") - 8):m.start("k")])
            value = value.strip()
            if not password or no_password:
                # 說明不用密碼的指令仍逐段查憑證，SSH 的帳號與主機是連線目標。
                ssh = _SSH_IDENTITY_COMMAND.fullmatch(value) if no_password else None
                return any(_looks_secret(part.group(), False, k) for part in _ASCII_VALUE.finditer(value)
                           if not ssh or part.span() != ssh.span(1))
        # 成對引號裡的英文片語沿用既有英數判法，不套中文的四字門檻。
        if _ASCII_VALUE.fullmatch(value):
            return _looks_secret(value, True, k)
        if password and any(ch.isspace() for ch in value):
            if len(value) <= _QUOTED_PHRASE_LIMIT:
                return _looks_secret(value, True, k)
            return any(_looks_secret(part.group(), False, k) for part in _ASCII_VALUE.finditer(value))
        return False
    if password and len(value) <= _QUOTED_PHRASE_LIMIT:
        if len(re.sub(r"\s", "", value)) >= 4:
            return True
    # token／金鑰的中文說明不當密碼，但完整引號裡真正像憑證的英數段仍要擋。
    return any(_looks_secret(part.group(), False, k) for part in _ASCII_VALUE.finditer(value))


# 沒加引號、長得像程式碼的值：呼叫（getToken()）或屬性存取（req.body.password），講的是程式不是值
_CODE_VALUE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*(?:\(.*|\.[A-Za-z_$][A-Za-z0-9_$]*)")


_PLAIN_DIGIT_SEG = re.compile(r"[a-z_$][a-z0-9_$]*|[A-Z_$][A-Z0-9_$]*")


def _code_path(path: str) -> bool:
    """a.b.c 每段都像程式名字：沒有數字的任何寫法（getToken），或帶數字但全小寫／全大寫（v2、sha256、S3）；
    而且至少一段沒有數字（a1b2.c3d4 這種每段都夾數字的不算）。"""
    segs = [x for x in path.split(".") if x]
    if not segs:
        return False
    ok = all(not any(c.isdigit() for c in x) or _PLAIN_DIGIT_SEG.fullmatch(x) for x in segs)
    return ok and any(not any(c.isdigit() for c in x) for x in segs)


def _en_hit(m) -> bool:
    k = m.group("k")
    if _NONSECRET_SUFFIX.search(k):
        return False
    value = _HAN.split(m.group("v"), maxsplit=1)[0]
    if not m.group("q"):
        # 函式呼叫（getToken()）或屬性存取（config.v2.token）算程式碼；名字要像程式裡的名字才算，
        # Kx9.mQ2zLpR、ya29.a0AfH…、Hunter2024x() 這類照查
        v = value.rstrip(".,;?")
        if _CODE_VALUE.fullmatch(v) and ("(" in v or "." in v) and _code_path(v.split("(", 1)[0]):
            return False
        if m.group("sep").strip().lower() in ("is", "was"):  # 「the token was refreshed」這類敘述，沒引號就只認明顯的憑證
            return _looks_secret(value, False, k)
    return _looks_secret(value, True, k)


_URL_PLACEHOLDER = re.compile(r"(?:<[^>]*>|\$\{[^}]*\}|\$[A-Za-z_][A-Za-z0-9_]*|\*+|x+|X+|\.{3}|…)")


def _url_hit(m) -> bool:
    return not _URL_PLACEHOLDER.fullmatch(m.group("v"))


def _zh_hit(m) -> bool:
    if _ZH_DESC.search(m.group("g") or ""):
        return False
    # 「是／在這」等直接交付值的說法等同賦值，既有帶標籤的十六進位金鑰仍要擋。
    strong = bool(m.group("sep")) or bool(m.group("q")) or (m.group("g") or "").strip() in ("是", "為", "在這", "一律用")
    value = m.group("v")
    value = _HAN.split(value, maxsplit=1)[0]
    return _looks_secret(value, strong, m.group("k"))


# (標籤, 正規式, 值的檢查：None＝不檢查)
RULES = [
    ("私鑰區塊", re.compile(r"-----BEGIN [A-Z0-9 ]{0,64}PRIVATE KEY(?: BLOCK)?-----"), None),
    ("OpenAI／Anthropic 類金鑰", re.compile(r"(?<![A-Za-z0-9])sk-(?:ant-|proj-)?[A-Za-z0-9_\-]{16,400}"), None),
    ("GitHub 權杖", re.compile(r"(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{20,400}|github_pat_[A-Za-z0-9_]{20,400})"), None),
    ("Google 金鑰", re.compile(r"(?<![A-Za-z0-9])AIza[A-Za-z0-9_\-]{30,400}"), None),
    ("AWS 金鑰", re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])"), None),
    ("Slack 權杖", re.compile(r"(?<![A-Za-z0-9])xox[abposr]-[A-Za-z0-9-]{10,400}"), None),
    ("Slack 網址鉤子", re.compile(r"hooks\.slack\.com/services/T[A-Za-z0-9]{6,}/B[A-Za-z0-9]{6,}/[A-Za-z0-9]{12,}"), None),
    ("Hugging Face 權杖", re.compile(r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{30,400}"), None),
    ("Stripe 金鑰", re.compile(r"(?<![A-Za-z0-9])(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,400}"), None),
    ("GitLab 權杖", re.compile(r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_\-]{20,400}"), None),
    ("Slack 權杖", re.compile(r"(?<![A-Za-z0-9])xapp-[0-9]-[A-Za-z0-9-]{20,400}"), None),
    ("Google 金鑰", re.compile(r"(?<![A-Za-z0-9])(?:GOCSPX-[A-Za-z0-9_\-]{20,400}|ya29\.[A-Za-z0-9_\-]{20,400})"), None),
    ("SendGrid 金鑰", re.compile(r"(?<![A-Za-z0-9])SG\.[A-Za-z0-9_\-]{16,64}\.[A-Za-z0-9_\-]{16,128}"), None),
    ("PyPI 權杖", re.compile(r"(?<![A-Za-z0-9])pypi-[A-Za-z0-9_\-]{50,400}"), None),
    ("Docker Hub 權杖", re.compile(r"(?<![A-Za-z0-9])dckr_pat_[A-Za-z0-9_\-]{20,400}"), None),
    ("Tailscale 金鑰", re.compile(r"(?<![A-Za-z0-9])tskey-[a-z]{2,20}-[A-Za-z0-9\-]{16,400}"), None),
    ("DigitalOcean 權杖", re.compile(r"(?<![A-Za-z0-9])do[opr]_v1_[a-f0-9]{40,128}"), None),
    ("AI 服務金鑰", re.compile(r"(?<![A-Za-z0-9])(?:xai-|gsk_)[A-Za-z0-9]{40,400}"), None),
    ("Webhook 密鑰", re.compile(r"(?<![A-Za-z0-9])whsec_[A-Za-z0-9+/=]{24,400}"), None),
    ("age 私鑰", re.compile(r"(?i)AGE-SECRET-KEY-1[A-Z0-9]{40,}"), None),
    ("Discord 網址鉤子", re.compile(r"(?i)discord(?:app)?\.com/api/(?:v[0-9]{1,2}/)?webhooks/[0-9]{15,22}/[A-Za-z0-9_\-]{40,}"), None),
    ("私鑰區塊", re.compile(r"PuTTY-User-Key-File-[0-9]{1,2}:"), None),
    ("npm 權杖", re.compile(r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{36}(?![A-Za-z0-9])"), None),
    ("Telegram 機器人權杖", re.compile(r"(?<![0-9])[0-9]{8,10}:AA[A-Za-z0-9_\-]{30,40}"), None),
    ("AWS 金鑰", re.compile(r"(?i)aws[^\n]{0,40}?(?<![A-Za-z0-9/+])(?=[A-Za-z0-9/+]{0,39}[0-9/+])(?=[A-Za-z0-9/+]{0,39}[A-Z])[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+=])"), None),
    ("命令列密碼", re.compile(r"(?i)(?:\b(?:mysql|mysqldump|mariadb)\b[^\n]{0,80}?\s-p(?P<v>[^\s'\"]{4,128})"
                          r"|\bsshpass\s{1,8}-p\s{0,8}['\"]?(?P<w>[^\s'\"]{4,128}))"), None),
    ("Basic 帳密", re.compile(r"(?i)authorization\s{0,8}[:=]\s{0,8}basic\s{1,8}[A-Za-z0-9+/]{8,400}={0,2}"), None),
    # JWT 區段可超過 400 字；字元邊界禁止在同一區段中重起，保留到上傳的 8MiB 上限。
    ("JWT", re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,8388608}\.eyJ[A-Za-z0-9_-]{8,8388608}\.[A-Za-z0-9_-]{8,8388608}"), None),
    ("Bearer 權杖", re.compile(r"(?i)(?<![A-Za-z])bearer\s{1,8388608}+(?P<v>[A-Za-z0-9._~+/\-]{20,400})"), None),
    # scheme 只從字首或非英數後開始、長度有上限，避免長英數文字一路重掃
    ("網址帶帳密", re.compile(r"(?<![A-Za-z0-9+.\-])[A-Za-z][A-Za-z0-9+.\-]{0,15}://[^\s:/@]{0,64}:(?P<v>[^\s@/]{2,128})@[^\s]"), _url_hit),
    ("PVE API 權杖", re.compile(r"@(?:pam|pve)![A-Za-z0-9_\-]{1,64}\s{0,8388608}+[=:]\s{0,8388608}+[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"), None),
    # 英文鍵名＋賦值符號，例如 password=…、"api_key": "…"、APP_TOKEN_DEMO=…、the password is …
    ("密碼／金鑰賦值", re.compile(r"(?i)(?P<k>" + _EN_KEY + r"[A-Za-z0-9_\-]{0,32})\\?[\"'`]?\s{0,8388608}+" + _SEP + r"\s{0,8388608}+" + _VAL), _en_hit),
    # 中文鍵名，中間隔 0–6 個中文字、空白或短括號註記，可有賦值符號與條列符號，例如「密碼一律用 xxx」「密碼（新）：xxx」
    ("中文寫的密碼／金鑰", re.compile(r"(?P<k>" + _ZH_KEY + r")(?P<g>(?:[\u4e00-\u9fff \t]|（[^）\n]{0,6}）|\([^)\n]{0,6}\)){0,6})"
                                   r"(?:" + _SEP + r")?\s{0,8388608}+(?:[-*•]\s{1,8388608}+)?" + _VAL), _zh_hit),
    ("密碼／金鑰賦值", re.compile(_EN_ASSIGN + _VALUE_START), _chinese_hit),
    ("中文寫的密碼／金鑰", re.compile(_ZH_ASSIGN + _VALUE_START), _chinese_hit),
]

LABELS = list(dict.fromkeys(r[0] for r in RULES))


_IGNORABLE = frozenset([0x034F, 0x115F, 0x1160, 0x3164, 0xFFA0]) | frozenset(range(0xFE00, 0xFE10)) \
    | frozenset(range(0xE0100, 0xE01F0))


def _invisible(ch: str) -> bool:
    """看不見、夾在字中間會讓規則對不上的字元：格式字元、控制字元（保留 tab 與換行）、變體選擇符、韓文填充字。"""
    cat = unicodedata.category(ch)
    if cat == "Cf" or ord(ch) in _IGNORABLE:
        return True
    return cat == "Cc" and ch not in "\t\n\r"


class AsPattern:
    """讓只會用 (標籤, 正規式) 清單的舊模組（人格、教訓、技能、經歷）也能套這套規則：.search(text) 有命中就回真。"""
    def search(self, text):
        return bool(find(text if isinstance(text, str) else str(text or "")))


def find(text: str) -> list:
    """回傳命中的標籤（不含值），沒命中回空清單。"""
    if not text:
        return []
    # 全形、相容字元先轉成一般字元，零寬字元等看不見的格式字元拿掉，避免夾一個字就繞過
    text = "".join(ch for ch in unicodedata.normalize("NFKC", text) if not _invisible(ch))
    hits = []
    positions = _quote_positions(text)
    plain_without_han = [0, 0]
    for label, rx, ok in RULES:
        if label in hits:
            continue
        for m in rx.finditer(text):
            masked = _MASKED_PUBLIC.match(text, m.start())
            if masked and masked.end() >= m.end():
                continue  # 公開前綴後只有遮罩；也排除直接金鑰規則認到的一截 x／X。
            if ok and not (ok(m, positions, plain_without_han) if ok is _chinese_hit else ok(m)):
                continue
            hits.append(label)
            break
    return hits


def check(text: str, field: str) -> None:
    """field 只能由呼叫端傳入固定欄位名稱。"""
    hits = find(text if isinstance(text, str) else str(text or ""))
    if hits:
        raise ValueError(f"{field}疑似含密碼或金鑰（{'、'.join(hits)}），已停止寫入。請移除值，改寫成保管位置。")
