"""一次性 SSH 鑰匙（2026-12-17）：
- 沒有 CA 鑰匙或權限表＝功能關著
- 權限表沒授權（別台、別的模式、別的身分）一律拒，錯誤裡列出自己能領什麼，但不引用輸入原文
- 簽出來的憑證：只有一個主體 <主機>-<模式>、時效被權限表上限截斷、只留 permit-pty、有來源位址限制就帶上
- 給私鑰一律拒收、不存不回顯；每次簽發留一筆稽核紀錄
"""
import datetime as dt
import json
import shutil
import subprocess
import uuid

import pytest

import server
import ssh_certs

pytestmark = pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="需要 ssh-keygen")

FAKE_PRIV = ("-----BEGIN OPENSSH PRIVATE KEY-----\n"
             "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW\n"
             "-----END OPENSSH PRIVATE KEY-----")


def _keygen(path):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)
    return (path.parent / (path.name + ".pub")).read_text().strip()


@pytest.fixture
def ca(tmp_path, monkeypatch):
    _keygen(tmp_path / "ca_key")
    acl = {"max_minutes": 15,
           "hosts": {"w680": {"from": "192.0.2.99/32"}},
           "grants": {"claude": {"w680": ["ro"], "r740": ["ro", "rw"]}, "codex": {"w680": "rw"}}}
    (tmp_path / "acl.json").write_text(json.dumps(acl), encoding="utf-8")
    monkeypatch.setenv("RT_SSH_CA_KEY", str(tmp_path / "ca_key"))
    monkeypatch.setenv("RT_SSH_ACL", str(tmp_path / "acl.json"))
    ssh_certs._recent.clear()
    return tmp_path


@pytest.fixture
def db(monkeypatch):
    rows = []

    def add(uid, agent_id, text, md):
        r = {"id": str(uuid.uuid4()), "user_id": uid, "agent_id": agent_id, "memory": text, "metadata": dict(md),
             "created_at": dt.datetime.now(dt.timezone.utc).isoformat()}
        rows.append(r)
        return r

    monkeypatch.setattr(server, "_st_add", add)
    yield rows


def _as(who, fn, *a, **k):
    tok = server.current_agent.set(who)
    try:
        return fn(*a, **k)
    finally:
        server.current_agent.reset(tok)


def _inspect(cert_text, tmp_path):
    p = tmp_path / "x-cert.pub"
    p.write_text(cert_text + "\n")
    return subprocess.run(["ssh-keygen", "-L", "-f", str(p)], capture_output=True, text=True, check=True).stdout


def test_disabled_without_files(tmp_path, monkeypatch):
    monkeypatch.setenv("RT_SSH_CA_KEY", str(tmp_path / "nope"))
    monkeypatch.setenv("RT_SSH_ACL", str(tmp_path / "nope.json"))
    pub = _keygen(tmp_path / "k")
    with pytest.raises(ValueError, match="還沒啟用"):
        ssh_certs.issue("claude", "w680", pub)


def test_issue_ro_cert_is_narrow(ca, db, tmp_path):
    pub = _keygen(tmp_path / "agentkey")
    out = _as("claude", server.ssh_cert_request, "W680", pub, "ro", 999, "看 GPU 溫度")
    assert out["principal"] == "w680-ro" and out["valid_minutes"] == 15  # 被權限表上限截斷
    info = _inspect(out["cert"], tmp_path)
    assert "w680-ro" in info and "w680-rw" not in info
    assert "permit-pty" in info
    for banned in ("permit-port-forwarding", "permit-agent-forwarding", "permit-X11-forwarding", "permit-user-rc"):
        assert banned not in info
    assert "source-address 192.0.2.99/32" in info
    assert len(db) == 1 and db[0]["metadata"]["type"] == "sshcert" and db[0]["metadata"]["host"] == "w680"
    assert "看 GPU 溫度" in db[0]["memory"]
    assert pub.split()[1] not in json.dumps(db)  # 公鑰本體不存，只存指紋


def test_cert_signed_by_ca_and_verifies(ca, tmp_path):
    pub = _keygen(tmp_path / "k2")
    out = ssh_certs.issue("codex", "w680", pub, "rw", 5)
    info = _inspect(out["cert"], tmp_path)
    ca_fp = subprocess.run(["ssh-keygen", "-lf", str(ca / "ca_key.pub")], capture_output=True, text=True).stdout.split()[1]
    assert ca_fp in info and "w680-rw" in info


@pytest.mark.parametrize("who,host,mode", [
    ("claude", "w680", "rw"),      # 只有 ro
    ("claude", "mac-mini", "ro"),  # 沒這台
    ("hermes", "w680", "ro"),      # 沒這個身分
    ("claude", "w680", "root"),    # 不存在的模式
])
def test_denied_by_acl(ca, tmp_path, who, host, mode):
    pub = _keygen(tmp_path / "k3")
    with pytest.raises(ValueError) as e:
        ssh_certs.issue(who, host, pub, mode)
    assert pub.split()[1] not in str(e.value)


def test_denied_lists_what_you_can_get(ca, tmp_path):
    pub = _keygen(tmp_path / "k4")
    with pytest.raises(ValueError, match=r"r740\(ro/rw\)"):
        ssh_certs.issue("claude", "mac-mini", pub, "ro")


def test_private_key_refused_without_echo(ca, db):
    with pytest.raises(ValueError) as e:
        _as("claude", server.ssh_cert_request, "w680", FAKE_PRIV)
    assert "b3BlbnNzaC1rZXktdjE" not in str(e.value) and "b3BlbnNzaC1rZXktdjE" not in json.dumps(db)  # 被拒也留紀錄，但不抄內容


def test_reason_that_looks_like_secret_refused(ca, tmp_path):
    pub = _keygen(tmp_path / "k5")
    with pytest.raises(ValueError, match="像鑰匙"):
        ssh_certs.issue("claude", "w680", pub, "ro", 5, "a1B2c3D4e5F6g7H8i9J0kLmNoPqRsTuV")


def test_host_with_user_or_port_refused(ca, tmp_path):
    pub = _keygen(tmp_path / "k6")
    for bad in ("root@w680", "w680:22", "w680/etc"):
        with pytest.raises(ValueError):
            ssh_certs.issue("claude", bad, pub)


def test_rate_limit(ca, tmp_path, monkeypatch):
    monkeypatch.setattr(ssh_certs, "RATE_PER_HOUR", 2)
    pub = _keygen(tmp_path / "k7")
    ssh_certs.issue("claude", "w680", pub)
    ssh_certs.issue("claude", "w680", pub)
    with pytest.raises(ValueError, match="一小時內"):
        ssh_certs.issue("claude", "w680", pub)


def test_acl_reloaded_each_time(ca, tmp_path):
    pub = _keygen(tmp_path / "k8")
    ssh_certs.issue("claude", "w680", pub)
    (ca / "acl.json").write_text(json.dumps({"grants": {}}), encoding="utf-8")  # 使用者收回權限，不用重開
    with pytest.raises(ValueError, match="沒有授權"):
        ssh_certs.issue("claude", "w680", pub)


def test_bad_acl_file(ca, tmp_path):
    (ca / "acl.json").write_text("{not json", encoding="utf-8")
    pub = _keygen(tmp_path / "k9")
    with pytest.raises(ValueError, match="權限表"):
        ssh_certs.issue("claude", "w680", pub)


def test_bad_ca_key_no_detail(ca, tmp_path):
    (ca / "ca_key").write_text("garbage", encoding="utf-8")
    pub = _keygen(tmp_path / "k10")
    with pytest.raises(ValueError, match="CA 鑰匙"):
        ssh_certs.issue("claude", "w680", pub)


def _write_acl(ca, acl):
    (ca / "acl.json").write_text(json.dumps(acl), encoding="utf-8")


def test_from_with_spaces_still_enforced(ca, tmp_path):
    _write_acl(ca, {"hosts": {"w680": {"from": "192.0.2.99/32, 10.0.0.1"}}, "grants": {"claude": {"w680": ["ro"]}}})
    pub = _keygen(tmp_path / "s1")
    info = _inspect(ssh_certs.issue("claude", "w680", pub)["cert"], tmp_path)
    assert "source-address 192.0.2.99/32,10.0.0.1/32" in info


@pytest.mark.parametrize("acl", [
    {"hosts": {"w680": "1.2.3.4/32"}, "grants": {"claude": {"w680": ["ro"]}}},             # 值不是物件
    {"hosts": {"w680": {"from": ["1.2.3.4/32"]}}, "grants": {"claude": {"w680": ["ro"]}}},  # from 是 list
    {"hosts": {"w680": {"from": "not-an-ip"}}, "grants": {"claude": {"w680": ["ro"]}}},     # from 解析不過
    {"hosts": {"w680": {"from": ""}}, "grants": {"claude": {"w680": ["ro"]}}},              # from 空的
    {"hosts": {"w680": {"from": "1.2.3.4/32"}, "W680": {}}, "grants": {"claude": {"w680": ["ro"]}}},  # 正規化後重名
    {"hosts": {"192.168.001.1": {}}, "grants": {"claude": {"w680": ["ro"]}}},               # 不合法主機名
    {"grants": {"claude": {"w680": ["ro"], "W680.": ["rw"]}}},                              # grants 主機重名
    {"grants": {"claude": {"w680": ["ro"]}, "Claude": {"w680": ["rw"]}}},                   # 身分重名
    {"grants": {"claude": {"w680": ["ro", "admin"]}}},                                      # 不認得的模式
    {"grants": [{"claude": {"w680": ["ro"]}}]},                                             # grants 是 list
    {"max_minutes": "abc", "grants": {"claude": {"w680": ["ro"]}}},
])
def test_malformed_acl_fails_closed(ca, tmp_path, acl):
    _write_acl(ca, acl)
    pub = _keygen(tmp_path / "s2")
    with pytest.raises(ValueError, match="權限表"):
        ssh_certs.issue("claude", "w680", pub)


def test_mode_case_and_minutes(ca, tmp_path):
    pub = _keygen(tmp_path / "s3")
    assert ssh_certs.issue("claude", "w680", pub, "RO")["mode"] == "ro"
    with pytest.raises(ValueError, match="至少 1"):
        ssh_certs.issue("claude", "w680", pub, "ro", -5)


def test_ipv6_host(ca, tmp_path):
    _write_acl(ca, {"grants": {"claude": {"2001:db8::1": ["ro"]}}})
    pub = _keygen(tmp_path / "s4")
    out = ssh_certs.issue("claude", "[2001:DB8:0::1]", pub)
    assert out["principal"] == "2001:db8::1-ro"


def test_bad_pubkey_does_not_use_quota(ca, tmp_path, monkeypatch):
    monkeypatch.setattr(ssh_certs, "RATE_PER_HOUR", 1)
    with pytest.raises(ValueError):
        ssh_certs.issue("claude", "w680", "ssh-ed25519 !!!notbase64")
    ssh_certs.issue("claude", "w680", _keygen(tmp_path / "s5"))


@pytest.mark.parametrize("acl", [
    {"hosts": {"w680": {"From": "10.0.0.1/32"}}, "grants": {"claude": {"w680": ["ro"]}}},   # 欄位大小寫打錯
    {"host": {"w680": {"from": "10.0.0.1/32"}}, "grants": {"claude": {"w680": ["ro"]}}},    # 頂層打錯
    {"hosts": [], "grants": {"claude": {"w680": ["ro"]}}},
    {"hosts": {"192.0.2.69": {"from": "10.0.0.1/32"}}, "grants": {"claude": {"w680": ["ro"]}}},  # 對不上
    {"max_minutes": 1e999, "grants": {"claude": {"w680": ["ro"]}}},
    {"max_minutes": 0, "grants": {"claude": {"w680": ["ro"]}}},
    {"max_minutes": 61, "grants": {"claude": {"w680": ["ro"]}}},
    {"max_minutes": True, "grants": {"claude": {"w680": ["ro"]}}},
])
def test_typos_fail_closed(ca, tmp_path, acl):
    (ca / "acl.json").write_text(json.dumps(acl), encoding="utf-8")
    pub = _keygen(tmp_path / "t1")
    with pytest.raises(ValueError, match="權限表"):
        ssh_certs.issue("claude", "w680", pub)


def test_denied_requests_count_toward_rate(ca, tmp_path, monkeypatch):
    monkeypatch.setattr(ssh_certs, "RATE_PER_HOUR", 2)
    pub = _keygen(tmp_path / "t2")
    for _ in range(2):
        with pytest.raises(ValueError, match="沒有授權"):
            ssh_certs.issue("claude", "mac-mini", pub)
    with pytest.raises(ValueError, match="一小時內"):
        ssh_certs.issue("claude", "w680", pub)


@pytest.mark.parametrize("text", [
    '{"grants": {"claude": {"w680": ["ro"]}}, "grants": {"claude": {"w680": ["rw"]}}}',
    '{"hosts": {"w680": {"from": "10.0.0.1/32"}}, "hosts": {}, "grants": {"claude": {"w680": ["ro"]}}}',
    '{"max_minutes": 5, "max_minutes": 60, "grants": {"claude": {"w680": ["ro"]}}}',
    '{"grants": {"claude": {"w680": ["ro"], "w680": ["rw"]}}}',
    '{"max_minutes": Infinity, "grants": {"claude": {"w680": ["ro"]}}}',
])
def test_duplicate_keys_fail_closed(ca, tmp_path, text):
    (ca / "acl.json").write_text(text, encoding="utf-8")
    pub = _keygen(tmp_path / "d1")
    with pytest.raises(ValueError, match="權限表"):
        ssh_certs.issue("claude", "w680", pub)


@pytest.mark.parametrize("frm", ["192.0.2.99/2", "0.0.0.0/0", "::/0", "10.0.0.0/8"])
def test_too_wide_from_refused(ca, tmp_path, frm):
    (ca / "acl.json").write_text(json.dumps({"hosts": {"w680": {"from": frm}}, "grants": {"claude": {"w680": ["ro"]}}}),
                                 encoding="utf-8")
    pub = _keygen(tmp_path / "d2")
    with pytest.raises(ValueError, match="權限表"):
        ssh_certs.issue("claude", "w680", pub)


def test_weak_keys_refused(ca, tmp_path):
    subprocess.run(["ssh-keygen", "-q", "-t", "rsa", "-b", "1024", "-N", "", "-f", str(tmp_path / "r1")], check=True)
    with pytest.raises(ValueError, match="RSA"):
        ssh_certs.issue("claude", "w680", (tmp_path / "r1.pub").read_text())
    subprocess.run(["ssh-keygen", "-q", "-t", "rsa", "-b", "3072", "-N", "", "-f", str(tmp_path / "r3")], check=True)
    assert ssh_certs.issue("claude", "w680", (tmp_path / "r3.pub").read_text())["principal"] == "w680-ro"


def test_empty_host_cfg_refused(ca, tmp_path):
    (ca / "acl.json").write_text(json.dumps({"hosts": {"w680": {}}, "grants": {"claude": {"w680": ["ro"]}}}), encoding="utf-8")
    with pytest.raises(ValueError, match="權限表"):
        ssh_certs.issue("claude", "w680", _keygen(tmp_path / "e1"))
