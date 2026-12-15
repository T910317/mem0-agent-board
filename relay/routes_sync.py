"""路由表同步：把「開串那台電腦」上的 session-routes.json 推到轉送站那台，讓新開的串也收得到信。

為什麼要有它：路由表是在開串的電腦上長出來的（開新串就多一列），轉送站讀的是另一台上的副本。
副本沒人更新，新串就收不到信（2026-12-14 手動同步時，副本 112 串、本機已經 211 串）。

給排程每 10 分鐘叫一次 `python routes_sync.py`：
  - 兩邊內容一樣：只把遠端檔案的時間碰一下（touch），讓轉送站的 ROUTES_STALE_HOURS 警報＝「同步停了」。
  - 不一樣：先檢查本機這份是合法的路由表、筆數沒有突然少一大截（跟遠端、跟今天第一份備份比），才推上去；
    推之前把遠端舊檔留一份 .bak-sync-時間（只留最近 KEEP 份），有改動的日子第一次改動前另留 .bak-daily-日期（留最近 14 份）。
  - 只能有一台開串機在推：兩台都裝會互相蓋掉，過期警報也不會響。
  - 本機這份壞掉（結束碼 2）或筆數少太多（結束碼 3）：不推、不碰時間。連續擋下就等於同步停了，轉送站的過期警報會響。
  - 少 5 串以內不擋（小表偶爾刪幾串不用每次 --force）。故意刪一大批：--force 推一次。
    帶 --force 推成功，今天的 .bak-daily 一律改名成 .bak-preforce-時間（還留著可換回），之後照常同步。
  - 本機是空表、遠端又沒有可對照的檔案和備份：擋下，要 --force。
  - 開頭有 BOM（Windows 記事本存的）：拿掉再推，轉送站才讀得進來。
寫入先傳到暫存檔、核對大小，才「原地覆寫」正式檔（同一個 inode，docker 單檔掛載也看得到新內容）；寫完讀回來比對指紋。
遠端正式檔是符號連結就停；新建的備份檔用「已存在就失敗」的方式建立，不會跟著連結寫；覆寫正式檔前一刻再檢查一次。
剩下的極小空檔（檢查完到覆寫之間被換成連結）擋不掉，遠端資料夾請只給信得過的程式寫。
備份檔名用 UTC 時間，只認得自己產生的檔名格式（時間在未來的也不認）。

只用標準函式庫（Python 3.8 以上），遠端用系統的 ssh（Windows 10 以上內建 OpenSSH）。遠端要是 Linux／macOS 的一般 sh 工具。
第一次用之前，請用跑排程的那個帳號手動 ssh 一次、接受主機金鑰（排程用 BatchMode，不會問；鑰匙不能設密碼）。
目的地寫本機路徑（NFS 掛載）的模式只支援 Linux／macOS 排程機。

用法
  python routes_sync.py                 同步一次（給排程用）
  python routes_sync.py --dry-run       只比對、說會做什麼，不寫
  python routes_sync.py --list          列出遠端所有備份
  python routes_sync.py --restore       把遠端換回最近一份 .bak-sync（先停排程，不然下一輪又推回本機這份）
  python routes_sync.py --restore --pick 3          換回倒數第 3 份 .bak-sync
  python routes_sync.py --restore --from <完整路徑>  換回 --list 列出的任何一份；加 --dry-run 只預覽
                                        （換回後比目前少超過兩成又多於 5 串，要另加 --force）
  python routes_sync.py --force         筆數少太多也照推（確定是故意刪的才用；不略過年齡檢查）
  python routes_sync.py --ignore-age    本機檔太久沒改也照推（換機後第一次之類；筆數檢查照做）

環境變數（也可用參數）
  RT_ROUTES_SRC      本機路由表（必填）                         --src
  RT_ROUTES_DEST     目的地：user@host:/路徑（ssh）或本機路徑（NFS 掛載、同一台）  --dest
  RT_ROUTES_SSH_KEY  ssh 私鑰路徑（不填用 ssh 預設）            --ssh-key
  RT_ROUTES_SSH_PORT ssh 連接埠（不填 22）                      --ssh-port
  RT_ROUTES_KEEP     遠端留幾份 .bak-sync（.pre-restore、.bak-preforce 同），預設 20    --keep
  RT_ROUTES_MIN_RATIO  本機筆數少於基準的幾成就擋下，預設 0.8；0 = 不擋  --min-ratio
  RT_ROUTES_SRC_MAX_AGE_HOURS  本機檔超過幾小時沒改就不再碰遠端時間（讓過期警報響），預設 0 = 不查；範例設 72  --src-max-age-hours

結束碼：0 成功（或沒變）、2 設定錯／本機檔壞、3 安全檢查擋下、4 遠端出錯（含遠端路徑是資料夾、符號連結或不可寫）、5 本機檔太久沒改（不推也不碰時間）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import secrets
import shlex
import subprocess
import sys
import time
from pathlib import Path

VERSION = "0.1.0"
STAMP_RE = r"\d{8}T\d{9}Z-[0-9a-f]{6}"
# 只認自己產生的檔名；別的檔（手動留的、被放進來的怪檔名）列不到、也不會被刪
KINDS = {"bak-sync": STAMP_RE, "bak-daily": r"\d{8}", "bak-preforce": STAMP_RE, "pre-restore": STAMP_RE}
DAILY_KEEP = 14
MIN_DROP = 5  # 少這麼多串以內不擋
BOM = b"\xef\xbb\xbf"
BEGIN, END = b"\n@@RTSYNC-BEGIN@@\n", b"\n@@RTSYNC-END@@\n"  # 遠端登入時 .bashrc／motd 印的字不會混進檔案內容
SSH_TIMEOUT = 60


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def count_routes(raw: bytes) -> int:
    """跟轉送站 load_routes 同一套算法：底線開頭的鍵跳過，值要是有 label 的物件。不是合法路由表就丟 ValueError。
    呼叫的人先用 nobom() 拿掉 BOM（轉送站讀檔也接受 BOM）。"""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError(f"不是合法的 JSON：{e}") from None
    if not isinstance(data, dict):
        raise ValueError("最外層不是物件 {...}")
    # 欄位型別不對的列（projects 寫成字串或數字）轉送站會自己整理成可用的樣子，照樣算一串
    return sum(1 for k, v in data.items() if not k.startswith("_") and isinstance(v, dict) and v.get("label"))


def nobom(raw: bytes) -> bytes:
    """拿掉開頭的 BOM（Windows 記事本存的檔會有）。不用 removeprefix，Python 3.8 也能跑。"""
    return raw[len(BOM):] if raw.startswith(BOM) else raw


def md5(raw: bytes) -> str:
    return hashlib.md5(raw).hexdigest()


class Unreadable(RuntimeError):
    """遠端那份讀不出來（權限、I/O 錯、是連結），跟斷線分開：備份讀不到就跳下一份，不卡整輪。"""


ERRORS = (RuntimeError, subprocess.TimeoutExpired, OSError)


def today() -> str:
    return time.strftime("%Y%m%d", time.gmtime())


class Target:
    """目的地：有冒號（而且不是 Windows 磁碟代號 C:\\）就走 ssh，否則當本機路徑（給 NFS 掛載或同一台用）。"""

    def __init__(self, dest: str, key: str = "", port: str = ""):
        self.ssh = None
        self.path = dest
        drive = os.name == "nt" and len(dest) > 1 and dest[1] == ":" and dest[0].isalpha()  # Windows 的 C:\ 不是主機
        if ":" in dest and not drive:
            host, path = dest.split(":", 1)
            if not host or not path.startswith("/"):
                raise ValueError("RT_ROUTES_DEST 要寫成 user@host:/絕對路徑")
            self.ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
            if key:
                self.ssh += ["-i", key]
            if port:
                self.ssh += ["-p", str(port)]
            self.ssh += ["--", host]
            self.path = path
        else:
            self.path = os.path.abspath(dest).replace(os.sep, "/")  # 本機模式一律用絕對路徑，備份比對才對得上
        self.dir = posixpath.dirname(self.path) or "."
        self.base = posixpath.basename(self.path)

    def command(self, script: str) -> list:
        # 遠端帳號的登入 shell 可能是 fish/csh：一律包成 sh -c '…'
        return self.ssh + ["sh -c " + shlex.quote(script)] if self.ssh else ["sh", "-c", script]

    def sh(self, script: str, data: bytes | None = None) -> subprocess.CompletedProcess:
        # 沒資料要送時不要把終端機的 stdin 轉給遠端（手動跑時會吃掉打的字）
        kw = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
        return subprocess.run(self.command(script), capture_output=True, timeout=SSH_TIMEOUT, **kw)

    @staticmethod
    def _err(r: subprocess.CompletedProcess) -> str:
        return r.stderr.decode(errors="replace").strip()[:300]

    @staticmethod
    def _guard(p: str) -> str:
        """正式檔是符號連結或不是一般檔案就停（13）。"""
        return f"if [ -L {p} ] || {{ [ -e {p} ] && [ ! -f {p} ]; }}; then exit 13; fi; "

    @staticmethod
    def _between(out: bytes) -> bytes:
        i, j = out.find(BEGIN), out.rfind(END)
        if i < 0 or j < i:
            raise RuntimeError("遠端輸出沒有完整的開始／結束標記（可能中途斷線）")
        return out[i + len(BEGIN):j]

    def _check13(self, r: subprocess.CompletedProcess) -> None:
        if r.returncode == 13:
            raise RuntimeError(f"遠端 {self.path} 是符號連結或不是一般檔案（docker 單檔掛載的來源不存在時會建成資料夾），請先處理")

    def read(self) -> bytes | None:
        p = shlex.quote(self.path)
        r = self.sh(self._guard(p) + f"if [ -f {p} ]; then printf '\\n@@RTSYNC-BEGIN@@\\n'; cat -- {p} || exit 11; "
                    f"printf '\\n@@RTSYNC-END@@\\n'; else exit 10; fi")
        if r.returncode == 10:
            return None
        if r.returncode == 11:
            raise RuntimeError(f"遠端 {self.path} 讀不出來（權限或 I/O 錯）：{self._err(r)}")
        self._check13(r)
        if r.returncode != 0:
            raise RuntimeError(f"讀遠端失敗（{r.returncode}）：{self._err(r)}")
        return self._between(r.stdout)

    def touch(self) -> None:
        p = shlex.quote(self.path)
        r = self.sh(self._guard(p) + f"touch -c -- {p}")
        self._check13(r)
        if r.returncode != 0:
            raise RuntimeError(f"touch 失敗：{self._err(r)}")

    @staticmethod
    def _stamp() -> str:
        now = time.time()
        ms = int(now * 1000) % 1000  # 到毫秒，同一秒內的兩份也照時間排；亂數放最後只為了不撞名
        return time.strftime("%Y%m%dT%H%M%S", time.gmtime(now)) + f"{ms:03d}Z-" + secrets.token_hex(3)

    def name(self, kind: str, tag: str) -> str:
        return f"{self.path}.{kind}-{tag}"

    @staticmethod
    def _new(path: str) -> str:
        """新檔名已經存在（含符號連結）就停（14），不跟著連結寫。"""
        q = shlex.quote(path)
        return f"if [ -e {q} ] || [ -L {q} ]; then exit 14; fi; "

    def write(self, raw: bytes, keep: int, kind: str = "bak-sync") -> None:
        """先傳到暫存檔、核對大小，再把正式檔另存 .<kind>-時間、原地覆寫，最後輪替備份。
        備份檔、暫存檔各用自己的亂數名字；新檔一律用 noclobber（已存在、是連結就失敗）建立，不用 cp 寫到可能是連結的地方。"""
        p = shlex.quote(self.path)
        bak, tmp = self.name(kind, self._stamp()), self.name("tmp-sync", self._stamp())
        daily = self.name("bak-daily", today())
        qd, qb, qt = shlex.quote(daily), shlex.quote(bak), shlex.quote(tmp)
        qdt = shlex.quote(self.name("tmp-sync", self._stamp()))
        script = (
            "set -e; umask 077; " + self._guard(p)
            + f"set -C; cat > {qt}; "  # noclobber：暫存檔名被人先放了東西（含連結）就失敗
            # 傳到一半斷線時 cat 也會正常結束：大小不對就丟掉暫存檔，正式檔不動
            + f'n=$(wc -c < {qt} | tr -d " "); if [ "$n" != {len(raw)} ]; then rm -f -- {qt}; exit 12; fi; '
            + self._guard(p)
            # 正式檔本身不可寫：先停，不要每輪白白多一份備份把歷史輪替掉
            + f"if [ -f {p} ] && [ ! -w {p} ]; then rm -f -- {qt}; exit 16; fi; "
            # 每天（UTC）第一次改動前另留 .bak-daily-日期：好的那份不會被頻繁改動輪替掉，也是當天筆數檢查的基準。
            # 先寫到暫存名，完整了才用 ln 掛上正式名（已有就失敗、不跟連結），寫不完整就丟掉
            + f"if [ -f {p} ] && [ ! -e {qd} ] && [ ! -L {qd} ]; then "
            + f"if cat -- {p} > {qdt} 2>/dev/null; then ln -- {qdt} {qd} 2>/dev/null || {{ [ -e {qd} ] || [ -L {qd} ] || mv -- {qdt} {qd}; }} || true; fi; rm -f -- {qdt}; fi; "
            + f"if [ -f {p} ]; then if [ -e {qb} ] || [ -L {qb} ]; then rm -f -- {qt}; exit 14; fi; "
            + f"if ! cat -- {p} > {qb}; then rm -f -- {qb} {qt}; exit 17; fi; "
            + self._guard(p) + f"set +C; cat -- {qt} > {p}; rm -f -- {qt}; "
            + f"else chmod 644 -- {qt}; mv -- {qt} {p}; fi"
        )
        r = self.sh(script, raw)
        if r.returncode == 12:
            raise RuntimeError("傳到遠端的大小不對（可能中途斷線），沒有動正式檔")
        self._check13(r)
        if r.returncode == 14:
            raise RuntimeError("遠端備份檔名已經存在或是連結，沒有動正式檔")
        if r.returncode == 16:
            raise RuntimeError(f"遠端 {self.path} 本身不可寫（要讓同步帳號能寫這個檔），沒有動正式檔")
        if r.returncode == 17:
            raise RuntimeError(f"遠端備份寫不進去（磁碟滿或資料夾沒寫入權？）：{self._err(r)}；沒有動正式檔")
        if r.returncode != 0:
            raise RuntimeError(f"寫遠端失敗（{r.returncode}）：{self._err(r)}")
        try:
            self.prune(keep)
        except ERRORS as e:
            log(f"已寫入，但清舊備份失敗（不影響這次同步）：{e}")

    def _ls(self) -> dict:
        """列出資料夾裡自己產生的檔：{kind: [完整路徑, 新的在前]}。用 NUL 分隔、在 Python 這邊照格式篩，不解析 ls。"""
        d = shlex.quote(self.dir)
        pat = shlex.quote(self.base + ".") + "*"
        r = self.sh(f"cd -- {d} || exit 15; printf '\\n@@RTSYNC-BEGIN@@\\n'; "
                    f"for f in {pat}; do if [ -f \"$f\" ] && [ ! -L \"$f\" ]; then printf '%s\\0' \"$f\"; fi; done; "
                    "printf '\\n@@RTSYNC-END@@\\n'")
        if r.returncode != 0:
            raise RuntimeError(f"列備份失敗（{r.returncode}）：{self._err(r)}")
        names = self._between(r.stdout).decode("utf-8", errors="replace").split("\0")
        out = {k: [] for k in list(KINDS) + ["tmp-sync"]}
        limit = time.strftime("%Y%m%dT%H%M%S", time.gmtime(time.time() + 86400))  # 時間在一天以後的不認（被放進來的、時鐘跳過的）
        for n in names:
            for k, rx in list(KINDS.items()) + [("tmp-sync", STAMP_RE)]:
                m = re.fullmatch(re.escape(f"{self.base}.{k}-") + f"({rx})", n)
                if m:
                    if m.group(1)[:len(limit) if "T" in m.group(1) else 8] > limit[:len(limit) if "T" in m.group(1) else 8]:
                        log(f"略過時間在未來的檔：{n}")
                        continue
                    out[k].append((m.group(1), posixpath.join(self.dir, n)))
        return {k: [p for _, p in sorted(v, reverse=True)] for k, v in out.items()}

    def backups(self, kind: str = "bak-sync") -> list:
        return self._ls()[kind]

    def prune(self, keep: int) -> None:
        """每種備份只留最近幾份；一小時以前留下的暫存檔清掉。只刪符合自己檔名格式的檔。"""
        found = self._ls()
        drop = []
        for k in KINDS:
            drop += found[k][(DAILY_KEEP if k == "bak-daily" else keep):]
        old = time.strftime("%Y%m%dT%H%M%S", time.gmtime(time.time() - 3600))
        drop += [p for p in found["tmp-sync"] if p.rsplit(".tmp-sync-", 1)[1][:15] < old]
        if drop:
            r = self.sh("rm -f -- " + " ".join(shlex.quote(p) for p in drop))
            if r.returncode != 0:
                log(f"清舊備份失敗（不影響這次同步）：{self._err(r)}")

    def read_file(self, path: str) -> bytes:
        q = shlex.quote(path)
        r = self.sh(f"if [ -L {q} ]; then exit 13; fi; printf '\\n@@RTSYNC-BEGIN@@\\n'; cat -- {q} || exit 11; printf '\\n@@RTSYNC-END@@\\n'")
        if r.returncode in (11, 13):
            raise Unreadable(f"讀 {path} 失敗（{r.returncode}）：{self._err(r)}")
        if r.returncode != 0:
            raise RuntimeError(f"讀 {path} 失敗（{r.returncode}）：{self._err(r)}")
        return self._between(r.stdout)

    def count_of(self, path: str) -> int | None:
        """那份有幾串；讀得到但讀不懂回 None。讀不到（斷線、權限）照樣丟出去，不當成「讀不懂」，免得筆數檢查被一次斷線放鬆。"""
        try:
            return count_routes(nobom(self.read_file(path)))
        except ValueError:
            return None
        except Unreadable as e:
            log(f"略過讀不出來的備份：{e}")
            return None

    def last_good_count(self, limit: int = 30) -> int | None:
        """最新一份讀得懂的 .bak-sync 有幾串；一份都沒有就回 None。"""
        for b in self.backups()[:limit]:
            n = self.count_of(b)
            if n is not None:
                return n
        return None

    def seed_daily(self) -> None:
        """今天還沒有讀得懂的每日備份：先清掉讀不懂的那份，再用最新一份讀得懂的 .bak-sync 建（noclobber，不跟連結）。"""
        name = self.name("bak-daily", today())
        q = shlex.quote(name)
        if name in self.backups("bak-daily"):
            try:  # 斷線直接往外丟，這輪不推；讀得到但讀不懂、或讀不出來（權限），才把它挪開（不刪）
                count_routes(nobom(self.read_file(name)))
                return
            except (ValueError, Unreadable):
                try:
                    self.retire_daily()
                except ConnectionError:
                    raise
                except RuntimeError as e:  # 挪不動（例如別的帳號的檔）：不建基準，回去走原本的筆數檢查
                    log(f"今天的每日備份讀不懂又挪不動，這輪不用它當基準：{e}")
                    return
        for b in self.backups()[:30]:
            if self.count_of(b) is not None:
                r = self.sh(f"umask 077; set -C; if [ -L {shlex.quote(b)} ]; then exit 13; fi; cat -- {shlex.quote(b)} > {q}")
                if r.returncode != 0:
                    log(f"用備份建今天的基準失敗（不影響這次同步）：{self._err(r)}")
                return

    def daily_count(self) -> int | None:
        """今天（UTC）的 .bak-daily 有幾串；沒有或讀不懂回 None。"""
        name = self.name("bak-daily", today())
        return self.count_of(name) if name in self.backups("bak-daily") else None

    def retire_daily(self) -> None:
        """--force、--restore 之後：今天的 .bak-daily 改名成 .bak-preforce-時間（還留著、--list 看得到、可 --from 換回），
        不再當今天的基準；下一次改動會用新的狀態重建。"""
        d = self.name("bak-daily", today())
        if d not in self.backups("bak-daily"):
            return
        new = self.name("bak-preforce", self._stamp())
        r = self.sh(self._new(new) + f"mv -- {shlex.quote(d)} {shlex.quote(new)}")
        if r.returncode == 255:
            raise ConnectionError(f"連不上遠端：{self._err(r)}")
        if r.returncode != 0:
            raise RuntimeError(f"今天的每日備份改名失敗，下一輪可能還會擋下：{self._err(r)}")

    def restore(self, pick: int = 1, keep: int = 20, name: str = "", dry_run: bool = False,
                force: bool = False, min_ratio: float = 0.8) -> tuple:
        """換回倒數第 pick 份 .bak-sync，或指定檔名（--list 列得到的任何一份）。
        先在本機驗證那份是合法路由表，再走跟推送一樣的暫存檔核對、把目前那份另存 .pre-restore、原地覆寫、讀回比對。"""
        if name:
            found = self._ls()
            every = [b for k in KINDS for b in found[k]]
            if name not in every:
                raise RuntimeError(f"遠端沒有 {name}（用 --list 看有哪些，要寫完整路徑）")
            b = name
        else:
            baks = self.backups()
            if not baks:
                raise RuntimeError("遠端沒有 .bak-sync 備份可以換回（--list 看看其他種類，用 --from 指定）")
            if not 1 <= pick <= len(baks):
                raise RuntimeError(f"只有 {len(baks)} 份 .bak-sync，--pick 要在 1 到 {len(baks)} 之間")
            b = baks[pick - 1]
        raw = nobom(self.read_file(b))
        try:
            n = count_routes(raw)
        except ValueError as e:
            raise RuntimeError(f"{b} 不是合法路由表，不換：{e}") from None
        try:
            cur = self.read()
            n_cur = count_routes(nobom(cur)) if cur is not None else None
        except ValueError:
            n_cur = None
        what = f"目前 {n_cur if n_cur is not None else '?'} 串 → 換回 {b}（{n} 串）"
        if n_cur and n_cur - n > MIN_DROP and n < n_cur * min_ratio and not force:
            raise RuntimeError(f"{what}：少太多，轉送站會丟掉少掉那些串排隊的信。確定請加 --force")
        if dry_run:
            return what, True
        log("提醒：排程還開著的話，10 分鐘內會推回本機那份")
        self.write(raw, keep, kind="pre-restore")
        back = self.read()
        if back is None or md5(back) != md5(raw):
            raise RuntimeError("已寫入，但換回後讀回來指紋對不上，請手動檢查")
        try:
            self.retire_daily()
        except ERRORS as e:
            return f"{what}；但今天的每日備份改名失敗，之後的推送可能被擋：{e}", False
        return what, True


def sync(src: Path, target: Target, keep: int = 20, min_ratio: float = 0.8,
         force: bool = False, dry_run: bool = False, max_age_hours: float = 0, ignore_age: bool = False) -> int:
    """force 只略過筆數檢查；ignore_age 只略過「本機檔太久沒改」。兩道保險分開，免得為了一道關掉另一道。"""
    try:
        local = nobom(src.read_bytes())  # 推上去的一律不帶 BOM
        age_h = (time.time() - src.stat().st_mtime) / 3600
    except OSError as e:
        log(f"讀不到本機路由表 {src}：{e}")
        return 2
    try:
        n_local = count_routes(local)
    except ValueError as e:
        log(f"本機路由表壞了，不推：{e}")
        return 2
    odd = [k for k, v in json.loads(local.decode("utf-8")).items()
           if not k.startswith("_") and isinstance(v, dict) and v.get("label")
           and (not isinstance(v["label"], str) or not isinstance(v.get("projects") or [], list)
                or any(not isinstance(p, str) for p in (v.get("projects") or [] if isinstance(v.get("projects"), list) else [])))]
    if odd:
        log(f"注意：這幾串的 label／projects 型別不對（轉送站會自己整理，但圓桌伺服器可能讀錯），請修本機那份：{', '.join(odd[:10])}")
    try:
        remote = target.read()
    except ERRORS as e:
        log(f"連不到遠端：{e}")
        return 4
    n_remote = None
    if remote is not None:
        try:
            n_remote = count_routes(nobom(remote))  # 轉送站接受 BOM，帶 BOM 的遠端檔不是壞檔
        except ValueError:
            n_remote = None
    same = remote is not None and md5(remote) == md5(local)  # 原始位元組比：遠端帶 BOM 就推一份不帶的
    shown = "沒有檔案" if remote is None else (f"{n_remote} 串" if n_remote is not None else "壞檔")
    if max_age_hours and age_h > max_age_hours and not ignore_age:
        # 不管內容一不一樣都停：一樣時不碰時間（讓過期警報響），不一樣時不推（舊機忘了拆、指錯檔時不會把舊表蓋上去）
        if same:
            hint = "內容跟遠端一樣；真的這麼久沒開新串，就開一個新串或把 RT_ROUTES_SRC_MAX_AGE_HOURS 調大"
        else:
            hint = (f"內容跟遠端不一樣（遠端 {shown}、本機 {n_local} 串），可能指錯檔或舊機忘了拆；"
                    "確定這份才是對的，再用 --ignore-age 推一次（筆數檢查照做）")
        log(f"本機路由表 {age_h:.1f} 小時沒改（超過 {max_age_hours:g}），不推、不碰時間（讓過期警報響）。{hint}")
        return 5
    if same:
        msg = f"一樣（{n_local} 串，md5 {md5(local)[:8]}，本機檔 {age_h:.1f} 小時前改過）"
        if dry_run:
            log(msg + "，只會碰一下時間")
            return 0
        try:
            target.touch()
            if force:
                target.retire_daily()  # 明講接受目前這份：今天的基準換掉（也能補救上次推完改名失敗）
        except ERRORS as e:
            log(f"內容一樣但碰時間／改名失敗：{e}")
            return 4
        log(msg + "，已碰時間" + ("（--force，今天的每日備份已改名）" if force else ""))
        return 0
    # 筆數基準：遠端那份；它不見或讀不懂，改用最新一份讀得懂的 .bak-sync；
    # 再跟今天的 .bak-daily 取大的，一天內每輪少一點、累積少超過兩成也會擋下
    try:
        base = n_remote if n_remote is not None else (target.last_good_count() or 0)
        daily = target.daily_count()
        if n_remote is None and daily is None and not dry_run:
            # 遠端那份壞了要修：今天的每日備份別拿壞檔做，改用最新一份讀得懂的備份當今天的基準
            target.seed_daily()
            daily = target.daily_count()
        base = max(base, daily or 0)
    except ERRORS as e:
        if not force:
            log(f"讀不到遠端備份，無法做筆數檢查：{e}")
            return 4
        log(f"讀不到遠端備份（--force 照推，不做筆數檢查）：{e}")
        base, daily = 0, None
    blocked = min_ratio > 0 and base - n_local > MIN_DROP and n_local < base * min_ratio
    if n_local == 0 and base == 0 and n_remote is None and not force:
        log(f"擋下：本機是空表，遠端{shown}也沒有備份可以對照；推上去轉送站會把排隊的信全部丟掉。確定請加 --force。")
        return 3
    if blocked and not force:
        log(f"擋下：本機 {n_local} 串比基準 {base} 串（遠端／今天第一份備份取大的）少太多（低於 {min_ratio:.0%}），"
            "可能是本機檔被誤刪。確定是故意的請加 --force。")
        return 3
    what = f"遠端 {shown} → 本機 {n_local} 串（md5 {md5(local)[:8]}）"
    if dry_run:
        log(f"會推：{what}；本機檔 {age_h:.1f} 小時前改過")
        return 0
    try:
        target.write(local, keep)
    except ERRORS as e:
        log(f"推送失敗：{e}")
        return 4
    note = ""
    if force:
        try:
            target.retire_daily()  # --force 已寫入：今天的基準一律換成新內容，下一輪不會再擋
        except ERRORS as e:
            note = f"；但今天的每日備份改名失敗，下一次改動可能又被擋：{e}"
    try:
        back = target.read()
    except ERRORS as e:
        log(f"已寫入，但讀回來驗證失敗：{e}（下一輪會再比對）{note}")
        return 4
    if back is None or md5(back) != md5(local):
        log(f"推完讀回來指紋對不上，請手動檢查（遠端有 .bak-sync 備份可用 --restore 換回）{note}")
        return 4
    log(f"已推：{what}" + ("（--force，今天的每日備份已改名成 .bak-preforce）" if force else "") + note)
    return 4 if note else 0


def main(argv: list | None = None) -> int:
    env = os.environ
    for f in (sys.stdout, sys.stderr):  # Windows 排程導到檔案時是 ANSI 編碼，中文會讓程式中斷
        try:
            f.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="把本機 session-routes.json 推到轉送站那台")
    ap.add_argument("--src", default=env.get("RT_ROUTES_SRC", ""))
    ap.add_argument("--dest", default=env.get("RT_ROUTES_DEST", ""))
    ap.add_argument("--ssh-key", default=env.get("RT_ROUTES_SSH_KEY", ""))
    ap.add_argument("--ssh-port", default=env.get("RT_ROUTES_SSH_PORT", ""))
    ap.add_argument("--keep", type=int, default=env.get("RT_ROUTES_KEEP") or "20")
    ap.add_argument("--min-ratio", type=float, default=env.get("RT_ROUTES_MIN_RATIO") or "0.8")
    ap.add_argument("--src-max-age-hours", type=float, default=env.get("RT_ROUTES_SRC_MAX_AGE_HOURS") or "0")
    ap.add_argument("--force", action="store_true", help="筆數少太多也照推（不略過年齡檢查）")
    ap.add_argument("--ignore-age", action="store_true", help="本機檔太久沒改也照推（筆數檢查照做）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--restore", action="store_true")
    ap.add_argument("--pick", type=int, default=None, help="--restore 換回倒數第幾份 .bak-sync，預設 1")
    ap.add_argument("--from", dest="from_name", default="", help="--restore 換回這一份（--list 列出的完整路徑）")
    ap.add_argument("--list", action="store_true", help="列出遠端的備份")
    ap.add_argument("--version", action="version", version=VERSION)
    a = ap.parse_args(argv)
    if not a.dest or (not a.src and not (a.restore or a.list)):
        log("要設 RT_ROUTES_SRC 與 RT_ROUTES_DEST（或 --src、--dest）")
        return 2
    if a.pick is not None and a.pick < 1:
        log("--pick 要 1 以上")
        return 2
    if (a.pick is not None or a.from_name) and not a.restore:
        log("--pick、--from 只能跟 --restore 一起用（單獨用會變成一般推送）")
        return 2
    if a.pick is not None and a.from_name:
        log("--pick 和 --from 擇一")
        return 2
    if a.keep < 1 or not (0 <= a.min_ratio <= 1) or a.src_max_age_hours < 0:
        log("--keep 至少 1；--min-ratio 要在 0 到 1 之間；--src-max-age-hours 不能是負的")
        return 2
    try:
        target = Target(a.dest, a.ssh_key, a.ssh_port)
    except ValueError as e:
        log(str(e))
        return 2
    if a.list:
        try:
            found = target._ls()
            for k in KINDS:
                for i, b in enumerate(found[k], 1):
                    print(k, i, b)
        except ERRORS as e:
            log(str(e))
            return 4
        return 0
    if a.restore:
        try:
            b, ok = target.restore(a.pick or 1, a.keep, a.from_name, a.dry_run, a.force, a.min_ratio)
        except ERRORS as e:
            log(str(e))
            return 4
        if a.dry_run:
            log(f"預覽：{b}（只是預覽，沒有換）")
            return 0
        log(f"已換回：{b}（換之前那份另存 .pre-restore-時間）。記得先停排程，或先修好本機那份。")
        return 0 if ok else 4
    return sync(Path(a.src), target, a.keep, a.min_ratio, a.force, a.dry_run, a.src_max_age_hours, a.ignore_age)


if __name__ == "__main__":
    sys.exit(main())
