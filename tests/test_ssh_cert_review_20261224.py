"""領證前先由雲端模型審（2026-12-24）：權限表 review 名單上的身分（例如自家的本地模型）。
- 沒寫 review：行為不變。寫了：名單上的身分沒審過一律不發，其他身分照舊
- 審過的命令寫死在憑證裡：真的 sshd 上只跑得了那一段，換命令、塞標準輸入都沒用
- 只有指定的審查者、回那一封、第一句剛好是「判定：通過」才算；用一次就作廢；沒人回、回得不清楚都不發
"""
import datetime as dt
import getpass
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid

import pytest

import server
import ssh_certs

pytestmark = pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="需要 ssh-keygen")

ACL = {"groups": {"local": ["deepseek-vm1", "mistral-vm1"]},
       "review": {"agents": ["@local"], "by": "gemini"},
       "grants": {"@local": {"app1": ["ro", "rw"]}, "codex": {"app1": ["ro", "rw"]}}}
CMD, WHY = "systemctl --user restart llm", "推論服務卡住；退回＝再重啟一次"


def _keygen(path):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)
    return (path.parent / (path.name + ".pub")).read_text().strip()


@pytest.fixture
def ca(tmp_path, monkeypatch):
    _keygen(tmp_path / "ca_key")
    monkeypatch.setenv("RT_SSH_CA_KEY", str(tmp_path / "ca_key"))
    monkeypatch.setenv("RT_SSH_ACL", str(tmp_path / "acl.json"))
    monkeypatch.setattr(ssh_certs, "REVIEW_READY", True)  # 平常鎖著（見檔尾）；這裡打開才測得到審查流程本身
    ssh_certs._recent.clear()
    server._cert_reviews.clear()
    _acl(tmp_path, ACL)
    return tmp_path


def _acl(d, acl):
    (d / "acl.json").write_text(json.dumps(acl), encoding="utf-8")


@pytest.fixture
def db(monkeypatch):
    rows = []

    def add(uid, agent_id, text, md):
        r = {"id": str(uuid.uuid4()), "user_id": uid, "agent_id": agent_id, "memory": text, "metadata": dict(md),
             "created_at": dt.datetime.now(dt.timezone.utc).isoformat()}
        rows.append(r)
        return r

    monkeypatch.setattr(server, "_st_add", add)
    monkeypatch.setattr(server, "_inbox_rows", lambda copy=True: rows)
    monkeypatch.setattr(server, "TOKENS", {"a": "gemini", "b": "codex", "c": "deepseek-vm1", "d": "mistral-vm1", "e": "gemini-pve"})
    return rows


def ask(pub, who="deepseek-vm1", mode="rw", why=WHY, cmd=CMD):
    tok = server.current_agent.set(who)
    try:
        return server.ssh_cert_request("app1", pub, mode, 10, why, cmd)
    finally:
        server.current_agent.reset(tok)


def letters(rows):
    return [r for r in rows if r["metadata"].get("type") == "message" and r["metadata"]["to"] == "gemini"]


def reply(rows, body, frm="gemini", to_id=None, ago=0):
    rows.append({"id": str(uuid.uuid4()), "agent_id": frm, "memory": "", "created_at":
                 (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=ago)).isoformat(),
                 "metadata": {"type": "message", "from": frm, "to": "deepseek-vm1", "reply_to": to_id or letters(rows)[-1]["id"], "body": body}})


OK = "agy -p（gemini-4-neon-high，盲審、無工具）\n\n判定：通過\n只重啟自己的服務。"


def test_first_ask_sends_letter_then_issues_once(ca, db, tmp_path):
    pub = _keygen(tmp_path / "k")
    with pytest.raises(ValueError, match="已送 gemini 審查"):
        ask(pub)
    m = letters(db)[0]["metadata"]
    assert m["subject"].startswith("[agy] ") and "| " + CMD in m["body"] and WHY in m["body"] and len(m["body"]) <= 1000
    with pytest.raises(ValueError, match="還在審"):
        ask(pub)
    assert len(letters(db)) == 1
    reply(db, OK)
    out = ask(_keygen(tmp_path / "k2"))  # 換一把臨時鑰匙沒關係：審的是命令
    assert out["only_command"] == CMD and out["review_id"] == letters(db)[0]["id"]
    (tmp_path / "c-cert.pub").write_text(out["cert"] + "\n")
    info = subprocess.run(["ssh-keygen", "-L", "-f", str(tmp_path / "c-cert.pub")], capture_output=True, text=True, check=True).stdout
    assert "force-command" in info and CMD in info and "app1-rw" in info
    rec = db[-1]
    assert rec["metadata"]["type"] == "sshcert" and rec["metadata"]["command"] == CMD and "雲端審過" in rec["memory"]
    with pytest.raises(ValueError, match="用掉了"):
        ask(pub)


def test_longest_letter_fits(ca, db, tmp_path):
    with pytest.raises(ValueError, match="已送"):
        ask(_keygen(tmp_path / "k"), why="因" * ssh_certs.REASON_MAX, cmd="a" * ssh_certs.COMMAND_MAX)


@pytest.mark.parametrize("body", ["判定：不通過\n會刪備份", OK.replace("通過", "不通過", 1), "**判定：不通過**", "判定：退回\n待改：…"])
def test_refused_stays_refused(ca, db, tmp_path, body):
    pub = _keygen(tmp_path / "k")
    with pytest.raises(ValueError):
        ask(pub)
    reply(db, OK)
    reply(db, body)
    for _ in range(2):
        with pytest.raises(ValueError, match="沒過"):
            ask(pub)
    assert len(letters(db)) == 1


@pytest.mark.parametrize("body", ["我覺得可以", "判定：通過，但要先備份", "判定：有條件通過", "理由……\n判定：通過", "agy -p（x） 跑失敗：額度用完", ""])
def test_unclear_reply_is_not_a_pass(ca, db, tmp_path, body):
    pub = _keygen(tmp_path / "k")
    with pytest.raises(ValueError):
        ask(pub)
    reply(db, body)
    with pytest.raises(ValueError, match="沒審到"):
        ask(pub)
    with pytest.raises(ValueError, match="已送"):  # 再領才重新送審
        ask(pub)


@pytest.mark.parametrize("frm", ["deepseek-vm1", "mistral-vm1", "codex", "gemini-pve"])
def test_only_the_named_reviewer_counts(ca, db, tmp_path, frm):
    pub = _keygen(tmp_path / "k")
    with pytest.raises(ValueError):
        ask(pub)
    reply(db, OK, frm=frm)
    reply(db, OK, to_id=str(uuid.uuid4()))
    with pytest.raises(ValueError, match="還在審"):
        ask(pub)


def test_silence_and_stale_pass_do_not_issue(ca, db, tmp_path):
    pub = _keygen(tmp_path / "k")
    with pytest.raises(ValueError):
        ask(pub)
    next(iter(server._cert_reviews.values()))["at"] -= server.CERT_REVIEW_WAIT_S + 1
    with pytest.raises(ValueError, match="沒審到"):
        ask(pub)
    with pytest.raises(ValueError, match="已送"):
        ask(pub)
    reply(db, OK, ago=server.CERT_REVIEW_WAIT_S + 5)
    with pytest.raises(ValueError, match="沒審到"):
        ask(pub)


def test_change_anything_means_new_review(ca, db, tmp_path):
    pub = _keygen(tmp_path / "k")
    with pytest.raises(ValueError):
        ask(pub)
    reply(db, OK)
    for kw in ({"cmd": CMD + " && id"}, {"mode": "ro"}, {"why": WHY + "。"}, {"who": "mistral-vm1"}):
        with pytest.raises(ValueError, match="已送"):
            ask(pub, **kw)


def test_hourly_cap_counts_failed_reviews(ca, db, tmp_path):
    pub = _keygen(tmp_path / "k")
    for i in range(server.CERT_REVIEW_PER_HOUR):
        with pytest.raises(ValueError, match="已送"):
            ask(pub, cmd=f"id {i}")
        reply(db, "看不懂")
        with pytest.raises(ValueError, match="沒審到"):
            ask(pub, cmd=f"id {i}")
    with pytest.raises(ValueError, match="最多送審"):
        ask(pub, cmd="id x")


def test_others_and_old_tables_unchanged(ca, db, tmp_path):
    pub = _keygen(tmp_path / "k")
    out = ask(pub, who="codex", why="", cmd="")
    assert "only_command" not in out and not letters(db)
    with pytest.raises(ssh_certs.CertError, match="沒有經過雲端審查"):  # 沒接審查的呼叫端：不發，不是放行
        ssh_certs.issue("deepseek-vm1", "app1", pub, "ro", 5, WHY, CMD)
    _acl(ca, {k: v for k, v in ACL.items() if k != "review"})
    assert "only_command" not in ask(pub, why="", cmd="")


@pytest.mark.parametrize("kw", [{"cmd": ""}, {"cmd": "x" * 501}, {"cmd": "id\u200b"}, {"cmd": "id\x1b[2K"}, {"cmd": "id\u202e"}, {"cmd": "id\rx"},
                                {"cmd": "PASSWORD=hunter2abc9 run"}, {"why": ""}])
def test_bad_request_sends_no_letter(ca, db, tmp_path, kw):
    with pytest.raises(ValueError) as e:
        ask(_keygen(tmp_path / "k"), **kw)
    assert not letters(db) and "hunter2" not in str(e.value)


@pytest.mark.parametrize("change", [
    {"review": {"agents": ["@local"], "by": "mistral-w1"}},      # 本地模型不能當審查者
    {"review": {"agents": ["codex"], "by": "codex-pve"}},        # 同一家不能審自己
    {"review": {"agents": [], "by": "gemini"}},
    {"review": {"agents": ["local"], "by": "gemini"}},           # 忘了寫 @
    {"review": {"agents": ["@nope"], "by": "gemini"}},
    {"review": {"agents": ["@local"]}},
    {"review": {"agents": ["@local"], "by": "gemini", "skip": ["ro"]}},
    {"review": []},
    {"grants": {"@local": {"app1": ["as-svc"]}}},
    {"hosts": {"app1": {"from": "192.0.2.4/32", "admin": True}}, "grants": {"mistral-vm1": {"app1": ["admin"]}}},
])
def test_bad_table_stops_everything(ca, db, tmp_path, change):
    _acl(ca, {**ACL, **change})
    with pytest.raises(ValueError, match="整份權限表先停用"):
        ask(_keygen(tmp_path / "k"), who="codex")


def test_reviewer_without_identity(ca, db, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "TOKENS", {"c": "deepseek-vm1"})
    with pytest.raises(ValueError, match="沒人能審"):
        ask(_keygen(tmp_path / "k"))


SSHD = shutil.which("sshd") or "/usr/sbin/sshd"


@pytest.mark.skipif(not os.path.exists(SSHD) or not shutil.which("ssh"), reason="需要 sshd")
def test_real_sshd_runs_only_the_reviewed_command(ca, db, tmp_path):
    os.chmod(tmp_path, 0o755)
    me = getpass.getuser()
    _keygen(tmp_path / "host")
    (tmp_path / "principals").write_text("app1-rw\n")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (tmp_path / "conf").write_text(f"ListenAddress 127.0.0.1:{port}\nHostKey {tmp_path}/host\nPidFile none\nStrictModes no\nUsePAM no\n"
                                   f"TrustedUserCAKeys {tmp_path}/ca_key.pub\nAuthorizedPrincipalsFile {tmp_path}/principals\n"
                                   "AuthorizedKeysFile none\nPasswordAuthentication no\nPermitRootLogin prohibit-password\n")
    if os.getuid() == 0:
        os.makedirs("/run/sshd", exist_ok=True)
    cmd = "echo reviewed\nread x; echo \"in=[$x] orig=[$SSH_ORIGINAL_COMMAND]\""
    pub = _keygen(tmp_path / "k")
    with pytest.raises(ValueError):
        ask(pub, cmd=cmd)
    reply(db, OK)
    (tmp_path / "k-cert.pub").write_text(ask(pub, cmd=cmd)["cert"] + "\n")
    p = subprocess.Popen([SSHD, "-D", "-e", "-f", str(tmp_path / "conf")], stderr=subprocess.PIPE)
    try:
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", port), 1).close()
                break
            except OSError:
                time.sleep(0.1)
        r = subprocess.run(["ssh", "-F", "none", "-i", str(tmp_path / "k"), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                            "-o", "StrictHostKeyChecking=no", "-o", f"UserKnownHostsFile={tmp_path}/kh", "-p", str(port),
                            f"{me}@127.0.0.1", "echo sneaky"], input="stdin-sneaky\n", capture_output=True, text=True, timeout=30)
    finally:
        p.terminate()
        err = p.stderr.read().decode(errors="replace")
        p.wait()
    assert r.stdout == "reviewed\nin=[] orig=[]\n", (r, err[-1500:])


def test_recalled_verdict_does_not_count(ca, db, tmp_path):
    pub = _keygen(tmp_path / "k")
    with pytest.raises(ValueError):
        ask(pub)
    reply(db, OK)
    db[-1]["metadata"].update({"closed_by": "gemini", "closed_kind": "recall"})
    assert server._recalled(db[-1])
    with pytest.raises(ValueError, match="還在審"):
        ask(pub)


def test_pass_survives_a_failed_issue(ca, db, tmp_path, monkeypatch):
    """審過了、證卻沒簽成：同樣的內容可以再領，不用重審。"""
    pub = _keygen(tmp_path / "k")
    with pytest.raises(ValueError):
        ask(pub)
    reply(db, OK)
    real = ssh_certs.sign

    def boom(*a, **k):
        raise ssh_certs.CertError("簽發失敗")

    monkeypatch.setattr(ssh_certs, "sign", boom)
    with pytest.raises(ValueError, match="簽發失敗"):
        ask(pub)
    monkeypatch.setattr(ssh_certs, "sign", real)
    assert ask(pub)["only_command"] == CMD
    with pytest.raises(ValueError, match="用掉了"):
        ask(pub)
    assert len(letters(db)) == 1


def test_failed_issue_only_returns_its_own_pass(ca, db, tmp_path, monkeypatch):
    """領到一半時核准已換成下一次的：這次失敗不能把別份用掉的核准放回去。"""
    pub = _keygen(tmp_path / "k")
    with pytest.raises(ValueError):
        ask(pub)
    reply(db, OK)

    def swapped(*a, **k):
        for rec in server._cert_reviews.values():
            rec["id"] = "next-letter"
        raise ssh_certs.CertError("簽發失敗")

    monkeypatch.setattr(ssh_certs, "sign", swapped)
    with pytest.raises(ValueError, match="簽發失敗"):
        ask(pub)
    assert [r.get("used") for r in server._cert_reviews.values()] == [True]


def test_reviewer_changed_while_snapshot_runs(ca, db, tmp_path, monkeypatch):
    """等快照時使用者換了審查者：舊審查者的通過不算，要重新領。"""
    acl = {**ACL, "hosts": {"app1": {"snapshot": {"node": "pve1", "vmid": 111}}}}
    _acl(ca, acl)
    pub = _keygen(tmp_path / "k")
    with pytest.raises(ValueError, match="已送"):
        ask(pub)
    reply(db, OK)

    def take(*a, **k):
        _acl(ca, {**acl, "review": {**ACL["review"], "by": "codex"}})
        return {"snapshot": "s", "node": "pve1", "vmid": 111, "pruned": [], "prune_error": ""}

    monkeypatch.setattr(ssh_certs, "take_snapshot", take)
    with pytest.raises(ValueError, match="換了審查者"):
        ask(pub)


def test_many_short_lines_say_too_long(ca, db, tmp_path):
    with pytest.raises(ValueError, match="審查信裝不下"):
        ask(_keygen(tmp_path / "k"), why="因" * ssh_certs.REASON_MAX, cmd="\n".join(["id"] * 166))
    assert not letters(db)


def test_reviewed_cert_has_no_terminal(ca, db, tmp_path):
    pub = _keygen(tmp_path / "k")
    with pytest.raises(ValueError):
        ask(pub)
    reply(db, OK)
    (tmp_path / "c-cert.pub").write_text(ask(pub)["cert"] + "\n")
    info = subprocess.run(["ssh-keygen", "-L", "-f", str(tmp_path / "c-cert.pub")], capture_output=True, text=True, check=True).stdout
    assert "permit-pty" not in info


@pytest.mark.parametrize("mode", ["ro", "rw"])
def test_locked_review_never_issues(ca, db, tmp_path, monkeypatch, mode):
    """審查還沒開放：權限表寫了 review 也一律不發，連審查信都不寄；已經拿到「通過」也沒用。其他身分照舊。"""
    pub = _keygen(tmp_path / "k")
    with pytest.raises(ValueError, match="已送"):
        ask(pub, mode=mode)
    reply(db, OK)
    n = len(letters(db))
    monkeypatch.setattr(ssh_certs, "REVIEW_READY", False)
    signed = []
    monkeypatch.setattr(ssh_certs, "sign", lambda *a, **k: signed.append(a))
    for who in ("deepseek-vm1", "mistral-vm1"):
        for kw in ({}, {"why": ""}, {"cmd": ""}):
            with pytest.raises(ValueError, match="審查功能還沒開放"):
                ask(pub, who=who, mode=mode, **kw)
        with pytest.raises(ssh_certs.CertError, match="審查功能還沒開放"):  # 呼叫端自己說「審過了」也不發
            ssh_certs.issue(who, "app1", pub, mode, 5, WHY, CMD, gate=lambda *a: "approved")
    assert not signed and len(letters(db)) == n


def test_review_is_locked_by_default(tmp_path):
    """出貨時就是鎖著的，而且環境變數開不了。"""
    code = "import ssh_certs; print(ssh_certs.REVIEW_READY)"
    env = {**os.environ, "REVIEW_READY": "1", "RT_REVIEW_READY": "1", "PYTHONPATH": os.path.dirname(ssh_certs.__file__)}
    assert subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True).stdout.strip() == "False"


def test_locked_review_leaves_others_alone(ca, db, tmp_path, monkeypatch):
    monkeypatch.setattr(ssh_certs, "REVIEW_READY", False)
    pub = _keygen(tmp_path / "k")
    assert ask(pub, who="codex", why="", cmd="")["cert"]
    _acl(ca, {**ACL, "hosts": {"app1": {"snapshot": {"node": "pve1", "vmid": 111}}}})
    taken = []
    monkeypatch.setattr(ssh_certs, "take_snapshot", lambda *a, **k: taken.append(a))
    with pytest.raises(ValueError, match="審查功能還沒開放"):  # 不發的人也叫不動快照
        ask(pub)
    assert not taken


def test_locked_review_added_while_snapshot_runs(ca, db, tmp_path, monkeypatch):
    """等快照時才被加進 review 名單：一樣不發。"""
    monkeypatch.setattr(ssh_certs, "REVIEW_READY", False)
    host = {"hosts": {"app1": {"snapshot": {"node": "pve1", "vmid": 111}}}}
    _acl(ca, {**{k: v for k, v in ACL.items() if k != "review"}, **host})

    def take(*a, **k):
        _acl(ca, {**ACL, **host})
        return {"snapshot": "s", "node": "pve1", "vmid": 111, "pruned": [], "prune_error": ""}

    monkeypatch.setattr(ssh_certs, "take_snapshot", take)
    with pytest.raises(ValueError, match="雲端審查"):
        ask(_keygen(tmp_path / "k"))
