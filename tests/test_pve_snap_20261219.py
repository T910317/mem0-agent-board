"""進場前自動拍快照（2026-12-19）：
- 權限表 hosts.<主機>.snapshot 寫錯 → 整份權限表停用
- 有設 snapshot 的主機：先拍快照才簽；拍不成就不簽、不留領證紀錄；沒授權的人叫不動 PVE
- 真的走 HTTPS 跟假 PVE 講話：指紋對才送權杖；等工作跑完；只刪多出來的 rt- 自動快照，手拍的不碰
"""
import hashlib
import http.server
import json
import shutil
import ssl
import subprocess
import threading
import urllib.parse

import pytest

import pve_snap
import server
import ssh_certs

from test_ssh_certs_20261217 import _as, _keygen, ca, db  # noqa: F401（共用夾具）

pytestmark = pytest.mark.skipif(not (shutil.which("ssh-keygen") and shutil.which("openssl")),
                                reason="需要 ssh-keygen 與 openssl")

TOKEN = "rt-snap@pve!kali=0f0e0d0c-0b0a-0908-0706-050403020100"


def _acl(ca_dir, snap):
    acl = {"max_minutes": 15,
           "hosts": {"kali": {"from": "192.0.2.99/32", "snapshot": snap}},
           "grants": {"claude": {"kali": ["ro", "rw"], "w680": ["ro"]}}}
    (ca_dir / "acl.json").write_text(json.dumps(acl), encoding="utf-8")


@pytest.mark.parametrize("bad", [
    {"node": "pve1"},                                # 少 vmid
    {"node": "pve1", "vmid": "111"},                 # vmid 不是整數
    {"node": "pve1", "vmid": 111, "keep": 0},
    {"node": "pve1", "vmid": 111, "keep": True},
    {"node": "../x", "vmid": 111},
    {"node": "pve1", "vmid": 111, "Keep": 5},        # 打錯字的欄位
    "pve1/111",
])
def test_bad_snapshot_cfg_disables_acl(ca, tmp_path, bad):
    _acl(ca, bad)
    with pytest.raises(ValueError, match="整份權限表先停用"):
        ssh_certs.issue("claude", "w680", _keygen(tmp_path / "k"), "ro")


def test_snapshot_taken_before_sign(ca, db, tmp_path, monkeypatch):
    _acl(ca, {"node": "pve1", "vmid": 111})
    seen = []

    def fake(cfg, agent, host, mode, reason):
        seen.append((cfg, agent, host, mode, reason))
        return {"snapshot": "rt-20261219033100-claude", "node": "pve1", "vmid": 111, "pruned": ["rt-old"], "prune_error": ""}

    monkeypatch.setattr(ssh_certs, "take_snapshot", fake)
    out = _as("claude", server.ssh_cert_request, "kali", _keygen(tmp_path / "k"), "rw", 10, "紅隊練習")
    assert seen == [({"node": "pve1", "vmid": 111, "keep": 5}, "claude", "kali", "rw", "紅隊練習")]
    assert out["snapshot"] == "rt-20261219033100-claude" and out["cert"]
    md = db[0]["metadata"]
    assert md["snapshot"] == "rt-20261219033100-claude" and md["vmid"] == 111 and md["snapshots_pruned"] == "rt-old"
    assert "進場前快照" in db[0]["memory"]


def test_no_snapshot_no_cert(ca, db, tmp_path, monkeypatch):
    _acl(ca, {"node": "pve1", "vmid": 111})

    def boom(*a):
        raise pve_snap.SnapError("PVE 拒絕了（HTTP 403）")

    monkeypatch.setattr(ssh_certs, "take_snapshot", boom)
    with pytest.raises(ValueError, match="快照沒拍成，這次不發證"):
        _as("claude", server.ssh_cert_request, "kali", _keygen(tmp_path / "k"), "rw")
    assert db and all(r["metadata"].get("failed") and "serial" not in r["metadata"] for r in db)


def test_unauthorized_cannot_trigger_snapshot(ca, tmp_path, monkeypatch):
    _acl(ca, {"node": "pve1", "vmid": 111})
    called = []
    monkeypatch.setattr(ssh_certs, "take_snapshot", lambda *a: called.append(a))
    with pytest.raises(ValueError):
        ssh_certs.issue("codex", "kali", _keygen(tmp_path / "k"), "ro")
    assert not called


def test_hosts_without_snapshot_untouched(ca, tmp_path, monkeypatch):
    _acl(ca, {"node": "pve1", "vmid": 111})
    monkeypatch.setattr(ssh_certs, "take_snapshot", lambda *a: pytest.fail("w680 不該拍"))
    out = ssh_certs.issue("claude", "w680", _keygen(tmp_path / "k"), "ro")
    assert out["snapshot"] is None


# ---- 假 PVE（真的 HTTPS）----

class FakePve:
    def __init__(self, tmp_path, task_exit="OK"):
        crt, key = tmp_path / "pve.crt", tmp_path / "pve.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=pve1",
                        "-keyout", str(key), "-out", str(crt)], check=True, capture_output=True)
        der = ssl.PEM_cert_to_DER_cert(crt.read_text())
        self.fp = ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest())
        self.snaps = [{"name": "current"}, {"name": "manual-clean", "snaptime": 1},
                      *({"name": f"rt-old{i}", "snaptime": 10 + i} for i in range(5))]
        self.log, self.auth, self.task_exit = [], [], task_exit
        me = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, data):
                b = json.dumps({"data": data}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def _go(self):
                me.auth.append(self.headers.get("Authorization"))
                n = int(self.headers.get("Content-Length") or 0)
                form = dict(urllib.parse.parse_qsl(self.rfile.read(n).decode())) if n else {}
                me.log.append((self.command, self.path, form))
                p = self.path
                if self.command == "POST" and p.endswith("/snapshot"):
                    me.snaps.append({"name": form["snapname"], "snaptime": 100})
                    return self._send("UPID:pve1:0001:snap")
                if self.command == "GET" and "/tasks/" in p:
                    return self._send({"status": "stopped", "exitstatus": me.task_exit})
                if self.command == "GET" and p.endswith("/snapshot"):
                    return self._send(me.snaps)
                if self.command == "DELETE":
                    name = urllib.parse.unquote(p.rsplit("/", 1)[1])
                    me.snaps = [s for s in me.snaps if s["name"] != name]
                    return self._send("UPID:pve1:0002:del")
                self.send_response(404)
                self.end_headers()

            do_GET = do_POST = do_DELETE = _go

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(crt), str(key))
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"https://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def pve(tmp_path, monkeypatch):
    f = FakePve(tmp_path)
    (tmp_path / "pve_token").write_text(TOKEN + "\n")
    monkeypatch.setenv("RT_PVE_URL", f.url)
    monkeypatch.setenv("RT_PVE_TOKEN_FILE", str(tmp_path / "pve_token"))
    monkeypatch.setenv("RT_PVE_FINGERPRINT", f.fp)
    monkeypatch.delenv("RT_PVE_CAFILE", raising=False)
    yield f
    f.close()


def test_real_https_snapshot_and_prune(pve):
    out = pve_snap.take({"node": "pve1", "vmid": 111, "keep": 5}, "claude-995xd", "kali", "rw", "紅隊")
    post = [x for x in pve.log if x[0] == "POST"]
    assert len(post) == 1 and post[0][1] == "/api2/json/nodes/pve1/qemu/111/snapshot"
    assert post[0][2]["snapname"] == out["snapshot"] and out["snapshot"].startswith("rt-")
    assert post[0][2]["vmstate"] == "0" and "claude-995xd" in post[0][2]["description"]
    assert out["pruned"] == ["rt-old0"] and not out["prune_error"]
    names = [s["name"] for s in pve.snaps]
    assert "manual-clean" in names and "current" in names and out["snapshot"] in names
    assert sum(n.startswith("rt-") for n in names) == 5
    assert set(pve.auth) == {"PVEAPIToken=" + TOKEN}


def test_wrong_fingerprint_sends_nothing(pve, monkeypatch):
    monkeypatch.setenv("RT_PVE_FINGERPRINT", "00" * 32)
    with pytest.raises(pve_snap.SnapError, match="指紋"):
        pve_snap.take({"node": "pve1", "vmid": 111, "keep": 5}, "claude", "kali", "rw", "")
    assert not pve.auth  # 權杖沒送出去


def test_task_failure_raises(pve):
    pve.task_exit = "snapshot feature is not available"
    with pytest.raises(pve_snap.SnapError, match="拍快照失敗"):
        pve_snap.take({"node": "pve1", "vmid": 111, "keep": 5}, "claude", "kali", "rw", "")


@pytest.mark.parametrize("env,match", [
    ({"RT_PVE_URL": "http://10.0.0.1:8006"}, "RT_PVE_URL"),
    ({"RT_PVE_FINGERPRINT": ""}, "FINGERPRINT"),
    ({"RT_PVE_FINGERPRINT": "abc"}, "64"),
])
def test_bad_settings_refuse(pve, monkeypatch, env, match):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(pve_snap.SnapError, match=match):
        pve_snap.take({"node": "pve1", "vmid": 111, "keep": 5}, "claude", "kali", "rw", "")
    assert not pve.log


def test_bad_token_file_not_echoed(pve, tmp_path):
    (tmp_path / "pve_token").write_text("root@pam:hunter2-secret\n")
    with pytest.raises(pve_snap.SnapError) as e:
        pve_snap.take({"node": "pve1", "vmid": 111, "keep": 5}, "claude", "kali", "rw", "")
    assert "hunter2" not in str(e.value)


def test_snap_name_shape():
    n = pve_snap.snap_name("claude-995xd.verylongname-with.dots-and-more", 0)
    assert n.startswith("rt-19700101000000-claude-995xd-") and len(n) <= 40
    import re
    assert re.match(r"^[A-Za-z][A-Za-z0-9_-]*$", n)


def test_fingerprint_with_sha256_prefix_ok(pve, monkeypatch):
    monkeypatch.setenv("RT_PVE_FINGERPRINT", "SHA256:" + pve.fp)
    out = pve_snap.take({"node": "pve1", "vmid": 111, "keep": 5}, "claude", "kali", "rw", "")
    assert out["snapshot"].startswith("rt-")


def test_prune_waits_for_each_delete(pve):
    pve_snap.take({"node": "pve1", "vmid": 111, "keep": 2}, "claude", "kali", "rw", "")
    seq = [(m, "task" if "/tasks/" in p else p.rsplit("/", 1)[1]) for m, p, _ in pve.log]
    dels = [i for i, (m, _) in enumerate(seq) if m == "DELETE"]
    assert len(dels) == 4
    for i in dels:  # 每次刪完都先等工作結束，才刪下一張
        assert seq[i + 1] == ("GET", "task")


def test_busy_vm_lock_times_out(monkeypatch):
    monkeypatch.setattr(pve_snap, "LOCK_SECONDS", 0.1)
    lock = pve_snap._lock_for(("pve9", 999))
    lock.acquire()
    try:
        with pytest.raises(pve_snap.SnapError, match="還沒拍完"):
            pve_snap.take({"node": "pve9", "vmid": 999, "keep": 5}, "claude", "kali", "rw", "")
    finally:
        lock.release()


def test_bad_public_key_never_reaches_pve(ca, db, pve):
    """不合格的公鑰先擋：不然每次都多拍一張、還把乾淨的舊快照輪替掉。"""
    _acl(ca, {"node": "pve1", "vmid": 111})
    for bad in ("-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----",
                "ssh-rsa " + __import__("base64").b64encode(b"\0\0\0\x07ssh-rsa" + b"\0\0\0\x03\1\0\1" + b"\0\0\0\x81" + b"\1" * 129).decode()):
        with pytest.raises(ValueError):
            _as("claude", server.ssh_cert_request, "kali", bad, "rw")
    assert not pve.log and all(r["metadata"].get("failed") for r in db)


def test_revoked_while_snapshotting_is_refused_and_recorded(ca, db, pve, monkeypatch):
    _acl(ca, {"node": "pve1", "vmid": 111})
    real = ssh_certs.take_snapshot

    def slow(*a):
        out = real(*a)
        (ca / "acl.json").write_text(json.dumps({"grants": {"claude": {"w680": ["ro"]}}}), encoding="utf-8")
        return out
    monkeypatch.setattr(ssh_certs, "take_snapshot", slow)
    with pytest.raises(ValueError, match="沒有授權"):
        _as("claude", server.ssh_cert_request, "kali", _keygen(ca / "k"), "rw")
    assert len(db) == 1 and db[0]["metadata"]["failed"] == "1" and db[0]["metadata"]["snapshot"].startswith("rt-")
    assert db[0]["user_id"] == server.CERT_DENIED_UID  # 放在別的 AI 搜不到的那一區
