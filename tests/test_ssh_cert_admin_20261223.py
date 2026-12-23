"""一次性 SSH 憑證的管理員等級 admin（2026-12-23，使用者點卡同意：限 PVE 與維運組、5 分鐘）。
- 兩邊都要寫才發：grants 給 "admin"，而且那台在 hosts 裡明寫 "admin": true；只寫一邊整份權限表停用
- 一張最多 5 分鐘（比 max_minutes 小就照 max_minutes）；一定要寫原因；主體是 root@主機
- 沒拿到 admin 的身分照樣領不到；ro／rw／as-帳號不受影響
"""
import json
import shutil
import subprocess

import pytest

import ssh_certs

pytestmark = pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="需要 ssh-keygen")

ACL = {"max_minutes": 15,
       "groups": {"ops": ["codex-mini", "claude-mini"]}, "host_groups": {"pve": ["r740", "t140"]},
       "hosts": {"@pve": {"from": "192.0.2.4/32", "admin": True}, "w680": {"from": "192.0.2.4/32"}},
       "grants": {"@ops": {"@pve": ["ro", "admin"], "w680": ["ro", "rw"]}, "claude-chat": {"@pve": ["ro"]}}}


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


def _acl(ca, acl):
    (ca / "acl.json").write_text(json.dumps(acl), encoding="utf-8")


def _info(tmp_path, out):
    p = tmp_path / "c-cert.pub"
    p.write_text(out["cert"] + "\n")
    return subprocess.run(["ssh-keygen", "-L", "-f", str(p)], capture_output=True, text=True, check=True).stdout


def test_admin_issued_capped_at_five_minutes(ca, tmp_path):
    out = ssh_certs.issue("codex-mini", "r740", _keygen(tmp_path / "k"), "admin", 30, "換掉壞掉的網卡驅動")
    assert out["principal"] == "root@r740" and out["mode"] == "admin" and out["valid_minutes"] == 5
    info = _info(tmp_path, out)
    assert "root@r740" in info and "source-address 192.0.2.4/32" in info
    assert "r740-ro" not in info and "permit-port-forwarding" not in info and "permit-agent-forwarding" not in info


def test_admin_respects_smaller_max_minutes(ca, tmp_path):
    _acl(ca, {**ACL, "max_minutes": 3})
    assert ssh_certs.issue("codex-mini", "t140", _keygen(tmp_path / "k"), "admin", 30, "重開機")["valid_minutes"] == 3


def test_other_modes_keep_their_own_limit(ca, tmp_path):
    assert ssh_certs.issue("codex-mini", "r740", _keygen(tmp_path / "k"), "ro", 30, "看")["valid_minutes"] == 15


@pytest.mark.parametrize("reason", ["", "   ", "\n\t", "\u200b", "\u2060\ufeff", "\x00\x00\x00\x00", "\u3164\u3164\u3164", ".", "...!!", "ab", "修"])
def test_admin_needs_a_reason(ca, tmp_path, reason):
    with pytest.raises(ssh_certs.CertError, match="reason"):
        ssh_certs.issue("codex-mini", "r740", _keygen(tmp_path / "k"), "admin", 5, reason)


@pytest.mark.parametrize("who,host", [
    ("claude-chat", "r740"),      # 這台開放，但這個身分只有唯讀
    ("codex-mini", "w680"),       # 這個身分在別台有 admin，這台沒開放
    ("nobody", "r740"),
])
def test_admin_denied_without_grant(ca, tmp_path, who, host):
    with pytest.raises(ssh_certs.CertError):
        ssh_certs.issue(who, host, _keygen(tmp_path / "k"), "admin", 5, "重開機")


@pytest.mark.parametrize("change", [
    {"hosts": {"@pve": {"from": "192.0.2.4/32"}, "w680": {"from": "192.0.2.4/32"}}},           # grants 有、hosts 沒標
    {"hosts": {"@pve": {"from": "192.0.2.4/32", "admin": "true"}, "w680": {"from": "192.0.2.4/32"}}},   # 加了引號
    {"hosts": {"@pve": {"from": "192.0.2.4/32", "admin": 1}, "w680": {"from": "192.0.2.4/32"}}},
    {"hosts": {"@pve": {"from": "192.0.2.4/32", "admin": False}, "w680": {"from": "192.0.2.4/32"}}},    # 明寫不開卻給了
    {"hosts": {"@pve": {"from": "192.0.2.4/32", "Admin": True}, "w680": {"from": "192.0.2.4/32"}}},     # 大小寫打錯
    {"grants": {"@ops": {"@pve": ["ro", "admin"], "w680": ["ro", "admin"]}}},                   # 多給了一台沒開放的
    {"hosts": {"@pve": {"from": "192.0.2.4/32", "admin": True}, "r740": {"admin": False}, "w680": {"from": "192.0.2.4/32"}}},  # 組說開、自己說不開
    {"host_groups": {"pve": ["r740", "t140"], "old": ["r740"]},
     "hosts": {"@pve": {"from": "192.0.2.4/32", "admin": True}, "@old": {"admin": False}, "w680": {"from": "192.0.2.4/32"}}},  # 兩個組打架
    {"hosts": {"@pve": {"admin": True}, "w680": {"from": "192.0.2.4/32"}}},                     # 開了 admin 卻沒綁來源
])
def test_half_written_admin_disables_whole_table(ca, tmp_path, change):
    _acl(ca, {**ACL, **change})
    with pytest.raises(ssh_certs.CertError, match="整份權限表先停用"):
        ssh_certs.load_acl(str(ca / "acl.json"))
    with pytest.raises(ssh_certs.CertError):                             # 連唯讀也不發
        ssh_certs.issue("codex-mini", "r740", _keygen(tmp_path / "k"), "ro", 5, "x")


def test_host_marked_admin_but_nobody_granted_is_fine(ca, tmp_path):
    _acl(ca, {**ACL, "grants": {"@ops": {"@pve": ["ro"], "w680": ["ro"]}}})
    assert ssh_certs.load_acl(str(ca / "acl.json"))["hosts"]["r740"]["admin"] is True
    with pytest.raises(ssh_certs.CertError, match="沒有授權"):
        ssh_certs.issue("codex-mini", "r740", _keygen(tmp_path / "k"), "admin", 5, "重開機")


def test_check_guard_holds_even_if_table_object_is_inconsistent():
    """第二道：就算有人直接組出一個 grants 有 admin、hosts 沒標的表，check 也擋。"""
    with pytest.raises(ssh_certs.CertError, match="沒有開放管理員等級"):
        ssh_certs.check({"grants": {"x": {"h": ["admin"]}}, "hosts": {}, "max_minutes": 15}, "x", "h", "admin")


def test_admin_principal_distinct_from_everything_else(ca, tmp_path):
    _acl(ca, {"max_minutes": 15, "hosts": {"a": {"from": "192.0.2.4/32", "admin": True}},
              "grants": {"x": {"a": ["admin", "ro", "rw", "as-hermes"], "root": ["ro"], "a-admin": ["ro"]}}})
    seen = set()
    for host, mode in [("a", "admin"), ("a", "ro"), ("a", "rw"), ("a", "as-hermes"), ("root", "ro"), ("a-admin", "ro")]:
        ssh_certs._recent.clear()
        p = ssh_certs.issue("x", host, _keygen(tmp_path / f"k{len(seen)}"), mode, 5, "重開機")["principal"]
        assert p not in seen
        seen.add(p)
    assert "root@a" in seen and not ssh_certs.mode_ok("as-root")      # as-root 這條路仍然不通


def test_reason_control_chars_never_reach_the_record(ca, tmp_path):
    out = ssh_certs.issue("codex-mini", "r740", _keygen(tmp_path / "k"), "admin", 5, "重開\x00機\u200b ok")
    assert out["reason"] == "重開 機 ok"


def test_admin_true_written_twice_is_fine(ca):
    _acl(ca, {**ACL, "hosts": {"@pve": {"from": "192.0.2.4/32", "admin": True}, "r740": {"admin": True}, "w680": {"from": "192.0.2.4/32"}}})
    assert ssh_certs.load_acl(str(ca / "acl.json"))["hosts"]["r740"]["admin"] is True


def test_admin_cap_and_recheck_in_snapshot_branch(ca, tmp_path, monkeypatch):
    """要先拍快照的那條路：等快照期間的重查，分鐘上限一樣是 5。"""
    monkeypatch.setattr(ssh_certs, "take_snapshot", lambda *a, **k: None, raising=True)
    acl = ssh_certs.load_acl(str(ca / "acl.json"))
    assert ssh_certs._minutes(60, acl, "admin") == 5 and ssh_certs._minutes(60, acl, "rw") == 15
    assert ssh_certs._minutes(60, {**acl, "max_minutes": 2}, "admin") == 2
