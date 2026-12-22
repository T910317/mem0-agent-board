"""tools/ssh-ca-enroll.sh（讓一台 Linux 只認圓桌的章，2026-12-23）。
在假的根目錄（RT_ENROLL_ROOT）裡跑：只看它寫出來的檔案，不建帳號、不碰這台真正的 sshd。
- 接入：章、兩個帳號的主體、sshd 設定兩段（全域在最前面、帳號那段在最後面），重跑不會越疊越多
- 舊版 OpenSSH 不寫它不認得的設定（不然 sshd 會起不來）
- 給私鑰一律拒絕、不回顯；設定檢查不過自動還原
- 換章：先兩顆並存、再拿掉舊的；最後一顆不給拿
- 退回後 sshd 設定跟接入前逐字相同
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "ssh-ca-enroll.sh"
pytestmark = pytest.mark.skipif(not (shutil.which("ssh-keygen") and shutil.which("bash")) or os.name == "nt",
                                reason="需要 bash 與 ssh-keygen")

ORIG = """# 原本的設定
Include /etc/ssh/sshd_config.d/*.conf
PasswordAuthentication yes
Subsystem sftp /usr/lib/openssh/sftp-server

Match Group admins
    X11Forwarding yes
"""


def _keygen(path, comment="k"):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(path)], check=True)
    return path.with_name(path.name + ".pub")


def _fp(pub):
    return subprocess.run(["ssh-keygen", "-lf", str(pub)], capture_output=True, text=True, check=True).stdout.split()[1]


@pytest.fixture
def box(tmp_path):
    root = tmp_path / "root"
    (root / "etc/ssh").mkdir(parents=True)
    (root / "etc/ssh/sshd_config").write_text(ORIG, encoding="utf-8")
    return root


def run(root, *args, version="9.6", polkit="124", env=None):
    e = {**os.environ, "RT_ENROLL_ROOT": str(root), "RT_ENROLL_SSH_VERSION": version, "RT_ENROLL_POLKIT_VERSION": polkit,
         **(env or {})}
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=e)


def cfg(root):
    return (root / "etc/ssh/sshd_config").read_text(encoding="utf-8")


def test_install_writes_everything(box, tmp_path):
    ca = _keygen(tmp_path / "ca")
    r = run(box, "install", "--name", "w680", "--ca", str(ca))
    assert r.returncode == 0, r.stderr
    lines = cfg(box).splitlines()
    assert lines[1] == "TrustedUserCAKeys /etc/ssh/roundtable_ca.pub"       # 全域兩行在最前面：一定早於任何 Match
    assert lines[2] == "AuthorizedPrincipalsFile /etc/ssh/principals/%u"
    first_match = next(i for i, x in enumerate(lines) if x.startswith("Match "))
    assert first_match > 3 and lines[first_match] == "Match Group admins"   # 原本的 Match 還在、而且在全域之後
    tail = "\n".join(lines[lines.index("Match User claude-ro,claude-rw"):])
    for want in ("AuthorizedKeysFile none", "PasswordAuthentication no", "KbdInteractiveAuthentication no",
                 "AllowTcpForwarding no", "AllowAgentForwarding no", "ChannelTimeout session=30m", "UnusedConnectionTimeout 5m"):
        assert want in tail
    assert lines.index("Match User claude-ro,claude-rw") > first_match      # 帳號那段在最後面，不會吃掉別人的設定
    for keep in ORIG.splitlines():
        assert keep in lines                                                # 原本每一行都還在
    assert (box / "etc/ssh/principals/claude-ro").read_text() == "w680-ro\n"
    assert (box / "etc/ssh/principals/claude-rw").read_text() == "w680-rw\n"
    assert (box / "etc/ssh/roundtable_ca.pub").read_text() == ca.read_text()
    for f in ("etc/cron.deny", "etc/at.deny"):
        assert (box / f).read_text().split() == ["claude-ro", "claude-rw"]
    assert "KillOnlyUsers=claude-ro claude-rw" in (box / "etc/systemd/logind.conf.d/50-roundtable-ssh.conf").read_text()
    assert "set-self-linger" in (box / "etc/polkit-1/rules.d/50-roundtable-no-linger.rules").read_text()
    clean = (box / "usr/local/sbin/roundtable-ssh-cleanup").read_text()
    assert "20 * 60" in clean and "pkill -KILL" in clean
    assert subprocess.run(["sh", "-n", str(box / "usr/local/sbin/roundtable-ssh-cleanup")]).returncode == 0
    assert "roundtable-ssh-cleanup" in (box / "etc/cron.d/roundtable-ssh-cleanup").read_text()
    assert '"w680": ["ro", "rw"]' in r.stdout and _fp(ca) in r.stdout
    assert list((box / "root").glob("backup-rt-ssh-ca-*/sshd_config"))[0].read_text() == ORIG


def test_rerun_does_not_pile_up(box, tmp_path):
    ca = _keygen(tmp_path / "ca")
    run(box, "install", "--name", "w680", "--ca", str(ca))
    once = cfg(box)
    assert run(box, "install", "--name", "w680", "--ca", str(ca), "--max-session", "30").returncode == 0
    assert cfg(box) == once
    assert len((box / "etc/ssh/roundtable_ca.pub").read_text().splitlines()) == 1
    assert (box / "etc/cron.deny").read_text().split() == ["claude-ro", "claude-rw"]
    assert "30 * 60" in (box / "usr/local/sbin/roundtable-ssh-cleanup").read_text()


def test_generated_config_passes_real_sshd(box, tmp_path):
    sshd = shutil.which("sshd") or ("/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else None)
    if not sshd:
        pytest.skip("這台沒有 sshd")
    hk = tmp_path / "hostkey"
    _keygen(hk)
    plain = tmp_path / "plain_config"
    plain.write_text("PasswordAuthentication no\n")
    if subprocess.run([sshd, "-t", "-f", str(plain), "-h", str(hk)], capture_output=True).returncode != 0:
        pytest.skip("這個環境的 sshd -t 連最簡單的設定都跑不了（多半是權限）")
    (box / "etc/ssh/sshd_config").write_text("PasswordAuthentication yes\n\nMatch Group admins\n    X11Forwarding yes\n")
    ver = subprocess.run([sshd, "-V"], capture_output=True, text=True)
    env = {"PATH": os.path.dirname(sshd) + os.pathsep + os.environ["PATH"], "RT_ENROLL_SSHD_TEST": str(hk)}
    r = run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca")), version="", env=env)
    assert r.returncode == 0, r.stderr + ver.stderr


def test_bad_config_auto_restored(box, tmp_path):
    sshd = shutil.which("sshd") or ("/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else None)
    if not sshd:
        pytest.skip("這台沒有 sshd")
    hk = tmp_path / "hostkey"
    _keygen(hk)
    broken = "PasswordAuthentication yes\nThisIsNotAnOption 1\n"
    (box / "etc/ssh/sshd_config").write_text(broken)
    env = {"PATH": os.path.dirname(sshd) + os.pathsep + os.environ["PATH"], "RT_ENROLL_SSHD_TEST": str(hk)}
    r = run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca")), env=env)
    assert r.returncode != 0 and "自動還原" in r.stderr
    assert cfg(box) == broken
    assert not (box / "etc/cron.d/roundtable-ssh-cleanup").exists()  # 檢查不過就停在那裡，後面的步驟不做


@pytest.mark.parametrize("version,has,hasnt", [
    ("8.4", ["ChallengeResponseAuthentication no"], ["KbdInteractiveAuthentication", "ChannelTimeout", "UnusedConnectionTimeout"]),
    ("8.9", ["KbdInteractiveAuthentication no"], ["ChannelTimeout", "UnusedConnectionTimeout", "ChallengeResponse"]),
    ("9.2", ["KbdInteractiveAuthentication no", "ChannelTimeout session=30m"], ["ChallengeResponse"]),
    ("10.0", ["KbdInteractiveAuthentication no", "ChannelTimeout session=30m"], ["ChallengeResponse"]),
])
def test_old_openssh_gets_only_what_it_knows(box, tmp_path, version, has, hasnt):
    assert run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca")), version=version).returncode == 0
    c = cfg(box)
    assert all(x in c for x in has) and not any(x in c for x in hasnt)


def test_old_polkit_gets_pkla(box, tmp_path):
    run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca")), polkit="0.105")
    assert (box / "etc/polkit-1/localauthority/50-local.d/50-roundtable-no-linger.pkla").exists()
    assert not (box / "etc/polkit-1/rules.d/50-roundtable-no-linger.rules").exists()


def test_ro_only(box, tmp_path):
    ca = _keygen(tmp_path / "ca")
    run(box, "install", "--name", "nas", "--ca", str(ca))
    r = run(box, "install", "--name", "nas", "--ca", str(ca), "--modes", "ro")
    assert r.returncode == 0
    assert (box / "etc/ssh/principals/claude-ro").read_text() == "nas-ro\n"
    assert not (box / "etc/ssh/principals/claude-rw").exists()        # 可寫的主體拿掉，舊的可寫憑證就登不進來
    assert "Match User claude-ro,claude-rw" in cfg(box)               # 兩個帳號的後門照樣都關


def test_private_key_refused_without_echo(box, tmp_path):
    _keygen(tmp_path / "ca")
    r = run(box, "install", "--name", "w680", "--ca", str(tmp_path / "ca"))  # 給成私鑰檔
    secret = (tmp_path / "ca").read_text().splitlines()[1]
    assert r.returncode != 0 and "私鑰" in r.stderr
    assert secret not in r.stderr + r.stdout
    assert cfg(box) == ORIG and not (box / "etc/ssh/roundtable_ca.pub").exists()


@pytest.mark.parametrize("content", ["", "hello world\n", "ssh-ed25519\n", "ssh-ed25519 AAAA!!!\n", "TWO\n"])
def test_garbage_ca_refused(box, tmp_path, content):
    f = tmp_path / "bad.pub"
    if content == "TWO\n":
        content = _keygen(tmp_path / "a").read_text() + _keygen(tmp_path / "b").read_text()
    f.write_text(content)
    r = run(box, "install", "--name", "w680", "--ca", str(f))
    assert r.returncode != 0 and cfg(box) == ORIG


@pytest.mark.parametrize("args", [
    ["--name", "W680"], ["--name", "w680;id"], ["--name", "../x"], ["--name", ""], ["--name", "w680", "--modes", "root"],
    ["--name", "w680", "--modes", "ro,rw,admin"], ["--name", "w680", "--max-session", "0"],
    ["--name", "w680", "--max-session", "9999"], ["--name", "w680", "--max-session", "5;id"],
])
def test_bad_arguments_refused(box, tmp_path, args):
    r = run(box, "install", "--ca", str(_keygen(tmp_path / "ca")), *args)
    assert r.returncode != 0 and cfg(box) == ORIG


def test_rotate_ca(box, tmp_path):
    old, new = _keygen(tmp_path / "old", "old"), _keygen(tmp_path / "new", "new")
    run(box, "install", "--name", "w680", "--ca", str(old))
    before = cfg(box)
    r = run(box, "drop-ca", "--fingerprint", _fp(old))
    assert r.returncode != 0 and "最後一顆" in r.stderr                     # 只剩一顆不給拿
    assert run(box, "add-ca", "--ca", str(new)).returncode == 0
    assert run(box, "add-ca", "--ca", str(new)).returncode == 0            # 再加一次不會變兩行
    cafile = box / "etc/ssh/roundtable_ca.pub"
    assert cafile.read_text() == old.read_text() + new.read_text()
    r = run(box, "drop-ca", "--fingerprint", "SHA256:" + "A" * 43)
    assert r.returncode != 0 and "沒有這顆章" in r.stderr
    assert run(box, "drop-ca", "--fingerprint", _fp(old)[:20]).returncode != 0   # 要完整指紋，不收前綴
    assert run(box, "drop-ca", "--fingerprint", _fp(old)).returncode == 0
    assert cafile.read_text() == new.read_text()
    assert cfg(box) == before                                              # 換章不用動 sshd 設定
    chk = run(box, "check")
    assert f"ca_trusted={_fp(new)}" in chk.stdout and "principals_ro=w680-ro" in chk.stdout


def test_add_ca_before_install_refused(box, tmp_path):
    r = run(box, "add-ca", "--ca", str(_keygen(tmp_path / "ca")))
    assert r.returncode != 0 and "先跑 install" in r.stderr


def test_rollback_restores_exactly(box, tmp_path):
    run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca")))
    with open(box / "etc/ssh/sshd_config", "a", encoding="utf-8") as f:   # 接入之後別人又改了設定：退回時要留著
        f.write("# 之後別人加的\n")
    assert run(box, "rollback").returncode == 0
    assert cfg(box) == ORIG + "# 之後別人加的\n"
    for gone in ("etc/ssh/roundtable_ca.pub", "etc/ssh/principals/claude-ro", "etc/cron.d/roundtable-ssh-cleanup",
                 "usr/local/sbin/roundtable-ssh-cleanup", "etc/systemd/logind.conf.d/50-roundtable-ssh.conf"):
        assert not (box / gone).exists()


def test_rollback_without_backup_refused(box):
    r = run(box, "rollback")
    assert r.returncode != 0 and cfg(box) == ORIG


def test_check_changes_nothing(box):
    before = sorted(p.relative_to(box) for p in box.rglob("*"))
    r = run(box, "check")
    assert r.returncode == 0 and "ca_trusted=\n" in r.stdout
    assert sorted(p.relative_to(box) for p in box.rglob("*")) == before and cfg(box) == ORIG
