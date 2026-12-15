"""路由表同步：把「開串那台電腦」上的 session-routes.json 推到轉送站那台，讓新開的串也收得到信。

為什麼要有它：路由表是在開串的電腦上長出來的（開新串就多一列），轉送站讀的是另一台上的副本。
副本沒人更新，新串就收不到信（2026-12-14 手動同步時，副本 112 串、本機已經 211 串）。

給排程每 10 分鐘叫一次 `python routes_sync.py`：
  - 兩邊內容一樣：只把遠端檔案的時間碰一下（touch），讓轉送站的 ROUTES_STALE_HOURS 警報＝「同步停了」。
  - 不一樣：先檢查本機這份是合法的路由表、筆數沒有突然少一大截，才推上去；推之前把遠端舊檔留一份 .bak-sync-時間（只留最近 KEEP 份）。
  - 本機這份壞掉（結束碼 2）或筆數少太多（結束碼 3）：不推、不碰時間。連續擋下就等於同步停了，轉送站的過期警報會響。
  - 開頭有 BOM（Windows 記事本存的）：拿掉再推，轉送站才讀得進來。
寫入先傳到暫存檔、核對大小，才「原地覆寫」正式檔（同一個 inode，docker 單檔掛載也看得到新內容）；寫完讀回來比對指紋。
備份檔名用 UTC 時間，排程機換時區、夏令時間都不會排錯。

只用標準函式庫，遠端用系統的 ssh（Windows 10 以上內建 OpenSSH）。遠端要是 Linux／macOS（一般的 sh、cat、cp、mv、rm、touch、ls、wc、sort、tail、tr、find、chmod）。
第一次用之前，請用跑排程的那個帳號手動 ssh 一次、接受主機金鑰（排程用 BatchMode，不會問）。
目的地寫本機路徑（NFS 掛載）的模式只支援 Linux／macOS 排程機。

用法
  python routes_sync.py                 同步一次（給排程用）
  python routes_sync.py --dry-run       只比對、說會做什麼，不寫
  python routes_sync.py --restore       把遠端換回最近一份 .bak-sync（先停排程，不然下一輪又推回本機這份）
  python routes_sync.py --restore --pick 3   換回倒數第 3 份；--list 列出遠端有哪些備份
  python routes_sync.py --force         筆數少太多也照推（確定是故意刪的才用）

環境變數（也可用參數）
  RT_ROUTES_SRC      本機路由表（必填）                         --src
  RT_ROUTES_DEST     目的地：user@host:/路徑（ssh）或本機路徑（NFS 掛載、同一台）  --dest
  RT_ROUTES_SSH_KEY  ssh 私鑰路徑（不填用 ssh 預設）            --ssh-key
  RT_ROUTES_SSH_PORT ssh 連接埠（不填 22）                      --ssh-port
  RT_ROUTES_KEEP     遠端留幾份備份，預設 20（每 10 分鐘有變才多一份）                    --keep
  RT_ROUTES_MIN_RATIO  本機筆數少於遠端的幾成就擋下，預設 0.8；0 = 不擋  --min-ratio

結束碼：0 成功（或沒變）、2 設定錯／本機檔壞、3 安全檢查擋下、4 遠端出錯（含遠端路徑是資料夾）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import secrets
import shlex
import subprocess
import sys
import time
from pathlib import Path

VERSION = "0.1.0"
BOM = b"\xef\xbb\xbf"
BEGIN, END = b"\n@@RTSYNC-BEGIN@@\n", b"\n@@RTSYNC-END@@\n"  # 遠端登入時 .bashrc／motd 印的字不會混進檔案內容
SSH_TIMEOUT = 60


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def count_routes(raw: bytes) -> int:
    """跟轉送站 load_routes 同一套算法：底線開頭的鍵跳過，值要是有 label 的物件。不是合法路由表就丟 ValueError。"""
    try:
        data = json.loads(raw.decode("utf-8"))  # 跟轉送站一樣用嚴格 utf-8；BOM 由 sync() 先拿掉
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError(f"不是合法的 JSON：{e}") from None
    if not isinstance(data, dict):
        raise ValueError("最外層不是物件 {...}")
    return sum(1 for k, v in data.items() if not k.startswith("_") and isinstance(v, dict) and v.get("label"))


def md5(raw: bytes) -> str:
    return hashlib.md5(raw).hexdigest()


class Target:
    """目的地：有冒號（而且不是 Windows 磁碟代號 C:\\）就走 ssh，否則當本機路徑（給 NFS 掛載或同一台用）。"""

    def __init__(self, dest: str, key: str = "", port: str = ""):
        self.ssh = None
        self.path = dest
        if ":" in dest and not (len(dest) > 1 and dest[1] == ":" and dest[0].isalpha()):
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

    def sh(self, script: str, data: bytes | None = None) -> subprocess.CompletedProcess:
        # 遠端帳號的登入 shell 可能是 fish/csh：一律包成 sh -c '…'
        cmd = self.ssh + ["sh -c " + shlex.quote(script)] if self.ssh else ["sh", "-c", script]
        return subprocess.run(cmd, input=data, capture_output=True, timeout=SSH_TIMEOUT)

    # 遠端腳本：路徑一律 shlex.quote；備份檔名只有我們給的時間戳
    def _cat(self, qpath: str) -> str:
        """印出檔案內容，前後夾標記。"""
        return f"printf '\\n@@RTSYNC-BEGIN@@\\n'; cat -- {qpath}; printf '\\n@@RTSYNC-END@@\\n'"

    @staticmethod
    def _between(out: bytes) -> bytes:
        i, j = out.find(BEGIN), out.rfind(END)
        if i < 0 or j < i:
            raise RuntimeError("遠端輸出沒有完整的開始／結束標記（可能中途斷線）")
        return out[i + len(BEGIN):j]

    def read(self) -> bytes | None:
        p = shlex.quote(self.path)
        r = self.sh(f"if [ -e {p} ] && [ ! -f {p} ]; then exit 13; fi; "
                    f"if [ -f {p} ]; then {self._cat(p)}; else exit 10; fi")
        if r.returncode == 10:
            return None
        if r.returncode == 13:
            raise RuntimeError(f"遠端 {self.path} 存在但不是一般檔案（docker 單檔掛載的來源不存在時會建成資料夾），請先處理")
        if r.returncode != 0:
            raise RuntimeError(f"讀遠端失敗（{r.returncode}）：{r.stderr.decode(errors='replace').strip()[:300]}")
        return self._between(r.stdout)

    def touch(self) -> None:
        p = shlex.quote(self.path)
        r = self.sh(f"touch -c -- {p}")
        if r.returncode != 0:
            raise RuntimeError(f"touch 失敗：{r.stderr.decode(errors='replace').strip()[:300]}")

    @staticmethod
    def _stamp() -> str:
        return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(3)

    def write(self, raw: bytes, keep: int, kind: str = "bak-sync") -> None:
        """先傳到暫存檔、核對大小，再把正式檔另存 .<kind>-時間、原地覆寫。"""
        p = shlex.quote(self.path)
        stamp = self._stamp()
        bak = shlex.quote(f"{self.path}.{kind}-{stamp}")
        tmp = shlex.quote(f"{self.path}.tmp-sync-{stamp}")
        script = (
            "set -e; umask 077; "
            f"if [ -e {p} ] && [ ! -f {p} ]; then exit 13; fi; "
            f"cat > {tmp}; "
            # 傳到一半斷線時 cat 也會正常結束：大小不對就丟掉暫存檔，正式檔不動
            f'n=$(wc -c < {tmp} | tr -d " "); if [ "$n" != {len(raw)} ]; then rm -f -- {tmp}; exit 12; fi; '
            f"if [ -f {p} ]; then cp -p -- {p} {bak}; cat -- {tmp} > {p}; rm -f -- {tmp}; "
            f"else chmod 644 -- {tmp}; mv -- {tmp} {p}; fi; "
            + self._prune_script(keep)
        )
        r = self.sh(script, raw)
        if r.returncode == 12:
            raise RuntimeError("傳到遠端的大小不對（可能中途斷線），沒有動正式檔")
        if r.returncode == 13:
            raise RuntimeError(f"遠端 {self.path} 存在但不是一般檔案，沒有寫")
        if r.returncode != 0:
            raise RuntimeError(f"寫遠端失敗（{r.returncode}）：{r.stderr.decode(errors='replace').strip()[:300]}")

    def _prune_script(self, keep: int) -> str:
        """只留最近 keep 份 .bak-sync 與 .pre-restore（檔名開頭是 UTC 時間，字典序＝時間序），順便清掉留下來的舊暫存檔。"""
        p = shlex.quote(self.path)
        out = ""
        for kind in ("bak-sync", "pre-restore"):
            out += (f"ls -1 -- {p}.{kind}-* 2>/dev/null | sort -r | tail -n +{int(keep) + 1} | "
                    "while IFS= read -r f; do rm -f -- \"$f\"; done; ")
        out += f"find {shlex.quote(posixpath.dirname(self.path) or '.')} -maxdepth 1 -name {shlex.quote(posixpath.basename(self.path) + '.tmp-sync-*')} -mmin +60 -exec rm -f {{}} + 2>/dev/null || true"
        return out

    def backups(self) -> list[str]:
        """遠端的 .bak-sync，新的在前。"""
        p = shlex.quote(self.path)
        r = self.sh(f"printf '\\n@@RTSYNC-BEGIN@@\\n'; ls -1 -- {p}.bak-sync-* 2>/dev/null | sort -r; "
                    "printf '\\n@@RTSYNC-END@@\\n'")
        if r.returncode != 0:
            raise RuntimeError(f"列備份失敗：{r.stderr.decode(errors='replace').strip()[:300]}")
        pre = self.path + ".bak-sync-"
        return [ln for ln in self._between(r.stdout).decode(errors="replace").splitlines() if ln.startswith(pre)]

    def read_file(self, path: str) -> bytes:
        r = self.sh(self._cat(shlex.quote(path)))
        if r.returncode != 0:
            raise RuntimeError(f"讀 {path} 失敗：{r.stderr.decode(errors='replace').strip()[:300]}")
        return self._between(r.stdout)

    def last_good_count(self, limit: int = 30) -> int | None:
        """最新一份讀得懂的 .bak-sync 有幾串；一份都沒有就回 None。"""
        for b in self.backups()[:limit]:
            try:
                return count_routes(self.read_file(b).removeprefix(BOM))
            except (ValueError, RuntimeError):
                continue
        return None

    def restore(self, pick: int = 1, keep: int = 20) -> str:
        """換回倒數第 pick 份備份：先在本機驗證那份是合法路由表，再把目前那份另存 .pre-restore，原地覆寫。"""
        baks = self.backups()
        if not baks:
            raise RuntimeError("遠端沒有 .bak-sync 備份可以換回")
        if not 1 <= pick <= len(baks):
            raise RuntimeError(f"只有 {len(baks)} 份備份，--pick 要在 1 到 {len(baks)} 之間")
        b = baks[pick - 1]
        raw = self.read_file(b)
        try:
            n = count_routes(raw.removeprefix(BOM))
        except ValueError as e:
            raise RuntimeError(f"{b} 不是合法路由表，不換：{e}") from None
        self.write(raw, keep, kind="pre-restore")
        back = self.read()
        if back is None or md5(back) != md5(raw):
            raise RuntimeError("換回後讀回來指紋對不上，請手動檢查")
        return f"{b}（{n} 串）"


def sync(src: Path, target: Target, keep: int = 20, min_ratio: float = 0.8,
         force: bool = False, dry_run: bool = False) -> int:
    try:
        local = src.read_bytes()
    except OSError as e:
        log(f"讀不到本機路由表 {src}：{e}")
        return 2
    local = local.removeprefix(BOM)  # 轉送站用嚴格 utf-8 讀，有 BOM 會整份讀不進來
    try:
        n_local = count_routes(local)
    except ValueError as e:
        log(f"本機路由表壞了，不推：{e}")
        return 2
    try:
        remote = target.read()
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
        log(f"連不到遠端：{e}")
        return 4
    if remote is not None and md5(remote) == md5(local):
        if dry_run:
            log(f"一樣（{n_local} 串，md5 {md5(local)[:8]}），只會碰一下時間")
            return 0
        try:
            target.touch()
        except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
            log(f"內容一樣但碰時間失敗：{e}")
            return 4
        log(f"一樣（{n_local} 串，md5 {md5(local)[:8]}），已碰時間")
        return 0
    n_remote = 0
    if remote is not None:
        try:
            n_remote = count_routes(remote)
        except ValueError:
            # 遠端那份壞了：蓋過去就是在修它，但筆數檢查改跟最新一份讀得懂的備份比，不能就此放行
            try:
                n_remote = target.last_good_count() or 0
            except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
                log(f"遠端那份壞了、也讀不到備份：{e}")
                return 4
    if min_ratio > 0 and n_remote > 0 and n_local < n_remote * min_ratio and not force:
        log(f"擋下：本機 {n_local} 串比遠端 {n_remote} 串少太多（低於 {min_ratio:.0%}），"
            "可能是本機檔被誤刪。確定是故意的請加 --force。")
        return 3
    what = f"遠端 {n_remote if remote is not None else '沒有檔案'} 串 → 本機 {n_local} 串（md5 {md5(local)[:8]}）"
    if dry_run:
        log(f"會推：{what}")
        return 0
    try:
        target.write(local, keep)
        back = target.read()
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
        log(f"推送失敗：{e}")
        return 4
    if back is None or md5(back) != md5(local):
        log("推完讀回來指紋對不上，請手動檢查（遠端有 .bak-sync 備份可用 --restore 換回）")
        return 4
    log(f"已推：{what}")
    return 0


def main(argv: list[str] | None = None) -> int:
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
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--restore", action="store_true")
    ap.add_argument("--pick", type=int, default=1, help="--restore 換回倒數第幾份，預設 1")
    ap.add_argument("--list", action="store_true", help="列出遠端的備份")
    ap.add_argument("--version", action="version", version=VERSION)
    a = ap.parse_args(argv)
    if not a.dest or (not a.src and not (a.restore or a.list)):
        log("要設 RT_ROUTES_SRC 與 RT_ROUTES_DEST（或 --src、--dest）")
        return 2
    if a.keep < 1 or not (0 <= a.min_ratio <= 1):
        log("--keep 至少 1；--min-ratio 要在 0 到 1 之間")
        return 2
    try:
        target = Target(a.dest, a.ssh_key, a.ssh_port)
    except ValueError as e:
        log(str(e))
        return 2
    if a.list:
        try:
            for i, b in enumerate(target.backups(), 1):
                print(i, b)
        except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
            log(str(e))
            return 4
        return 0
    if a.restore:
        try:
            b = target.restore(a.pick, a.keep)
        except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
            log(str(e))
            return 4
        log(f"已換回 {b}（換之前那份另存 .pre-restore-時間）。記得先停排程，或先修好本機那份。")
        return 0
    return sync(Path(a.src), target, a.keep, a.min_ratio, a.force, a.dry_run)


if __name__ == "__main__":
    sys.exit(main())
