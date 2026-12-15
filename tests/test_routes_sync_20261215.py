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
    assert S.count_routes("\ufeff".encode() + routes(1)) == 1  # Windows 記事本的 BOM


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
    assert not (dest.parent / "routes.json.tmp-sync").exists()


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
    stamps = iter(f"20261215-1000{i:02d}" for i in range(20))
    real = time.strftime
    monkeypatch.setattr(S.time, "strftime", lambda f, *a: next(stamps) if f == "%Y%m%d-%H%M%S" else real(f, *a))
    for n in range(11, 16):
        src.write_bytes(routes(n))
        assert S.sync(src, S.Target(str(dest)), keep=2) == 0
    assert len(baks(dest)) == 2
    assert baks(dest)[-1].read_bytes() == routes(14)
    t = S.Target(str(dest))
    assert t.restore().endswith(baks(dest)[-1].name)
    assert dest.read_bytes() == routes(14)
    assert list(dest.parent.glob("routes.json.pre-restore-*"))[0].read_bytes() == routes(15)


def test_restore_without_backup(env):
    _, dest = env
    dest.write_bytes(routes(1))
    with pytest.raises(RuntimeError):
        S.Target(str(dest)).restore()


def test_ssh_mode_with_fake_ssh(env, tmp_path, monkeypatch):
    src, dest = env
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "ssh"
    # 假 ssh：略過選項與主機，把最後一個參數交給 sh；記下主機確認參數有帶對
    fake.write_text('#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done; shift\n'
                    f'echo "$1" >> {tmp_path}/hosts\nshift\nexec sh -c "$1"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    src.write_bytes(routes(3))
    t = S.Target(f"agent@vm219:{dest}", key="/k", port="2222")
    assert t.ssh[-2:] == ["--", "agent@vm219"] and "-i" in t.ssh and "-p" in t.ssh
    assert S.sync(src, t) == 0
    assert dest.read_bytes() == routes(3)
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
