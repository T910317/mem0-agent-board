#!/usr/bin/env python3
"""一個指令跑完全部測試：tests/ 和 server/tests/，每檔各開一個程序（有些測試會改伺服器的全域設定，不能混），幾檔同時跑。

用法：python3 tools/run_all_tests.py [-j 4] [--strict] [檔名片段 ...]      給片段就只跑檔名含它的
需要：pip install -r server/requirements.txt pytest pgserver（pgserver 會起拋棄式的 Postgres；或設 RT_TEST_PG_DSN 指到現成的，每次都要用全新的空庫），以及 ssh-keygen。
七支「新舊版對照」要從 git 歷史拿 v1.0.0 的程式；拿不到（例如淺層複製）就略過並印出來。
環境少東西時有些測試會自己略過，摘要會印出來；--strict（CI 用）把「整檔沒跑到」也算失敗，免得什麼都沒測還亮綠燈。
結束碼：全過 0，有失敗 1。
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server" / "tests"))
from run_all import TWO_DIR  # noqa: E402  要新舊兩份程式的那幾支，名單只寫在那裡

SCRIPT = re.compile(r"^(sys\.exit|raise SystemExit)\(", re.M)
LIMIT_S = 300
NO_PG = re.compile(r"^注意：.*(整個略過|PostgreSQL 測試略過|冒煙測試略過|合約測試略過)", re.M)  # 測試檔起不了 Postgres 時自己印的


def old_server(tmp: str) -> str:
    for f in ("server.py", "experience_store.py"):
        p = subprocess.run(["git", "-C", str(ROOT), "show", f"v1.0.0:server/{f}"], capture_output=True)
        if p.returncode:
            return ""
        Path(tmp, f).write_bytes(p.stdout)
    return tmp


def command(path: Path, old: str) -> list:
    if path.parent.name == "tests" and path.parent.parent.name == "server":
        return [sys.executable, str(path), *([old] if path.stem in TWO_DIR else []), str(ROOT / "server")]
    if SCRIPT.search(path.read_text(encoding="utf-8")):  # 自己印結果、用結束碼回報的腳本，不是 pytest
        return [sys.executable, str(path)]
    return [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(path)]


def not_run(out: str) -> bool:
    """測試檔回報成功，但其實整檔（或整段資料庫測試）沒跑到。"""
    last = (out.strip().splitlines() or [""])[-1]
    return bool(NO_PG.search(out) or ("skipped" in last and "passed" not in last))


def run(path: Path, old: str) -> tuple:
    if path.stem in TWO_DIR and not old:
        return path, None, 0.0, ""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    t0 = time.time()
    with tempfile.TemporaryDirectory(prefix="rt-t-", ignore_cleanup_errors=True) as d:
        try:
            p = subprocess.run(command(path, old), cwd=ROOT, env=dict(env, TMPDIR=d), timeout=LIMIT_S,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
            return path, p.returncode, time.time() - t0, p.stdout
        except subprocess.TimeoutExpired as e:
            out = e.stdout or ""
            return path, 124, time.time() - t0, (out.decode("utf-8", "replace") if isinstance(out, bytes) else out) + f"\n超過 {LIMIT_S} 秒"


def main() -> int:
    ap = argparse.ArgumentParser(description="跑全部測試")
    ap.add_argument("-j", type=int, default=min(4, os.cpu_count() or 1), help="同時跑幾檔")
    ap.add_argument("--strict", action="store_true", help="整檔沒跑到也算失敗（CI 用）")
    ap.add_argument("only", nargs="*", help="只跑檔名含這些片段的")
    a = ap.parse_args()
    files = [p for d in ("tests", "server/tests") for p in (ROOT / d).glob("test_*.py")]
    if a.only:
        files = [p for p in files if any(o in p.name for o in a.only)]
    if not files:
        print("沒有符合的測試檔")
        return 1
    files.sort(key=lambda p: -p.stat().st_size)  # 大的先跑，收尾才不會等一支
    bad, skipped = [], []
    with tempfile.TemporaryDirectory(prefix="rt-old-") as tmp, ThreadPoolExecutor(max(1, a.j)) as ex:
        old = old_server(tmp)
        for path, rc, sec, out in ex.map(lambda p: run(p, old), files):
            name = path.relative_to(ROOT)
            if rc is None:
                skipped.append(name)
                continue
            print(f"{'通過' if rc == 0 else '失敗'}  {name}  ({sec:.1f}s)", flush=True)
            for ln in out.splitlines():
                if ln.startswith("注意：") or re.match(r"\d+ .*skipped", ln):
                    print("      " + ln)
            if not rc and not_run(out):
                skipped.append(name)
            if rc:
                bad.append(name)
                print(out[-6000:], flush=True)
    for n in skipped:
        print(f"沒跑到  {n}（少了 v1.0.0 的程式、Postgres 或 ssh-keygen）")
    print(f"\n{len(files)} 檔：通過 {len(files) - len(bad) - len(skipped)}、失敗 {len(bad)}、沒跑到 {len(skipped)}")
    return 1 if bad or (a.strict and skipped) else 0


if __name__ == "__main__":
    sys.exit(main())
