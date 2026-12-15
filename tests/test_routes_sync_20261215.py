"""離線測試（2026-12-15）：路由表同步 relay/routes_sync.py。
本機路徑模式直接跑；ssh 模式用 PATH 裡的假 ssh（把指令交給本機 sh 跑），不連任何機器。
跑法：python -m pytest tests/test_routes_sync_20261215.py"""
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "relay"))
import relay as R  # noqa: E402
import routes_sync as S  # noqa: E402

pytestmark = pytest.mark.skipif(os.name == "nt", reason="遠端腳本要 POSIX sh")
S.log = lambda m: None


def routes(n, extra=None):
    d = {"_說明": "測試"}
    for i in range(n):
        d[f"sid-{i}"] = {"label": f"t{i}", "projects": ["p"]}
    d.update(extra or {})
    return json.dumps(d, ensure_ascii=False).encode()


@pytest.fixture
def env(tmp_path):
    src, dest = tmp_path / "src.json", tmp_path / "remote" / "routes.json"
    dest.parent.mkdir()
    return src, dest


def baks(dest):
    return sorted(dest.parent.glob(dest.name + ".bak-sync-*"))


def test_count_matches_relay_rules():
    raw = routes(3, {"x": {"projects": []}, "y": "str"})
    assert S.count_routes(raw) == 3
    with pytest.raises(ValueError):
        S.count_routes(b"[1,2]")
    with pytest.raises(ValueError):
        S.count_routes(b"{bad")


def test_first_push_creates_file(env):
    src, dest = env
    src.write_bytes(routes(4))
    assert S.sync(src, S.Target(str(dest))) == 0
    assert dest.read_bytes() == src.read_bytes()
    assert baks(dest) == []


def test_same_content_only_touches(env):
    src, dest = env
    src.write_bytes(routes(4))
    dest.write_bytes(routes(4))
    old = time.time() - 3600
    os.utime(dest, (old, old))
    ino = dest.stat().st_ino
    assert S.sync(src, S.Target(str(dest))) == 0
    assert dest.stat().st_mtime > old + 1800
    assert dest.stat().st_ino == ino
    assert baks(dest) == []


def test_change_writes_in_place_with_backup(env):
    src, dest = env
    dest.write_bytes(routes(4))
    ino = dest.stat().st_ino
    src.write_bytes(routes(5))
    assert S.sync(src, S.Target(str(dest))) == 0
    assert dest.read_bytes() == routes(5)
    assert dest.stat().st_ino == ino  # 原地覆寫，docker 單檔掛載看得到
    assert len(baks(dest)) == 1 and baks(dest)[0].read_bytes() == routes(4)
    assert not list(dest.parent.glob("routes.json.tmp-sync*"))
    assert len(R.load_routes(dest)) == S.count_routes(src.read_bytes())  # 轉送站讀得進來


def test_guard_blocks_big_drop(env):
    src, dest = env
    dest.write_bytes(routes(100))
    src.write_bytes(routes(70))
    old = time.time() - 3600
    os.utime(dest, (old, old))
    assert S.sync(src, S.Target(str(dest))) == 3
    assert dest.read_bytes() == routes(100)
    assert dest.stat().st_mtime < old + 10  # 擋下時不碰時間，過期警報才會響
    assert S.sync(src, S.Target(str(dest)), force=True) == 0
    assert dest.read_bytes() == routes(70)
    src.write_bytes(routes(40))
    assert S.sync(src, S.Target(str(dest)), min_ratio=0) == 0
    small = dest.parent / "small.json"
    small.write_bytes(routes(8))
    src.write_bytes(routes(4))  # 小表少 4 串（5 串以內）不擋
    assert S.sync(src, S.Target(str(small))) == 0


def test_bad_local_never_pushed(env):
    src, dest = env
    dest.write_bytes(routes(3))
    src.write_bytes(b"{oops")
    assert S.sync(src, S.Target(str(dest))) == 2
    assert dest.read_bytes() == routes(3)
    assert S.sync(src.parent / "missing.json", S.Target(str(dest))) == 2


def test_broken_remote_gets_fixed(env):
    src, dest = env
    dest.write_bytes(b"{half")
    src.write_bytes(routes(2))
    assert S.sync(src, S.Target(str(dest))) == 0
    assert dest.read_bytes() == routes(2)


def test_dry_run_writes_nothing(env):
    src, dest = env
    dest.write_bytes(routes(3))
    src.write_bytes(routes(4))
    assert S.sync(src, S.Target(str(dest)), dry_run=True) == 0
    assert dest.read_bytes() == routes(3)


def test_keep_rotates_and_restore(env, monkeypatch):
    src, dest = env
    dest.write_bytes(routes(10))
    stamps = iter(f"20261215T1000{i:02d}000Z-aaaaaa" for i in range(20))
    monkeypatch.setattr(S.Target, "_stamp", staticmethod(lambda: next(stamps)))
    for n in range(11, 16):
        src.write_bytes(routes(n))
        assert S.sync(src, S.Target(str(dest)), keep=3) == 0
    assert len(baks(dest)) == 3
    assert [b.read_bytes() for b in baks(dest)] == [routes(12), routes(13), routes(14)]
    t = S.Target(str(dest))
    assert len(t.backups()) == 3 and t.backups()[0].endswith("aaaaaa") and "100012" in t.backups()[0]  # 每次寫入用三個名字（備份、暫存檔、每日備份暫存）
    assert "100009" in t.restore(pick=2, keep=3)[0]
    assert dest.read_bytes() == routes(13)
    pre = list(dest.parent.glob("routes.json.pre-restore-*"))
    assert len(pre) == 1 and pre[0].read_bytes() == routes(15)
    with pytest.raises(RuntimeError):
        t.restore(pick=9)


def test_restore_refuses_broken_backup(env):
    _, dest = env
    dest.write_bytes(routes(2))
    (dest.parent / "routes.json.bak-sync-20261215T100000000Z-bbbbbb").write_bytes(b"{half")
    with pytest.raises(RuntimeError):
        S.Target(str(dest)).restore()
    assert dest.read_bytes() == routes(2)


def test_bom_stripped_so_relay_can_read(env):
    src, dest = env
    src.write_bytes(S.BOM + routes(3))
    assert S.sync(src, S.Target(str(dest))) == 0
    assert dest.read_bytes() == routes(3)
    assert len(R.load_routes(dest)) == 3
    assert S.sync(src, S.Target(str(dest))) == 0  # 第二輪：去掉 BOM 後一樣，只碰時間
    assert baks(dest) == []


def test_truncated_upload_leaves_file_alone(env, monkeypatch):
    src, dest = env
    dest.write_bytes(routes(5))
    src.write_bytes(routes(6))
    t = S.Target(str(dest))
    real = t.sh
    monkeypatch.setattr(t, "sh", lambda script, data=None: real(script, data[: len(data) // 2] if data else data))
    assert S.sync(src, t) == 4
    assert dest.read_bytes() == routes(5)
    assert not list(dest.parent.glob("routes.json.tmp-sync*"))
    assert baks(dest) == []


def test_unique_tmp_names():
    import re
    a, b = S.Target._stamp(), S.Target._stamp()
    assert a != b and re.fullmatch(r"\d{8}T\d{9}Z-[0-9a-f]{6}", a)


def fake_ssh(tmp_path, monkeypatch, banner=""):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    fake = bindir / "ssh"
    # 真的 ssh 會把剩下的參數交給遠端登入 shell 解讀，這裡用 sh -c 模擬；banner 模擬 .bashrc／motd 往 stdout 印字
    fake.write_text('#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done; shift\n'
                    f'echo "$1" >> {tmp_path}/hosts\nshift\n'
                    + (f"printf '%s\\n' '{banner}'\n" if banner else "")
                    + 'exec sh -c "$1"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")


def test_banner_on_remote_does_not_break_guard(env, tmp_path, monkeypatch):
    src, dest = env
    fake_ssh(tmp_path, monkeypatch, banner="Welcome {to} VM219")
    dest.write_bytes(routes(100))
    t = S.Target(f"agent@vm219:{dest}")
    src.write_bytes(routes(100))
    assert S.sync(src, t) == 0 and baks(dest) == []  # 一樣就只碰時間，不會每輪都推
    src.write_bytes(routes(3))
    assert S.sync(src, t) == 3 and dest.read_bytes() == routes(100)
    src.write_bytes(routes(101))
    assert S.sync(src, t) == 0 and dest.read_bytes() == routes(101)
    assert len(t.backups()) == 1 and t.restore()[0].endswith("（100 串）")
    assert dest.read_bytes() == routes(100)


def test_broken_remote_still_guarded_by_backup(env):
    src, dest = env
    dest.write_bytes(b"{half")
    (dest.parent / "routes.json.bak-sync-20261215T100000000Z-cccccc").write_bytes(routes(50))
    src.write_bytes(routes(3))
    assert S.sync(src, S.Target(str(dest))) == 3
    assert dest.read_bytes() == b"{half"
    src.write_bytes(routes(49))
    assert S.sync(src, S.Target(str(dest))) == 0 and dest.read_bytes() == routes(49)


def test_remote_path_is_directory(env):
    src, dest = env
    dest.mkdir()
    src.write_bytes(routes(2))
    for _ in range(2):
        assert S.sync(src, S.Target(str(dest))) == 4
    assert list(dest.iterdir()) == []
    assert not list(dest.parent.glob("routes.json.tmp-sync*"))


def test_cli_list_restore_and_bad_env(env, monkeypatch, capsys):
    src, dest = env
    dest.write_bytes(routes(5))
    src.write_bytes(routes(6))
    assert S.main(["--src", str(src), "--dest", str(dest)]) == 0
    assert S.main(["--dest", str(dest), "--list"]) == 0
    assert ".bak-sync-" in capsys.readouterr().out
    assert S.main(["--dest", str(dest), "--restore", "--pick", "1", "--keep", "1"]) == 0
    assert dest.read_bytes() == routes(5)
    assert len(list(dest.parent.glob("routes.json.pre-restore-*"))) == 1
    assert S.main(["--dest", str(dest), "--restore", "--keep", "1"]) == 0  # 再換一次：pre-restore 只留 1 份
    assert len(list(dest.parent.glob("routes.json.pre-restore-*"))) == 1
    monkeypatch.setenv("RT_ROUTES_KEEP", "abc")
    with pytest.raises(SystemExit) as e:
        S.main(["--src", str(src), "--dest", str(dest)])
    assert e.value.code == 2


def test_restore_without_backup(env):
    _, dest = env
    dest.write_bytes(routes(1))
    with pytest.raises(RuntimeError):
        S.Target(str(dest)).restore()


def test_ssh_mode_with_fake_ssh(env, tmp_path, monkeypatch):
    src, dest = env
    fake_ssh(tmp_path, monkeypatch)
    src.write_bytes(routes(3))
    t = S.Target(f"agent@vm219:{dest}", key="/k", port="2222")
    assert t.ssh[-2:] == ["--", "agent@vm219"] and "-i" in t.ssh and "-p" in t.ssh
    assert S.sync(src, t) == 0
    assert dest.read_bytes() == routes(3)
    src.write_bytes(routes(4))
    assert S.sync(src, t) == 0 and len(baks(dest)) == 1 and t.restore()[0].endswith("（3 串）")
    assert (tmp_path / "hosts").read_text().strip().splitlines()[0] == "agent@vm219"


def test_path_with_spaces_and_quotes(tmp_path):
    d = tmp_path / "a b'c"
    d.mkdir()
    dest = d / "r.json"
    src = tmp_path / "s.json"
    src.write_bytes(routes(2))
    assert S.sync(src, S.Target(str(dest))) == 0
    assert dest.read_bytes() == routes(2)


def test_target_parsing():
    assert S.Target("h:/srv/r.json").ssh is not None  # Linux/macOS 上單字母是 ssh 別名
    assert S.Target("/mnt/nfs/r.json").ssh is None
    with pytest.raises(ValueError):
        S.Target("host:relative/path")
    assert S.main(["--dest", "/x"]) == 2


def test_remote_bom_is_not_broken(env):
    src, dest = env
    dest.write_bytes(S.BOM + routes(100))
    src.write_bytes(routes(3))
    assert S.sync(src, S.Target(str(dest))) == 3
    assert dest.read_bytes() == S.BOM + routes(100)
    src.write_bytes(routes(100))
    assert S.sync(src, S.Target(str(dest))) == 0 and dest.read_bytes() == routes(100)  # 推一份不帶 BOM 的（伺服器讀得進來）
    assert S.sync(src, S.Target(str(dest))) == 0 and len(baks(dest)) == 1  # 之後一樣，只碰時間


def test_missing_or_empty_remote_guarded_by_backup(env):
    src, dest = env
    (dest.parent / "routes.json.bak-sync-20261215T100000000Z-dddddd").write_bytes(routes(100))
    src.write_bytes(routes(3))
    assert S.sync(src, S.Target(str(dest))) == 3 and not dest.exists()
    dest.write_bytes(b"{half")  # 讀不懂才用備份當基準
    assert S.sync(src, S.Target(str(dest))) == 3 and dest.read_bytes() == b"{half"
    dest.write_bytes(b"{}")  # 同一天：修壞檔時已用好備份（100）建了今天的基準，照樣擋
    assert S.sync(src, S.Target(str(dest))) == 3


def test_empty_remote_counts_as_zero(env):
    src, dest = env
    (dest.parent / "routes.json.bak-sync-20261215T100000000Z-dddddd").write_bytes(routes(100))
    dest.write_bytes(b"{}")  # 合法的空表（故意清空後）：照它算 0 串，不回頭拿舊備份擋
    src.write_bytes(routes(3))
    assert S.sync(src, S.Target(str(dest))) == 0 and dest.read_bytes() == routes(3)


def test_gradual_drift_blocked_by_daily(env):
    src, dest = env
    dest.write_bytes(routes(100))
    t = S.Target(str(dest))
    for n, rc in ((85, 0), (75, 3), (81, 0)):  # 第二輪對遠端只少 12%，但比今天第一份（100）少 25%
        src.write_bytes(routes(n))
        assert S.sync(src, t) == rc, n
    daily = list(dest.parent.glob("routes.json.bak-daily-*"))
    assert len(daily) == 1 and daily[0].read_bytes() == routes(100)


def test_restore_dry_run_from_and_pick_alone(env, capsys):
    src, dest = env
    dest.write_bytes(routes(5))
    src.write_bytes(routes(6))
    assert S.main(["--src", str(src), "--dest", str(dest)]) == 0
    assert S.main(["--dest", str(dest), "--restore", "--dry-run"]) == 0
    assert dest.read_bytes() == routes(6)
    assert S.main(["--src", str(src), "--dest", str(dest), "--pick", "1"]) == 2
    assert S.main(["--dest", str(dest), "--restore", "--pick", "1", "--from", "x"]) == 2
    assert S.main(["--dest", str(dest), "--restore"]) == 0 and dest.read_bytes() == routes(5)
    pre = str(next(dest.parent.glob("routes.json.pre-restore-*")))
    capsys.readouterr()
    assert S.main(["--dest", str(dest), "--list"]) == 0
    out = capsys.readouterr().out
    assert "pre-restore" in out and "bak-preforce" in out  # 換回後今天的每日備份改名、不再當基準
    assert S.main(["--dest", str(dest), "--restore", "--from", pre]) == 0 and dest.read_bytes() == routes(6)
    assert S.main(["--dest", str(dest), "--restore", "--from", str(dest.parent / "nope")]) == 4


def test_stamps_sort_by_time_within_one_second(monkeypatch):
    seq = iter([1765800000.001, 1765800000.002, 1765800000.010])
    monkeypatch.setattr(S.time, "time", lambda: next(seq))
    a = [S.Target._stamp() for _ in range(3)]
    assert sorted(a) == a


def test_newline_filenames_cannot_delete_other_files(env, tmp_path, monkeypatch):
    src, dest = env
    victim = tmp_path / "victim"
    victim.write_text("keep me")
    monkeypatch.chdir(tmp_path)
    dest.write_bytes(routes(5))
    for i in range(4):
        (dest.parent / f"routes.json.bak-sync-0{i}\nvictim").write_text("x")
        (dest.parent / f"routes.json.bak-sync-manual{i}").write_text("x")
    for n in range(6, 10):
        src.write_bytes(routes(n))
        assert S.sync(src, S.Target(str(dest)), keep=1) == 0
    assert victim.read_text() == "keep me"
    assert len(baks(dest)) == 9  # 1 份真的 + 8 個不認得的怪檔名（不列、不刪）
    assert len(S.Target(str(dest)).backups()) == 1


def test_symlinks_are_never_followed(env, tmp_path):
    src, dest = env
    secret = tmp_path / "secret"
    secret.write_text("PRIVATE KEY")
    dest.symlink_to(secret)
    src.write_bytes(routes(1))
    assert S.sync(src, S.Target(str(dest))) == 4
    assert secret.read_text() == "PRIVATE KEY" and baks(dest) == []
    dest.unlink()
    dest.write_bytes(routes(2))
    src.write_bytes(routes(3))
    t = S.Target(str(dest))
    real = S.Target._stamp
    S.Target._stamp = staticmethod(lambda: "20261215T100000000Z-eeeeee")
    try:
        (dest.parent / "routes.json.bak-sync-20261215T100000000Z-eeeeee").symlink_to(secret)
        assert S.sync(src, t) == 4
    finally:
        S.Target._stamp = staticmethod(real)
    assert secret.read_text() == "PRIVATE KEY" and dest.read_bytes() == routes(2)


def test_force_then_normal_sync_same_day(env):
    src, dest = env
    dest.write_bytes(routes(100))
    t = S.Target(str(dest))
    src.write_bytes(routes(101))
    assert S.sync(src, t) == 0
    src.write_bytes(routes(50))
    assert S.sync(src, t) == 3
    assert S.sync(src, t, force=True) == 0
    src.write_bytes(routes(51))
    assert S.sync(src, t) == 0 and dest.read_bytes() == routes(51)
    assert t.backups("bak-preforce") and t.count_of(t.backups("bak-preforce")[0]) == 100
    src.write_bytes(routes(30))
    assert S.sync(src, t) == 3  # 新的基準（50）照樣擋


def test_src_max_age(env):
    src, dest = env
    src.write_bytes(routes(3))
    dest.write_bytes(routes(3))
    old = time.time() - 10 * 3600
    os.utime(src, (old, old))
    assert S.sync(src, S.Target(str(dest)), max_age_hours=6) == 5
    assert S.sync(src, S.Target(str(dest)), max_age_hours=0) == 0
    dest.write_bytes(routes(4))  # 內容不同（舊機忘了拆）：也不推
    assert S.sync(src, S.Target(str(dest)), max_age_hours=6) == 5 and dest.read_bytes() == routes(4)
    assert S.sync(src, S.Target(str(dest)), max_age_hours=6, force=True) == 5  # --force 不略過年齡
    assert S.sync(src, S.Target(str(dest)), max_age_hours=6, ignore_age=True) == 0 and dest.read_bytes() == routes(3)
    dest.write_bytes(routes(100))  # --ignore-age 筆數檢查照做
    assert S.sync(src, S.Target(str(dest)), max_age_hours=6, ignore_age=True) == 3 and dest.read_bytes() == routes(100)


def test_windows_command_line_round_trip():
    import subprocess
    t = S.Target("agent@vm219:/opt/a b/it's.json", key=r"C:\Users\me\.ssh\k", port="22")
    script = t._guard(S.shlex.quote(t.path)) + "printf '\\n@@RTSYNC-BEGIN@@\\n'; echo \"$f\""
    cmd = t.command(script)
    line = subprocess.list2cmdline(cmd)  # Windows 上 subprocess 把 list 轉成這一行給 ssh.exe
    # ssh.exe 依 MSVCRT 規則拆回參數；拆回的最後一個參數交給遠端 shell，要還原成 sh -c <原腳本>
    assert _msvcrt_split(line)[-1] == cmd[-1]
    assert S.shlex.split(cmd[-1]) == ["sh", "-c", script]


def _msvcrt_split(s):
    """MSVCRT 拆命令列的簡化版（夠驗證 list2cmdline 的反向）。"""
    out, cur, i, inq, have = [], [], 0, False, False
    while i < len(s):
        c = s[i]
        if c == "\\":
            j = i
            while j < len(s) and s[j] == "\\":
                j += 1
            n = j - i
            if j < len(s) and s[j] == '"':
                cur.append("\\" * (n // 2))
                if n % 2:
                    cur.append('"')
                    i = j + 1
                else:
                    i = j
                have = True
                continue
            cur.append("\\" * n)
            i = j
            have = True
            continue
        if c == '"':
            inq = not inq
            have = True
        elif c in " \t" and not inq:
            if have:
                out.append("".join(cur))
            cur, have = [], False
        else:
            cur.append(c)
            have = True
        i += 1
    if have:
        out.append("".join(cur))
    return out


def test_no_stdin_forwarded_without_data(env, monkeypatch):
    seen = {}
    real = S.subprocess.run

    def spy(cmd, **kw):
        seen.setdefault("kw", []).append(kw)
        return real(cmd, **kw)
    monkeypatch.setattr(S.subprocess, "run", spy)
    _, dest = env
    dest.write_bytes(routes(1))
    S.Target(str(dest)).read()
    assert seen["kw"][0].get("stdin") is S.subprocess.DEVNULL and "input" not in seen["kw"][0]


def test_symlink_planted_during_upload(env, tmp_path, monkeypatch):
    """上傳途中在猜得到的備份名、每日備份名放連結：noclobber 建檔，不會跟著寫。"""
    src, dest = env
    victim = tmp_path / "victim"
    victim.write_text("authorized_keys")
    dest.write_bytes(routes(5))
    src.write_bytes(routes(6))
    t = S.Target(str(dest))
    names = iter(["20261215T100000000Z-111111", "20261215T100000000Z-222222", "20261215T100000000Z-333333"])
    monkeypatch.setattr(S.Target, "_stamp", staticmethod(lambda: next(names)))
    (dest.parent / f"routes.json.bak-daily-{S.today()}").symlink_to(victim)
    real = t.sh

    def plant(script, data=None):
        if data is not None:
            (dest.parent / "routes.json.bak-sync-20261215T100000000Z-111111").symlink_to(victim)
        return real(script, data)
    monkeypatch.setattr(t, "sh", plant)
    assert S.sync(src, t) == 4
    assert victim.read_text() == "authorized_keys" and dest.read_bytes() == routes(5)
    assert not list(dest.parent.glob("routes.json.tmp-sync*"))


def test_future_stamps_ignored(env):
    src, dest = env
    dest.write_bytes(routes(5))
    (dest.parent / "routes.json.bak-sync-99991231T000000000Z-ffffff").write_bytes(routes(1))
    src.write_bytes(routes(6))
    t = S.Target(str(dest))
    assert S.sync(src, t, keep=1) == 0
    assert len(t.backups()) == 1 and "9999" not in t.backups()[0]
    assert t.restore()[0].endswith("（5 串）")


def test_relative_local_dest(env, monkeypatch):
    src, dest = env
    monkeypatch.chdir(dest.parent)
    dest.write_bytes(routes(100))
    t = S.Target("routes.json")
    for n in (90, 82):
        src.write_bytes(routes(n))
        assert S.sync(src, t) == 0
    src.write_bytes(routes(75))
    assert S.sync(src, t) == 3  # 比今天第一份（100）少 25%


def test_unwritable_remote_makes_no_backup(env):
    if os.geteuid() == 0:
        pytest.skip("root 不受檔案權限限制")
    src, dest = env
    dest.write_bytes(routes(5))
    dest.chmod(0o444)
    src.write_bytes(routes(6))
    for _ in range(3):
        assert S.sync(src, S.Target(str(dest))) == 4
    assert baks(dest) == [] and dest.read_bytes() == routes(5)


def test_pick_zero_rejected(env):
    _, dest = env
    dest.write_bytes(routes(1))
    assert S.main(["--dest", str(dest), "--restore", "--pick", "0"]) == 2
    assert S.main(["--src", "x", "--dest", str(dest), "--pick", "0"]) == 2


def test_service_env_example_has_no_trailing_comments():
    p = Path(__file__).resolve().parents[1] / "relay" / "examples" / "roundtable-routes-sync.service"
    for ln in p.read_text(encoding="utf-8").splitlines():
        if ln.startswith("#     RT_ROUTES_"):
            assert "#" not in ln[len("#     "):], ln


def test_relay_load_routes_accepts_bom(tmp_path):
    f = tmp_path / "r.json"
    f.write_bytes(S.BOM + routes(4))
    assert len(R.load_routes(f)) == 4


def test_empty_table_without_any_baseline_blocked(env):
    src, dest = env
    src.write_bytes(b'{"_x": 1}')
    assert S.sync(src, S.Target(str(dest))) == 3 and not dest.exists()
    assert S.sync(src, S.Target(str(dest)), force=True) == 0


def test_force_without_block_still_resets_baseline(env):
    src, dest = env
    dest.write_bytes(routes(100))
    t = S.Target(str(dest))
    src.write_bytes(routes(101))
    assert S.sync(src, t) == 0  # 今天的每日備份＝100
    src.write_bytes(routes(85))
    assert S.sync(src, t, force=True) == 0  # 沒被擋也加了 --force：基準換掉
    src.write_bytes(routes(78))
    assert S.sync(src, t) == 0


def test_restore_big_drop_needs_force(env):
    src, dest = env
    dest.write_bytes(routes(10))
    src.write_bytes(routes(100))
    assert S.sync(src, S.Target(str(dest))) == 0
    assert S.main(["--dest", str(dest), "--restore", "--dry-run"]) == 4
    assert S.main(["--dest", str(dest), "--restore", "--force"]) == 0 and dest.read_bytes() == routes(10)


def test_bad_field_types_normalized(env):
    src, dest = env
    bad = json.loads(routes(3))
    bad["sid-0"]["projects"] = 42
    bad["sid-1"]["projects"] = "*"
    bad["sid-2"]["label"] = 7
    src.write_bytes(json.dumps(bad).encode())
    assert S.sync(src, S.Target(str(dest))) == 0  # 照推，轉送站會整理
    got = R.load_routes(dest)
    assert len(got) == 3 == S.count_routes(dest.read_bytes())
    assert got["sid-0"]["projects"] == [] and got["sid-1"]["projects"] == ["*"] and got["sid-2"]["label"] == "7"
    assert R.projects_of(got, got["sid-1"])  # 不會 TypeError


def test_seed_daily_read_error_keeps_good_baseline(env, monkeypatch):
    src, dest = env
    dest.write_bytes(b"{corrupt")
    (dest.parent / f"routes.json.bak-daily-{S.today()}").write_bytes(routes(100))
    (dest.parent / "routes.json.bak-sync-20261215T100000000Z-aaaaaa").write_bytes(routes(60))
    src.write_bytes(routes(55))
    t = S.Target(str(dest))
    real = t.read_file
    fails = {"n": 2}

    def flaky(path):
        if ".bak-daily-" in path and fails["n"]:
            fails["n"] -= 1
            raise RuntimeError("ssh 斷線")
        return real(path)
    monkeypatch.setattr(t, "read_file", flaky)
    assert S.sync(src, t) == 4  # 斷線：這輪不推
    assert dest.read_bytes() == b"{corrupt"
    assert (dest.parent / f"routes.json.bak-daily-{S.today()}").read_bytes() == routes(100)


def test_force_on_unchanged_resets_baseline(env):
    src, dest = env
    dest.write_bytes(routes(100))
    t = S.Target(str(dest))
    src.write_bytes(routes(85))
    assert S.sync(src, t) == 0  # 今天的基準＝100
    assert S.sync(src, t, force=True) == 0  # 內容一樣也明講接受
    src.write_bytes(routes(78))
    assert S.sync(src, t) == 0


def test_repair_keeps_good_baseline(env):
    src, dest = env
    dest.write_bytes(b"{corrupt")
    (dest.parent / "routes.json.bak-sync-20261215T100000000Z-aaaaaa").write_bytes(routes(100))
    t = S.Target(str(dest))
    results = []
    for n in (85, 70, 60):
        src.write_bytes(routes(n))
        results.append(S.sync(src, t))
    assert results == [0, 3, 3]
    assert t.daily_count() == 100


def test_unreadable_backup_skipped_not_stuck(env, monkeypatch):
    src, dest = env
    dest.write_bytes(routes(100))
    (dest.parent / f"routes.json.bak-daily-{S.today()}").write_bytes(routes(100))
    src.write_bytes(routes(101))
    t = S.Target(str(dest))
    real = t.read_file

    def deny(path):
        if ".bak-daily-" in path:
            raise S.Unreadable("權限不足")
        return real(path)
    monkeypatch.setattr(t, "read_file", deny)
    assert S.sync(src, t) == 0 and dest.read_bytes() == routes(101)


def test_force_not_blocked_by_baseline_read_error(env, monkeypatch):
    src, dest = env
    dest.write_bytes(routes(100))
    src.write_bytes(routes(10))
    t = S.Target(str(dest))
    monkeypatch.setattr(t, "daily_count", lambda: (_ for _ in ()).throw(RuntimeError("斷線")))
    assert S.sync(src, t) == 4
    assert S.sync(src, t, force=True) == 0 and dest.read_bytes() == routes(10)
