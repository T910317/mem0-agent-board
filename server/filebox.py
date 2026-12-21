"""NAS 檔案櫃：信裡只記「檔案放在 NAS 哪裡」，圓桌自己不收檔、不讀 NAS、不握 NAS 密碼。

位置一律寫成邏輯名稱 filebox:<AI>/<路徑>（例如 filebox:codex/active/週報.pdf）。
換 NAS 或換掛載點時只改 RT_FILEBOX_ROOT／RT_FILEBOX_LINK 兩行設定，信裡的名稱不用動。

這支只做兩件事，都是純字串處理：
- parse()：入口檢查。只收上面那種寫法；擋 ../、絕對路徑、反斜線、控制字元與看不見的方向字元、過長。
  不合格就整封退件（不默默截掉），寄件的 AI 才知道哪裡寫錯。
- link()：照設定把名稱換成「點了開 NAS」的網址。沒設定就不給網址（公告欄只顯示名稱）。
"""
import json
import os
import re
import unicodedata
import urllib.parse

PREFIX = "filebox:"
MAX_FILES = 6
MAX_LEN = 300          # 整個名稱（含 filebox:）最多幾個字
MAX_SEG = 120          # 每一層資料夾或檔名最多幾個字
MAX_RAW = 4000         # 整欄原文上限，先擋超大輸入再拆
OWNER_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
BAD_CHARS = set('\\:*?"<>|%')  # Windows／SMB 不收的字，加上 %（避免 %2e%2e 這類先編碼再解開的花招）


RESERVED = re.compile(r"(con|prn|aux|nul|conin\$|conout\$|com[0-9¹²³]|lpt[0-9¹²³])\s*(\..*)?", re.I)  # Windows／SMB 的保留裝置名


INVISIBLE = set("\u034f\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180e\u2800\u3164\uffa0")  # 不在 C 類、但看不見的字（只會造成看起來一樣的假名稱）


def _bad(seg: str) -> str:
    wide = unicodedata.normalize("NFKC", seg)  # 全形點、全形斜線、除號斜線等「長得像」的字，折回半形再檢查一次
    if seg in (".", "..") or wide.strip() in (".", ".."):
        return "不能用 . 或 .. 跳到別層"
    if any(c in wide for c in "/\u2044\u2215\u2571\u29f8\u29f9\ufe68"):  # 斜線、分數斜線、除號斜線、框線斜線、小反斜線
        return "不能有長得像斜線的字"
    if RESERVED.fullmatch(wide.strip()):
        return "不能用 CON、NUL、COM1 這類系統保留名稱"
    if not seg:
        return "不能有空的一層（例如 // 或結尾多一個 /）"
    if len(seg) > MAX_SEG:
        return f"每一層最多 {MAX_SEG} 個字"
    if seg != seg.strip() or wide != wide.strip() or seg.endswith(".") or wide.endswith("."):
        return "每一層開頭結尾不能是空白，結尾不能是句點"
    if seg.startswith("~"):
        return "不能用 ~ 開頭"
    for c in seg + wide:
        cat = unicodedata.category(c)
        if c in BAD_CHARS:
            return f"不能有 {c!r} 這個字"
        if cat[0] == "C" or cat in ("Zl", "Zp") or c in INVISIBLE or 0xFE00 <= ord(c) <= 0xFE0F or 0xE0100 <= ord(c) <= 0xE01EF:
            return "不能有控制字元或看不見的字元"
    return ""


def parse_one(raw: str) -> str:
    """檢查一個名稱，合格就回傳正規化後的寫法；不合格丟 ValueError（訊息寫清楚哪裡不對）。"""
    name = unicodedata.normalize("NFC", (raw or "").strip())
    shown = name[:60]
    if not name.startswith(PREFIX):
        raise ValueError(f"NAS 位置要寫成 filebox:<AI>/<路徑>，例如 filebox:codex/active/週報.pdf（收到 {shown!r}）")
    if len(name) > MAX_LEN:
        raise ValueError(f"NAS 位置太長（上限 {MAX_LEN} 字）：{shown!r}…")
    owner, *segs = name[len(PREFIX):].split("/")
    if not OWNER_RE.fullmatch(owner) or RESERVED.fullmatch(owner):
        raise ValueError(f"NAS 位置的第一層要是 AI 名稱（小寫英數、- 或 _，40 字內）：{shown!r}")
    for seg in segs:
        why = _bad(seg)
        if why:
            raise ValueError(f"NAS 位置 {shown!r} {why}")
    return name


def parse(raw) -> list:
    """寄信時的 files 欄：一行一個（檔名可以有逗號，所以不拿逗號分隔）。也收 list。回傳去重後的名單。"""
    if isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw]
        if sum(len(x) for x in items) > MAX_RAW:
            raise ValueError("NAS 位置欄太長")
    else:
        raw = raw or ""
        if len(raw) > MAX_RAW:
            raise ValueError("NAS 位置欄太長")
        items = raw.replace("\r", "\n").split("\n")
    out = []
    for item in items:
        if not item.strip():
            continue
        name = parse_one(item)
        if name not in out:
            out.append(name)
    if len(out) > MAX_FILES:
        raise ValueError(f"一封信最多附 {MAX_FILES} 個 NAS 位置")
    return out


def dumps(names: list) -> str:
    return json.dumps(names, ensure_ascii=False, separators=(",", ":")) if names else ""


def loads(stored) -> list:
    """從留言 metadata 讀回名單。讀到怪東西就略過，不讓一筆壞資料弄壞整頁。"""
    if not stored:
        return []
    try:
        data = json.loads(stored)
    except (TypeError, ValueError):
        return []
    out = []
    for x in data if isinstance(data, list) else []:
        try:
            out.append(parse_one(x if isinstance(x, str) else ""))
        except ValueError:
            continue
    return out[:MAX_FILES]


def owner(name: str) -> str:
    return name[len(PREFIX):].split("/", 1)[0]


def link(name: str) -> str:
    """名稱 → 開 NAS 的網址。RT_FILEBOX_LINK 要是 http(s) 開頭、含一個 {path}；沒設或設錯就回空字串。"""
    tpl = (os.environ.get("RT_FILEBOX_LINK") or "").strip()
    if not re.match(r"https?://[^\s\"'<>]+$", tpl) or tpl.count("{path}") != 1:
        return ""
    root = "/" + (os.environ.get("RT_FILEBOX_ROOT") or "圓桌檔案櫃").strip().strip("/")
    path = root + "/" + name[len(PREFIX):]
    return tpl.replace("{path}", urllib.parse.quote(path, safe=""))
