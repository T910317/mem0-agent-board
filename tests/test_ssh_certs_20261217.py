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
           "hosts": {"w680": {"from": "192.168.100.99/32"}},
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
    assert "source-address 192.168.100.99/32" in info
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
    assert "b3BlbnNzaC1rZXktdjE" not in str(e.value) and not db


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
