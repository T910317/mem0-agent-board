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
    dest.write_bytes(routes(10))
    src.write_bytes(routes(7))
    old = time.time() - 3600
    os.utime(dest, (old, old))
    assert S.sync(src, S.Target(str(dest))) == 3
    assert dest.read_bytes() == routes(10)
    assert dest.stat().st_mtime < old + 10  # 擋下時不碰時間，過期警報才會響
    assert S.sync(src, S.Target(str(dest)), force=True) == 0
    assert dest.read_bytes() == routes(7)
    src.write_bytes(routes(6))
    assert S.sync(src, S.Target(str(dest)), min_ratio=0) == 0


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
    stamps = iter(f"20261215T1000{i:02d}Z-aaaaaa" for i in range(20))
    monkeypatch.setattr(S.Target, "_stamp", staticmethod(lambda: next(stamps)))
    for n in range(11, 16):
        src.write_bytes(routes(n))
        assert S.sync(src, S.Target(str(dest)), keep=3) == 0
    assert len(baks(dest)) == 3
    assert [b.read_bytes() for b in baks(dest)] == [routes(12), routes(13), routes(14)]
    t = S.Target(str(dest))
    assert len(t.backups()) == 3 and t.backups()[0].endswith("aaaaaa") and "100004" in t.backups()[0]
    assert "100003" in t.restore(pick=2, keep=3)
    assert dest.read_bytes() == routes(13)
    pre = list(dest.parent.glob("routes.json.pre-restore-*"))
    assert len(pre) == 1 and pre[0].read_bytes() == routes(15)
    with pytest.raises(RuntimeError):
        t.restore(pick=9)


def test_restore_refuses_broken_backup(env):
    _, dest = env
    dest.write_bytes(routes(2))
    (dest.parent / "routes.json.bak-sync-20261215T100000Z-bbbbbb").write_bytes(b"{half")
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
    assert len(t.backups()) == 1 and t.restore().endswith("（100 串）")
    assert dest.read_bytes() == routes(100)


def test_broken_remote_still_guarded_by_backup(env):
    src, dest = env
    dest.write_bytes(b"{half")
    (dest.parent / "routes.json.bak-sync-20261215T100000Z-cccccc").write_bytes(routes(50))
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
    assert S.sync(src, t) == 0 and len(baks(dest)) == 1 and t.restore().endswith("（3 串）")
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
    assert S.Target(r"C:\x\r.json").ssh is None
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
    assert S.sync(src, S.Target(str(dest))) == 0 and baks(dest) == []  # 去掉 BOM 後一樣，只碰時間


def test_missing_or_empty_remote_guarded_by_backup(env):
    src, dest = env
    (dest.parent / "routes.json.bak-sync-20261215T100000000Z-dddddd").write_bytes(routes(100))
    src.write_bytes(routes(3))
    assert S.sync(src, S.Target(str(dest))) == 3 and not dest.exists()
    dest.write_bytes(b"{}")
    assert S.sync(src, S.Target(str(dest))) == 3 and dest.read_bytes() == b"{}"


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
    assert "pre-restore" in out and "bak-daily" in out
    assert S.main(["--dest", str(dest), "--restore", "--from", pre]) == 0 and dest.read_bytes() == routes(6)
    assert S.main(["--dest", str(dest), "--restore", "--from", str(dest.parent / "nope")]) == 4


def test_stamps_sort_by_time_within_one_second(monkeypatch):
    seq = iter([1765800000.001, 1765800000.002, 1765800000.010])
    monkeypatch.setattr(S.time, "time", lambda: next(seq))
    a = [S.Target._stamp() for _ in range(3)]
    assert sorted(a) == a
