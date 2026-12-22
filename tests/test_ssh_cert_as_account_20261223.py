"""一次性 SSH 憑證的第三種模式 as-<帳號>（2026-12-23）：用那台既有的帳號登入（給人、或要用服務帳號身分做事時）。
- 權限表寫 "as-hermes" 才領得到；主體是 <主機>-as-<帳號>，來源限制照樣寫進憑證
- root 與兩個訪客帳號不能走這條；寫法不對整份權限表停用
"""
import json
import shutil
import subprocess

import pytest

import ssh_certs

pytestmark = pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="需要 ssh-keygen")

ACL = {"max_minutes": 15, "hosts": {"vm213": {"from": "192.0.2.30/32"}},
       "grants": {"lh-x3d": {"vm213": ["as-hermes"]}, "claude-mini": {"vm213": ["ro"]}}}


def _keygen(path):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)
    return (path.parent / (path.name + ".pub")).read_text().strip()


@pytest.fixture
def ca(tmp_path, monkeypatch):
    _keygen(tmp_path / "ca_key")
    monkeypatch.setenv("RT_SSH_CA_KEY", str(tmp_path / "ca_key"))
    monkeypatch.setenv("RT_SSH_ACL", str(tmp_path / "acl.json"))
    ssh_certs._recent.clear()
    (tmp_path / "acl.json").write_text(json.dumps(ACL), encoding="utf-8")
    return tmp_path


def test_issue_as_account(ca, tmp_path):
    out = ssh_certs.issue("lh-x3d", "vm213", _keygen(tmp_path / "k"), "as-hermes", 5, "登入 agy")
    assert out["principal"] == "vm213-as-hermes" and out["mode"] == "as-hermes"
    p = tmp_path / "c-cert.pub"
    p.write_text(out["cert"] + "\n")
    info = subprocess.run(["ssh-keygen", "-L", "-f", str(p)], capture_output=True, text=True, check=True).stdout
    assert "vm213-as-hermes" in info and "source-address 192.0.2.30/32" in info
    assert "vm213-ro" not in info and "vm213-rw" not in info         # 只有這一個主體


@pytest.mark.parametrize("who,mode", [
    ("lh-x3d", "ro"), ("lh-x3d", "rw"),          # 只給了 as-hermes，訪客帳號領不到
    ("lh-x3d", "as-kei"),                        # 別的帳號領不到
    ("claude-mini", "as-hermes"),                # 只有唯讀的人領不到
])
def test_not_granted_is_denied(ca, tmp_path, who, mode):
    with pytest.raises(ssh_certs.CertError, match="沒有授權"):
        ssh_certs.issue(who, "vm213", _keygen(tmp_path / "k"), mode, 5, "x")


@pytest.mark.parametrize("mode", ["as-root", "as-toor", "as-admin", "as-claude-ro", "as-claude-rw", "as-", "as--x",
                                  "as-a b", "as-a,b", "as-" + "a" * 33, "admin", "as-hermes\nroot"])
def test_bad_modes_refused_everywhere(ca, tmp_path, mode):
    assert not ssh_certs.mode_ok(mode)
    with pytest.raises(ssh_certs.CertError):                         # 就算有人把它寫進權限表，整份也先停用
        bad = json.loads(json.dumps(ACL))
        bad["grants"]["lh-x3d"]["vm213"] = [mode]
        (ca / "acl.json").write_text(json.dumps(bad), encoding="utf-8")
        ssh_certs.load_acl(str(ca / "acl.json"))
    (ca / "acl.json").write_text(json.dumps(ACL), encoding="utf-8")
    with pytest.raises(ssh_certs.CertError):
        ssh_certs.issue("lh-x3d", "vm213", _keygen(tmp_path / "k"), mode, 5, "x")


def test_plain_modes_unchanged():
    assert ssh_certs.mode_ok("ro") and ssh_certs.mode_ok("rw") and ssh_certs.mode_ok("as-hermes")
    assert not ssh_certs.mode_ok("as-hermes\n") and not ssh_certs.mode_ok("as-A")   # 沒先整理過的寫法不收
