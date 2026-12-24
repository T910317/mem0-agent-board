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
    ours, theirs = lines.index("Match User claude-ro,claude-rw"), lines.index("Match Group admins")
    assert 3 < ours < theirs                    # 在全域設定之後、別人的 Match 之前（先讀到的算數，才不會被搶先）
    assert all(not x.startswith("Match ") for x in lines[:ours])
    block = lines[ours:theirs]
    for want in ("AuthorizedKeysFile none", "PasswordAuthentication no", "KbdInteractiveAuthentication no",
                 "AllowTcpForwarding no", "AllowStreamLocalForwarding no", "AllowAgentForwarding no",
                 "ChannelTimeout session*=30m", "UnusedConnectionTimeout 5m"):
        assert "    " + want in block
    assert block[-2] == "Match all"             # 這段有關起來：後面接什麼都不會掉進訪客專用的區塊
    assert lines[lines.index("Subsystem sftp /usr/lib/openssh/sftp-server") + 1] == ""  # 原本的全域設定沒被移位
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
    ("9.2", ["KbdInteractiveAuthentication no", "ChannelTimeout session*=30m"], ["ChallengeResponse"]),
    ("10.0", ["KbdInteractiveAuthentication no", "ChannelTimeout session*=30m"], ["ChallengeResponse"]),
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


# ── 盲審抓到的（2026-12-23）──

def _sshd_env(tmp_path):
    sshd = shutil.which("sshd") or ("/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else None)
    if not sshd:
        pytest.skip("這台沒有 sshd")
    hk = tmp_path / "hostkey"
    _keygen(hk)
    return {"PATH": os.path.dirname(sshd) + os.pathsep + os.environ["PATH"], "RT_ENROLL_SSHD_TEST": str(hk)}


def test_no_match_in_config_block_goes_last_and_is_closed(box, tmp_path):
    (box / "etc/ssh/sshd_config").write_text("PasswordAuthentication yes\nPort 22")  # 沒有 Match、最後一行沒換行
    assert run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca"))).returncode == 0
    lines = cfg(box).splitlines()
    assert "Port 22" in lines and lines.index("Port 22") < lines.index("Match User claude-ro,claude-rw")
    assert lines[-2] == "Match all"


def test_symlinked_config_survives_failed_check(box, tmp_path):
    env = _sshd_env(tmp_path)
    real = tmp_path / "real_sshd_config"
    broken = "PasswordAuthentication yes\nBogusDirective yes\n"
    real.write_text(broken)
    (box / "etc/ssh/sshd_config").unlink()
    (box / "etc/ssh/sshd_config").symlink_to(real)
    r = run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca")), env=env)
    assert r.returncode != 0 and "自動還原" in r.stderr
    assert real.read_text() == broken                                   # 不能被清成空檔
    assert (box / "etc/ssh/sshd_config").is_symlink()
    bk = list((box / "root").glob("backup-rt-ssh-ca-*/sshd_config"))[0]
    assert not bk.is_symlink() and bk.read_text() == broken             # 備份是內容，不是連結


@pytest.mark.parametrize("drop", ["# <<< roundtable-ssh-ca 全域 <<<", "# >>> roundtable-ssh-ca 帳號", "# <<< roundtable-ssh-ca 帳號 <<<"])
@pytest.mark.parametrize("cmd", ["install", "rollback"])
def test_unbalanced_markers_refused(box, tmp_path, drop, cmd):
    ca = _keygen(tmp_path / "ca")
    run(box, "install", "--name", "w680", "--ca", str(ca))
    damaged = "\n".join(x for x in cfg(box).splitlines() if not x.startswith(drop)) + "\n"
    (box / "etc/ssh/sshd_config").write_text(damaged, encoding="utf-8")
    r = run(box, *(["install", "--name", "w680", "--ca", str(ca)] if cmd == "install" else ["rollback"]))
    assert r.returncode != 0 and "不成對" in r.stderr
    assert cfg(box) == damaged                                          # 一個字都沒動（以前會把後面整份設定刪掉）


@pytest.mark.parametrize("cmd", ["install", "rollback"])
def test_markers_in_wrong_order_refused(box, tmp_path, cmd):
    ca = _keygen(tmp_path / "ca")
    run(box, "install", "--name", "w680", "--ca", str(ca))
    lines = cfg(box).splitlines()
    end = lines.pop(lines.index("# <<< roundtable-ssh-ca 全域 <<<"))
    damaged = "\n".join([end] + lines + ["Port 2200", "AllowUsers admin"]) + "\n"   # 尾標記跑到頭標記前面
    (box / "etc/ssh/sshd_config").write_text(damaged, encoding="utf-8")
    r = run(box, *(["install", "--name", "w680", "--ca", str(ca)] if cmd == "install" else ["rollback"]))
    assert r.returncode != 0 and cfg(box) == damaged


def test_crlf_after_install_still_one_block(box, tmp_path):
    ca = _keygen(tmp_path / "ca")
    run(box, "install", "--name", "w680", "--ca", str(ca))
    once = cfg(box)
    (box / "etc/ssh/sshd_config").write_bytes(once.encode().replace(b"\n", b"\r\n"))    # 之後被人存成 Windows 換行
    assert run(box, "install", "--name", "w680", "--ca", str(ca)).returncode == 0
    assert cfg(box) == once and cfg(box).count("Match User claude-ro,claude-rw") == 1
    assert run(box, "rollback").returncode == 0 and "roundtable-ssh-ca" not in cfg(box)


@pytest.mark.parametrize("line", [
    "Match Address 192.0.2.0/24", "Match=User bob", '"Match" User bob', "Match all", "Match Group ops",
    "Match User *", "Match User claude-*", "Match User bob,!alice", "Match User claude-ro", "Match User bob,claude-rw", "Match User Claude-RO",
    "Match User bob Address 192.0.2.0/24", "Match User bob # x", 'Match User "claude-ro"', "Match User bob, claude-ro", "Match User",
    "Match User bob\n    X11Forwarding no\nMatch Address 192.0.2.0/24",
])
def test_included_file_with_match_refused(box, tmp_path, line):
    d = box / "etc/ssh/sshd_config.d"
    d.mkdir()
    (d / "x.conf").write_text(f"{line}\n    AuthorizedKeysFile .ssh/authorized_keys\n")
    r = run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca")))
    assert r.returncode != 0 and "x.conf" in r.stderr and cfg(box) == ORIG
    assert not (box / "etc/ssh/roundtable_ca.pub").exists()             # 什麼都還沒改
    (d / "x.conf").write_text("PasswordAuthentication no\n# Match 只出現在註解裡不算\n")
    assert run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca2"))).returncode == 0


@pytest.mark.parametrize("line", ["Match=User bob", '"Match" User bob', "\tMATCH user bob"])
def test_block_goes_before_odd_match_spellings(box, tmp_path, line):
    (box / "etc/ssh/sshd_config").write_text(f"PasswordAuthentication yes\n{line}\n    X11Forwarding yes\n")
    assert run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca"))).returncode == 0
    lines = cfg(box).splitlines()
    assert lines.index("Match User claude-ro,claude-rw") < lines.index(line)


def test_deny_files_without_trailing_newline(box, tmp_path):
    (box / "etc/cron.deny").write_text("mallory")
    run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca")))
    assert (box / "etc/cron.deny").read_text().split() == ["mallory", "claude-ro", "claude-rw"]


def test_ca_file_odd_shapes(box, tmp_path):
    old, new = _keygen(tmp_path / "old"), _keygen(tmp_path / "new")
    run(box, "install", "--name", "w680", "--ca", str(old))
    cafile = box / "etc/ssh/roundtable_ca.pub"
    cafile.write_text(old.read_text().strip())                          # 最後一行沒有換行
    assert f"ca_trusted={_fp(old)}" in run(box, "check").stdout
    assert run(box, "add-ca", "--ca", str(new)).returncode == 0
    assert cafile.read_text() == old.read_text() + new.read_text()      # 沒有黏在同一行
    cafile.write_text(old.read_text() + old.read_text())                # 同一顆章寫了兩行
    r = run(box, "drop-ca", "--fingerprint", _fp(old))
    assert r.returncode != 0 and "最後一顆" in r.stderr and cafile.read_text().strip()


def test_crlf_ca_file_cleaned(box, tmp_path):
    ca = _keygen(tmp_path / "ca")
    crlf = tmp_path / "crlf.pub"
    crlf.write_bytes(ca.read_bytes().replace(b"\n", b"\r\n"))
    assert run(box, "install", "--name", "w680", "--ca", str(crlf)).returncode == 0
    assert b"\r" not in (box / "etc/ssh/roundtable_ca.pub").read_bytes()


def test_crlf_sshd_config_cleaned(box, tmp_path):
    env = _sshd_env(tmp_path)
    (box / "etc/ssh/sshd_config").write_bytes(b"PasswordAuthentication yes\r\nMatch Group admins\r\n    X11Forwarding yes\r\n")
    assert run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca")), version="", env=env).returncode == 0
    assert "Match User claude-ro,claude-rw" in cfg(box)


@pytest.mark.parametrize("args", [["install", "--name"], ["install", "--ca"], ["drop-ca", "--fingerprint"], ["add-ca", "--ca"]])
def test_option_without_value_says_so(box, args):
    r = run(box, *args)
    assert r.returncode != 0 and "後面要接一個值" in r.stderr


def test_cleanup_kills_orphans_without_session(box, tmp_path):
    run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca")))
    clean = (box / "usr/local/sbin/roundtable-ssh-cleanup").read_text()
    assert "root:sshd|root:sshd-session)" in clean and '"$live" -eq 0' in clean   # 連線只認上一層是 root 的 sshd（新版叫 sshd-session）
    assert subprocess.run(["sh", "-n", str(box / "usr/local/sbin/roundtable-ssh-cleanup")]).returncode == 0


# ── 自動審查抓到的 ──

def test_failed_reinstall_restores_ca_and_principals(box, tmp_path):
    env = _sshd_env(tmp_path)
    old, new = _keygen(tmp_path / "old"), _keygen(tmp_path / "new")
    (box / "etc/ssh/sshd_config").write_text("PasswordAuthentication yes\n")
    assert run(box, "install", "--name", "w680", "--ca", str(old), version="", env=env).returncode == 0
    with open(box / "etc/ssh/sshd_config", "a") as f:
        f.write("BogusDirective yes\n")                                  # 之後有人把設定改壞
    snap = {p: (box / p).read_text() for p in ("etc/ssh/sshd_config", "etc/ssh/roundtable_ca.pub",
                                               "etc/ssh/principals/claude-ro", "etc/ssh/principals/claude-rw")}
    r = run(box, "install", "--name", "othername", "--ca", str(new), "--modes", "ro", version="", env=env)
    assert r.returncode != 0 and "放回動手前" in r.stderr
    for p, text in snap.items():                                         # 章沒多一顆、主體沒被改名、rw 的主體檔沒被刪
        assert (box / p).read_text() == text, p


def test_failed_first_install_leaves_nothing(box, tmp_path):
    env = _sshd_env(tmp_path)
    (box / "etc/ssh/sshd_config").write_text("BogusDirective yes\n")
    assert run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca")), version="", env=env).returncode != 0
    assert cfg(box) == "BogusDirective yes\n"
    assert not (box / "etc/ssh/roundtable_ca.pub").exists() and not (box / "etc/ssh/principals/claude-ro").exists()


def test_backups_never_collide(box, tmp_path):
    ca = _keygen(tmp_path / "ca")
    for _ in range(4):                                                   # 同一秒內連跑也各有各的資料夾
        assert run(box, "install", "--name", "w680", "--ca", str(ca)).returncode == 0
    dirs = list((box / "root").glob("backup-rt-ssh-ca-*"))
    assert len(dirs) == 4 and sorted(d.name for d in dirs)[0] != sorted(d.name for d in dirs)[1]
    assert min(dirs, key=lambda d: d.stat().st_mtime_ns).joinpath("sshd_config").read_text() == ORIG


def test_systemd_timer_instead_of_cron(box, tmp_path):
    r = run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca")), env={"RT_ENROLL_SCHED": "systemd"})
    assert r.returncode == 0
    unit = box / "etc/systemd/system"
    assert "OnUnitActiveSec=5min" in (unit / "roundtable-ssh-cleanup.timer").read_text()
    assert "ExecStart=/usr/local/sbin/roundtable-ssh-cleanup" in (unit / "roundtable-ssh-cleanup.service").read_text()
    assert not (box / "etc/cron.d/roundtable-ssh-cleanup").exists()
    assert run(box, "rollback").returncode == 0 and not (unit / "roundtable-ssh-cleanup.timer").exists()


def test_no_scheduler_refused(box, tmp_path):
    r = run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca")), env={"RT_ENROLL_SCHED": "none"})
    assert r.returncode != 0 and "cron" in r.stderr and cfg(box) == ORIG and not list((box / "root").glob("*"))


def test_cleanup_live_session_logic_with_fake_ps(box, tmp_path):
    """清場腳本的判斷，用假的 ps／id 餵各種情況：新舊版 sshd 的連線不能被誤殺，假冒的 sshd、登出後的殘留要殺。"""
    run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca")))
    clean = box / "usr/local/sbin/roundtable-ssh-cleanup"
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    killed = tmp_path / "killed"

    def scenario(guest_rows, parents):
        """guest_rows: [(etimes, ppid, comm)]；parents: {pid: "user comm"}"""
        killed.write_text("")
        (bindir / "id").write_text("#!/bin/sh\necho 2101\n")
        (bindir / "loginctl").write_text("#!/bin/sh\nexit 0\n")
        (bindir / "systemctl").write_text("#!/bin/sh\nexit 0\n")
        (bindir / "pkill").write_text(f"#!/bin/sh\necho \"$@\" >> {killed}\n")
        ps = ["#!/bin/sh", 'case "$*" in']
        ps.append('  *"etimes= -u claude-ro"*) printf \'%s\\n\' ' + " ".join(f"'{e}'" for e, _, _ in guest_rows) + " ;;")
        ps.append('  *"ppid=,comm= -u claude-ro"*) printf \'%s\\n\' ' + " ".join(f"'{pp} {c}'" for _, pp, c in guest_rows) + " ;;")
        for pid, row in parents.items():
            ps.append(f'  *"-p {pid}"*) echo "{row}" ;;')
        ps += ["  *) exit 1 ;;", "esac"]
        (bindir / "ps").write_text("\n".join(ps) + "\n")
        for f in bindir.iterdir():
            f.chmod(0o755)
        subprocess.run(["sh", str(clean)], env={"PATH": f"{bindir}:/usr/bin:/bin"}, check=True)
        return "claude-ro" in killed.read_text()

    assert not scenario([(30, 100, "sshd"), (25, 200, "bash")], {100: "root sshd"})                  # 舊版 sshd 的連線：留
    assert not scenario([(30, 100, "sshd-session"), (25, 200, "bash")], {100: "root sshd-session"})  # 9.8 以後：留
    assert scenario([(30, 1, "sshd"), (25, 1, "sleep")], {1: "root systemd"})                        # 假冒的 sshd、上一層不是 sshd：殺
    assert scenario([(30, 100, "sshd")], {100: "claude-ro sshd"})                                    # 上一層是訪客自己的 sshd：殺
    assert scenario([(30, 1, "sleep")], {1: "root init"})                                            # 登出後殘留：殺
    assert scenario([(1300, 100, "sshd"), (5, 200, "bash")], {100: "root sshd"})                     # 連線超過 20 分鐘：殺


def test_backup_failure_aborts_before_any_change(box, tmp_path):
    bindir = tmp_path / "stub"
    bindir.mkdir()
    (bindir / "cp").write_text("#!/bin/sh\nexit 1\n")                  # 備份抄不成（例如磁碟滿）
    (bindir / "cp").chmod(0o755)
    env = {"PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}
    r = run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca")), env=env)
    assert r.returncode != 0 and "備份沒有做成" in r.stderr
    assert cfg(box) == ORIG and not (box / "etc/ssh/roundtable_ca.pub").exists()


def test_accounts_not_locked_with_bang():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "usermod -p '*'" in text                                     # 沒開 PAM 的 sshd 會拒絕密碼欄以 ! 開頭的帳號
    assert 'crontab -r -u "$u"' in text                                 # 既有帳號以前排的工作要清掉
    install = text[text.index("cmd_install()"):text.index("cmd_add_ca()")]
    assert "passwd -l" not in install


@pytest.mark.parametrize("line", ["Match User tunnel-bot", "  match user bob,web_1\r", "\tMATCH USER a.b"])
def test_included_match_for_other_named_users_allowed(box, tmp_path, line):
    """片段只管別的、寫死名字的帳號（例如反向代理的通道帳號）：套不到訪客，照裝，而且片段一個字都不動。"""
    d = box / "etc/ssh/sshd_config.d"
    d.mkdir()
    frag = f"{line}\n    PermitOpen 127.0.0.1:9119\n    AllowTcpForwarding local\n"
    (d / "x.conf").write_bytes(frag.encode())
    r = run(box, "install", "--name", "vm213", "--ca", str(_keygen(tmp_path / "ca")))
    assert r.returncode == 0, r.stderr
    assert (d / "x.conf").read_bytes() == frag.encode()
    assert "Match User claude-ro,claude-rw" in cfg(box)


def test_nested_include_with_match_refused(box, tmp_path):
    d = box / "etc/ssh/sshd_config.d"
    d.mkdir()
    (d / "x.conf").write_text("Include /etc/ssh/more/*.conf\n")
    more = box / "etc/ssh/more"
    more.mkdir()
    (more / "deep.conf").write_text("Match Address 10.0.0.0/8\n    AuthorizedKeysFile .ssh/authorized_keys\n")
    r = run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca")))
    assert r.returncode != 0 and "deep.conf" in r.stderr and cfg(box) == ORIG
    (more / "deep.conf").write_text("Include /etc/ssh/more/*.conf\n")    # 自己引用自己：不能跑不完
    r = run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca2")))
    assert r.returncode != 0 and "8 層" in r.stderr and cfg(box) == ORIG


def test_guest_block_closes_key_command(box, tmp_path):
    assert run(box, "install", "--name", "w680", "--ca", str(_keygen(tmp_path / "ca"))).returncode == 0
    block = cfg(box).split("Match User")[1]
    assert "AuthorizedKeysCommand none" in block and "AuthorizedPrincipalsCommand none" in block


def test_failed_reinstall_keeps_old_cleanup_policy(box, tmp_path):
    ca = _keygen(tmp_path / "ca")
    assert run(box, "install", "--name", "w680", "--ca", str(ca), "--max-session", "120").returncode == 0
    script = box / "usr/local/sbin/roundtable-ssh-cleanup"
    cron = box / "etc/cron.d/roundtable-ssh-cleanup"
    before, cron_before = script.read_text(), cron.read_text()
    bindir = tmp_path / "stub"
    bindir.mkdir()
    real = shutil.which("chmod")
    (bindir / "chmod").write_text(f'#!/bin/sh\n[ "$1" = 644 ] && exit 1\nexec {real} "$@"\n')   # 寫排程檔那一步失敗
    (bindir / "chmod").chmod(0o755)
    env = {"PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}
    r = run(box, "install", "--name", "w680", "--ca", str(ca), "--max-session", "5", env=env)
    assert r.returncode != 0
    assert script.read_text() == before and "120 * 60" in before and cron.read_text() == cron_before


def test_rollback_skips_incomplete_backup(box, tmp_path):
    ca = _keygen(tmp_path / "ca")
    assert run(box, "install", "--name", "w680", "--ca", str(ca)).returncode == 0
    bindir = tmp_path / "stub"
    bindir.mkdir()
    (bindir / "cp").write_text("#!/bin/sh\nexit 1\n")
    (bindir / "cp").chmod(0o755)
    env = {"PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}
    assert run(box, "install", "--name", "w680", "--ca", str(ca), env=env).returncode != 0
    base = box / "root"
    left = [d for d in base.iterdir() if d.name.startswith("backup-rt-ssh-ca-")]
    assert len(left) == 1 and (left[0] / ".complete").exists()          # 失敗那次的半套備份不留
    (base / "backup-rt-ssh-ca-29991231-000000-zzzzzz").mkdir()          # 就算留下半套（沒有記號），退回也要找得到好的那份
    r = run(box, "rollback")
    assert r.returncode == 0 and cfg(box) == ORIG, r.stderr


def test_cleanup_never_touches_uid_zero():
    text = SCRIPT.read_text(encoding="utf-8")
    assert '[ "\\$uid" -ne 0 ] || continue' in text
    assert 'for u in "${USER_OF[ro]}" "${USER_OF[rw]}"; do   # 兩個都查' in text


def test_add_and_drop_account(box, tmp_path):
    ca = _keygen(tmp_path / "ca")
    r = run(box, "add-account", "--name", "vm213", "--account", "hermes")
    assert r.returncode != 0 and "先跑 install" in r.stderr              # 沒接入的機器不給開
    assert run(box, "install", "--name", "vm213", "--ca", str(ca)).returncode == 0
    before = cfg(box)
    r = run(box, "add-account", "--name", "vm213", "--account", "hermes")
    assert r.returncode == 0, r.stderr
    f = box / "etc/ssh/principals/hermes"
    assert f.read_text().splitlines() == ["# roundtable-ssh-ca account", "hermes@vm213"]
    assert cfg(box) == before                                           # sshd 設定一個字都沒動
    assert "account_as=hermes principals=hermes@vm213" in run(box, "check").stdout
    r = run(box, "add-account", "--name", "vm214", "--account", "kei")
    assert r.returncode != 0 and "不一樣" in r.stderr and not (box / "etc/ssh/principals/kei").exists()   # 名字跟 install 不同：不寫
    assert run(box, "drop-account", "--account", "hermes").returncode == 0 and not f.exists()
    assert run(box, "drop-account", "--account", "hermes").returncode == 0   # 重複收回不出錯


@pytest.mark.parametrize("acct", ["root", "toor", "admin", "claude-ro", "claude-rw", "Hermes", "a b", "-x", "../x", ""])
def test_add_account_refuses_bad_names(box, tmp_path, acct):
    assert run(box, "install", "--name", "vm213", "--ca", str(_keygen(tmp_path / "ca"))).returncode == 0
    r = run(box, "add-account", "--name", "vm213", "--account", acct)
    assert r.returncode != 0
    assert sorted(p.name for p in (box / "etc/ssh/principals").iterdir()) == ["claude-ro", "claude-rw"]


def test_add_account_never_overwrites_foreign_file_and_rollback_cleans(box, tmp_path):
    assert run(box, "install", "--name", "vm213", "--ca", str(_keygen(tmp_path / "ca"))).returncode == 0
    d = box / "etc/ssh/principals"
    (d / "alice").write_text("someone-else\n")                           # 別人放的主體檔
    r = run(box, "add-account", "--name", "vm213", "--account", "alice")
    assert r.returncode != 0 and (d / "alice").read_text() == "someone-else\n"
    assert run(box, "drop-account", "--account", "alice").returncode != 0 and (d / "alice").exists()
    assert run(box, "add-account", "--name", "vm213", "--account", "hermes").returncode == 0
    assert run(box, "rollback").returncode == 0
    assert not (d / "hermes").exists() and (d / "alice").exists()        # 自己放的收掉，別人的留著


def test_reinstall_with_new_name_renames_account_principals(box, tmp_path):
    ca = _keygen(tmp_path / "ca")
    assert run(box, "install", "--name", "vm213", "--ca", str(ca)).returncode == 0
    assert run(box, "add-account", "--name", "vm213", "--account", "hermes").returncode == 0
    assert run(box, "install", "--name", "vm999", "--ca", str(ca)).returncode == 0
    assert (box / "etc/ssh/principals/hermes").read_text().splitlines()[1] == "hermes@vm999"   # 舊名字的通行證不再有效


def test_add_account_refuses_symlink(box, tmp_path):
    assert run(box, "install", "--name", "vm213", "--ca", str(_keygen(tmp_path / "ca"))).returncode == 0
    target = tmp_path / "elsewhere"
    (box / "etc/ssh/principals/hermes").symlink_to(target)               # 指到別處的連結（目標不存在）
    assert run(box, "add-account", "--name", "vm213", "--account", "hermes").returncode != 0 and not target.exists()


def test_add_and_drop_admin(box, tmp_path):
    ca = _keygen(tmp_path / "ca")
    r = run(box, "add-admin", "--name", "r740")
    assert r.returncode != 0 and "先跑 install" in r.stderr
    assert run(box, "install", "--name", "r740", "--ca", str(ca)).returncode == 0
    before = cfg(box)
    f = box / "etc/ssh/principals/root"
    r = run(box, "add-admin", "--name", "t140")
    assert r.returncode != 0 and "不一樣" in r.stderr and not f.exists()   # 名字跟 install 不同：不寫
    r = run(box, "add-admin", "--name", "r740")
    assert r.returncode == 0, r.stderr
    assert f.read_text().splitlines() == ["# roundtable-ssh-ca account", "root@r740"]
    assert cfg(box) == before                                           # sshd 設定一個字都沒動
    out = run(box, "check").stdout
    assert "admin=on principals=root@r740" in out and "account_as=root" not in out
    assert run(box, "drop-account", "--account", "root").returncode != 0 and f.exists()   # 收回只走 drop-admin
    assert run(box, "drop-admin").returncode == 0 and not f.exists()
    assert run(box, "drop-admin").returncode == 0
    assert "admin=on" not in run(box, "check").stdout


@pytest.mark.parametrize("prl", ["no", "forced-commands-only", ""])
def test_add_admin_refuses_when_root_login_closed(box, tmp_path, prl):
    assert run(box, "install", "--name", "r740", "--ca", str(_keygen(tmp_path / "ca"))).returncode == 0
    before = cfg(box)
    r = run(box, "add-admin", "--name", "r740", env={"RT_ENROLL_ROOTLOGIN": prl})
    assert r.returncode != 0 and "PermitRootLogin" in r.stderr
    assert not (box / "etc/ssh/principals/root").exists() and cfg(box) == before   # 不寫、也不去改 sshd


def test_add_admin_foreign_file_symlink_rename_and_rollback(box, tmp_path):
    ca = _keygen(tmp_path / "ca")
    assert run(box, "install", "--name", "r740", "--ca", str(ca)).returncode == 0
    f = box / "etc/ssh/principals/root"
    f.write_text("someone-else\n")
    assert "不是這支放的" in run(box, "check").stdout               # 別人放的 root 主體檔：check 要講
    assert run(box, "add-admin", "--name", "r740").returncode != 0 and f.read_text() == "someone-else\n"
    assert run(box, "drop-admin").returncode != 0 and f.exists()        # 別人放的不刪
    f.unlink()
    target = tmp_path / "elsewhere"
    f.symlink_to(target)
    assert run(box, "add-admin", "--name", "r740").returncode != 0 and not target.exists()
    f.unlink()
    assert run(box, "add-admin", "--name", "r740").returncode == 0
    assert run(box, "install", "--name", "r740b", "--ca", str(ca)).returncode == 0   # 改名：主體跟著改
    assert f.read_text().splitlines()[1] == "root@r740b"
    assert run(box, "rollback").returncode == 0 and not f.exists()      # 退回時一併收掉


def test_add_account_still_refuses_root(box, tmp_path):
    assert run(box, "install", "--name", "r740", "--ca", str(_keygen(tmp_path / "ca"))).returncode == 0
    assert run(box, "add-account", "--name", "r740", "--account", "root").returncode != 0
    assert not (box / "etc/ssh/principals/root").exists()


def _reload(tmp_path, *, reload_rc=0, dies=False, killmode="process", restart_rc=0, kills=0):
    """只抽出 reload_sshd，配假的 systemctl 跑：看它什麼時候重啟、什麼時候不敢重啟。"""
    src = SCRIPT.read_text(encoding="utf-8")
    fn = src[src.index("reload_sshd() {"):]
    fn = fn[:fn.index("\n}\n") + 3].replace("/run/systemd/system", str(tmp_path))
    log, dead = tmp_path / "log", tmp_path / "dead"
    stub = f"""
systemctl() {{
  echo "$*" >> {log}
  case "$1" in
    is-active) [[ ! -e {dead} && ${{@: -1}} == ssh ]] ;;
    reload) {f'touch {dead};' if dies or reload_rc else ''} return {reload_rc} ;;
    restart) rm -f {dead}; return {restart_rc} ;;
    show) echo {killmode} ;;
  esac
}}
RELOAD_KILLS={kills}; fake() {{ return 1; }}; sshd_test() {{ return 0; }}; say() {{ echo "$*"; }}; die() {{ echo "DIE $*"; exit 1; }}
"""
    r = subprocess.run(["bash", "-c", "set -euo pipefail\n" + stub + fn + "reload_sshd"], capture_output=True, text=True,
                       env={**os.environ, "RT_ENROLL_SETTLE": "0"})
    return r, log.read_text()


def test_reload_ok_does_not_restart(tmp_path):
    r, log = _reload(tmp_path)
    assert r.returncode == 0 and "已重新載入" in r.stdout and "restart" not in log


@pytest.mark.parametrize("kw", [{"reload_rc": 1}, {"dies": True}])
def test_reload_dies_then_restarts(tmp_path, kw):
    r, log = _reload(tmp_path, **kw)
    assert r.returncode == 0 and "改用重啟" in r.stdout and "restart ssh" in log


def test_no_auto_restart_when_it_would_cut_connections(tmp_path):
    r, log = _reload(tmp_path, reload_rc=1, killmode="control-group")
    assert r.returncode != 0 and "restart" not in log and "切斷" in r.stdout


def test_restart_failure_is_reported(tmp_path):
    r, _ = _reload(tmp_path, reload_rc=1, restart_rc=1)
    assert r.returncode != 0 and "都失敗" in r.stdout


def test_known_bad_reload_goes_straight_to_restart(tmp_path):
    """退回時再叫一次重新載入，只會讓 sshd 再死一次。"""
    r, log = _reload(tmp_path, kills=1)
    assert r.returncode == 0 and "restart ssh" in log and "reload ssh" not in log


@pytest.mark.parametrize("other_error", [False, True])
def test_missing_run_sshd_is_not_a_config_error(tmp_path, other_error):
    """服務停下來時 /run/sshd 會被收走：補回來再檢查；設定真的壞掉照樣不過。"""
    src = SCRIPT.read_text(encoding="utf-8")
    fn = src[src.index("sshd_test() {"):]
    d = tmp_path / "run-sshd"
    fn = fn[:fn.index("\n}\n") + 3].replace("/run/sshd", str(d))
    stub = f"""
fake() {{ return 1; }}
sshd() {{ [[ -d {d} ]] || {{ echo "Missing privilege separation directory: {d}"; return 255; }}; {'echo Bad configuration; return 255' if other_error else 'return 0'}; }}
"""
    r = subprocess.run(["bash", "-c", "set -euo pipefail\nSSHD_CONFIG=x\n" + stub + fn + "sshd_test"], capture_output=True, text=True)
    assert (r.returncode != 0) == other_error and ("Bad configuration" in r.stderr) == other_error
