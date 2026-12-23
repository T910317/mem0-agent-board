"""一次性 SSH 憑證的第三種模式 as-<帳號>（2026-12-23）：用那台既有的帳號登入（給人、或要用服務帳號身分做事時）。
- 權限表寫 "as-hermes" 才領得到；主體是 <帳號>@<主機>，來源限制照樣寫進憑證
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
    assert out["principal"] == "hermes@vm213" and out["mode"] == "as-hermes"
    p = tmp_path / "c-cert.pub"
    p.write_text(out["cert"] + "\n")
    info = subprocess.run(["ssh-keygen", "-L", "-f", str(p)], capture_output=True, text=True, check=True).stdout
    assert "hermes@vm213" in info and "source-address 192.0.2.30/32" in info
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
                                  "as-a b", "as-a,b", "as-" + "a" * 33, "administrator", "as-hermes\nroot"])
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


def test_principals_cannot_collide(ca, tmp_path):
    """主機名、帳號名都能有減號：不同的（主機、帳號）不能簽出同一個主體，也不能撞到訪客帳號的主體。"""
    acl = {"max_minutes": 15, "hosts": {},
           "grants": {"x": {"a-as-b": ["as-c", "ro"], "a": ["as-b-as-c", "as-b-ro", "ro", "rw"], "a-as-b-as-c": ["ro"]}}}
    (ca / "acl.json").write_text(json.dumps(acl), encoding="utf-8")
    seen = {}
    for host, modes in acl["grants"]["x"].items():
        for mode in modes:
            ssh_certs._recent.clear()
            p = ssh_certs.issue("x", host, _keygen(tmp_path / f"k{len(seen)}"), mode, 5, "t")["principal"]
            assert p not in seen, f"{(host, mode)} 和 {seen.get(p)} 簽出同一個主體 {p}"
            seen[p] = (host, mode)
    assert seen["c@a-as-b"] == ("a-as-b", "as-c") and seen["b-as-c@a"] == ("a", "as-b-as-c")
    assert all(("@" in p) == m.startswith("as-") for p, (_h, m) in seen.items())
