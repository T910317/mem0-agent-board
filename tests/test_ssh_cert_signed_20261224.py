"""簽名領證與延長（2026-12-24）：權限表 keys 登記了公鑰的身分，圓桌權杖被抄走也領不到證。
- 沒寫 keys：行為不變。寫了：不簽、簽錯、改過內容、過期、重送都不發
- 延長：同一個案號、同一個身分、同一台、還沒過期；從第一張算起最多 60 分鐘；每次重查權限表
- 領到、延長、被拒都留紀錄
"""
import argparse
import datetime as dt
import json
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

import server
import ssh_certs

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "client"))
import rt_client  # noqa: E402

pytestmark = pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="需要 ssh-keygen")
GRANTS = {"codex": {"app1": ["ro", "rw"], "pve1": ["admin"]}, "claude": {"app1": ["ro"]}}
HOSTS = {"pve1": {"from": "192.0.2.4/32", "admin": True}}


def _keygen(path):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)
    return " ".join((path.parent / (path.name + ".pub")).read_text().split()[:2])


@pytest.fixture
def box(tmp_path, monkeypatch):
    _keygen(tmp_path / "ca_key")
    monkeypatch.setenv("RT_SSH_CA_KEY", str(tmp_path / "ca_key"))
    monkeypatch.setenv("RT_SSH_ACL", str(tmp_path / "acl.json"))
    for d in (ssh_certs._recent, ssh_certs._seen_sigs, ssh_certs._cases, server._cert_denied_at):
        d.clear()
    rows = []

    def add(uid, agent_id, text, md):
        rows.append({"id": str(uuid.uuid4()), "user_id": uid, "agent_id": agent_id, "memory": text, "metadata": dict(md),
                     "created_at": dt.datetime.now(dt.timezone.utc).isoformat()})
        return rows[-1]

    monkeypatch.setattr(server, "_st_add", add)

    class Box:
        dir, log = tmp_path, rows
        idpub = _keygen(tmp_path / "id_codex")
        otherpub = _keygen(tmp_path / "id_claude")

        def acl(self, **kw):
            (tmp_path / "acl.json").write_text(json.dumps({"grants": GRANTS, "hosts": HOSTS, "keys": {"codex": self.idpub}, **kw}), encoding="utf-8")

        def ask(self, key="id_codex", who="codex", tamper=None, **kw):
            eph = tmp_path / f"e{uuid.uuid4().hex}"
            args = {"host": "app1", "public_key": _keygen(eph), "mode": "ro", "minutes": 10, "reason": "看服務狀態", **kw}
            if key:
                monkeypatch.setenv("RT_ID_KEY", str(tmp_path / key))
                args = rt_client.sign_request(args, str(tmp_path))
                (tmp_path / "request.sig").unlink()
            args.update(tamper or {})
            return self.send(args, who), args

        def send(self, args, who="codex"):
            t = server.current_agent.set(who)
            try:
                return server.ssh_cert_request(**args)
            finally:
                server.current_agent.reset(t)

    b = Box()
    b.acl()
    return b


def _no(box, words, **kw):
    n = len(box.log)
    with pytest.raises(ValueError) as e:
        box.ask(**kw)
    assert words in str(e.value), str(e.value)
    assert len(box.log) == n + 1 and box.log[-1]["metadata"]["failed"] == "1"  # 被拒也有紀錄


def test_signed_request_gets_cert_and_is_logged(box):
    out, _ = box.ask()
    assert out["cert"].startswith("ssh-ed25519-cert") and len(out["case"]) == 16
    md = box.log[-1]["metadata"]
    assert md["signed_by"].startswith("SHA256:") and md["case"] == out["case"] and md["renewals"] == 0


def test_stolen_token_without_key_gets_nothing(box):
    _no(box, "要用自己的私鑰簽名", key=None)
    _no(box, "簽名對不上", key="id_claude")          # 別人的私鑰


@pytest.mark.parametrize("change", [{"host": "pve1"}, {"mode": "rw"}, {"minutes": 60}, {"reason": "別的理由"}, {"command": "id"}])
def test_changed_field_breaks_signature(box, change):
    _no(box, "簽名對不上", tamper=change)


def test_swapped_public_key_breaks_signature(box):
    _no(box, "簽名對不上", tamper={"public_key": _keygen(box.dir / "evil")})


def test_expired_future_and_replayed(box):
    _no(box, "簽名過期", tamper={"signed_at": int(time.time()) - 301})
    _no(box, "簽名過期", tamper={"signed_at": int(time.time()) + 400})
    _, args = box.ask()
    with pytest.raises(ValueError, match="用過了"):
        box.send(args)


@pytest.mark.parametrize("sig", ["x", "-----BEGIN SSH SIGNATURE-----\nAAAA\n-----END SSH SIGNATURE-----\n",
                                 "-----BEGIN SSH SIGNATURE-----\n" + "A" * 3000 + "\n-----END SSH SIGNATURE-----\n"])
def test_garbage_signature(box, sig):
    with pytest.raises(ValueError):
        box.ask(tamper={"signature": sig})


def test_signature_for_other_purpose_refused(box):
    eph, now = _keygen(box.dir / "e"), int(time.time())
    data = ssh_certs.signed_text("app1", eph, "ro", 10, "看服務狀態", "", "", now)
    (box.dir / "d").write_bytes(data)
    subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(box.dir / "id_codex"), "-n", "git", str(box.dir / "d")], check=True, capture_output=True)
    with pytest.raises(ValueError, match="簽名對不上"):
        box.send({"host": "app1", "public_key": eph, "mode": "ro", "minutes": 10, "reason": "看服務狀態",
                  "signature": (box.dir / "d.sig").read_text(), "signed_at": now})


def test_unregistered_agent_as_before_until_switch(box):
    assert box.ask(key=None, who="claude", reason="")[0]["cert"]    # 沒登記：照舊，連 reason 都不強制
    box.acl(require_signature=True)
    _no(box, "一律要簽名", key=None, who="claude")
    assert box.ask()[0]["cert"]
    _no(box, "還沒登記公鑰", key="id_claude", who="claude")


def test_reason_required_when_signed(box):
    _no(box, "要寫 reason", reason="")


def test_identity_key_cannot_be_certified(box):
    _no(box, "不能拿登記的身分鑰匙", public_key=box.idpub)
    _no(box, "不能拿登記的身分鑰匙", who="claude", key=None, public_key=box.idpub)


def test_key_rotation_two_keys_then_removed(box):
    box.acl(keys={"codex": [box.otherpub, box.idpub]})
    assert box.ask()[0]["cert"] and box.ask(key="id_claude")[0]["cert"]
    box.acl(keys={"codex": [box.otherpub]})
    _no(box, "簽名對不上")


@pytest.mark.parametrize("keys", [{"codex": "ssh-rsa AAAA"}, {"codex": []}, {"codex": 1}, [], {"codex": "PRIVATE"},
                                  {"codex": "ssh-ed25519 " + "A" * 68}, {"codex": "ssh-ed25519 AAAA\nx ssh-ed25519 BBBB"}])
def test_bad_keys_stop_everything(box, keys):
    box.acl(keys=keys)
    with pytest.raises(ValueError, match="權限表"):
        box.ask(key=None, who="claude")


def test_same_key_for_two_agents_refused(box):
    box.acl(keys={"codex": box.idpub, "claude": box.idpub + " 註解"})
    with pytest.raises(ValueError, match="登記了兩次"):
        box.ask()


def test_switch_must_be_bool(box):
    box.acl(require_signature="true")
    with pytest.raises(ValueError, match="require_signature"):
        box.ask()


def test_renew_same_case_capped_at_60(box, monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(ssh_certs.time, "time", lambda: now[0])
    out, _ = box.ask(minutes=10)
    case = out["case"]
    got = 0
    for _i in range(10):
        now[0] += 9 * 60
        try:
            r, _ = box.ask(case=case, reason="", minutes=10)
        except ValueError as e:
            assert "已經滿 60 分鐘" in str(e) or "已經過期" in str(e)
            break
        got += 1
        assert r["case"] == case and r["renewals"] == got
        assert now[0] + r["valid_minutes"] * 60 <= out["case_ends_at"] + 1
        assert "次延長" in box.log[-1]["memory"] and "看服務狀態" in box.log[-1]["memory"]
    else:
        raise AssertionError("沒有上限")
    assert got == 6


def test_renew_refused(box, monkeypatch):
    out, _ = box.ask()
    c = out["case"]
    _no(box, "找不到這個案號", case=c, mode="rw")                     # 換等級
    _no(box, "找不到這個案號", case="0" * 16)
    _no(box, "找不到這個案號", case=c, who="claude", key=None)        # 別人的案子
    _no(box, "管理員等級", case=c, host="pve1", mode="admin")
    g = {"codex": {"pve1": ["admin"]}, "claude": GRANTS["claude"]}
    box.acl(grants=g)
    _no(box, "權限表沒有授權", case=c)                                # 權限收回就續不了
    box.acl()
    ssh_certs._cases[c]["expires"] = time.time() - 1
    _no(box, "已經過期", case=c)


def test_old_cases_are_dropped_without_renewals(box):
    ssh_certs._cases["f" * 16] = {"agent": "a", "host": "app1", "mode": "ro", "start": time.time() - 3 * 3600, "expires": 0, "renewals": 0, "reason": "x"}
    box.ask()
    assert "f" * 16 not in ssh_certs._cases and len(ssh_certs._cases) == 1


def test_admin_has_no_case(box):
    out, _ = box.ask(host="pve1", mode="admin")
    assert "case" not in out and out["valid_minutes"] == 5


def test_reviewed_agent_must_sign_too_and_cannot_renew(box, monkeypatch):
    box.acl(review={"agents": ["codex"], "by": "gemini"}, grants={"codex": {"app1": ["ro"]}}, hosts={})
    monkeypatch.setattr(server, "_cert_gate", lambda *a: "rid")
    _no(box, "審查功能還沒開放", command="id")  # 出貨時鎖著：簽名對、審查說過了，也不發
    monkeypatch.setattr(ssh_certs, "REVIEW_READY", True)
    _no(box, "要用自己的私鑰簽名", key=None, command="id")
    out, _ = box.ask(command="id")
    assert out["only_command"] == "id" and "case" not in out
    _no(box, "不能延長", command="id", case="0" * 16)


def test_denied_log_does_not_echo_junk_and_is_capped(box):
    with pytest.raises(ValueError):
        box.send({"host": "a b\n假的一行", "public_key": "x", "mode": "root;rm"})
    assert "假的一行" not in box.log[-1]["memory"] and "rm" not in box.log[-1]["memory"]
    for _i in range(60):
        with pytest.raises(ValueError):
            box.send({"host": "app1", "public_key": "x"})
    assert len(box.log) == server.CERT_DENIED_PER_HOUR


def test_denied_log_is_hidden_from_other_agents(box, monkeypatch):
    """被拒紀錄只有公告欄看得到：另一個 AI 用搜尋、列表、收件匣都找不到；理由也不列這個身分能進哪些機器。"""
    ok, _ = box.ask()
    with pytest.raises(ValueError, match=r"你目前能領：app1"):  # 申請人自己照樣看得到
        box.send({"host": "secret9", "public_key": _keygen(box.dir / "e-no")}, who="claude")
    denied = box.log[-1]
    assert denied["user_id"] == server.CERT_DENIED_UID and "secret9" in denied["memory"] and "app1" not in denied["memory"]

    def search(uid, q, *a, **k):
        return [{**r, "score": 0.9} for r in box.log if r["user_id"] == uid]

    monkeypatch.setattr(server, "_list_uid", lambda uid: [dict(r) for r in box.log if r["user_id"] == uid])
    monkeypatch.setattr(server.STORE, "search", search)
    server._list_invalidate()
    t = server.current_agent.set("codex")
    try:
        seen = json.dumps([server.memory_search("secret9 沒領成", messages=True), server.memory_search("secret9", messages=True, full=True),
                           server.memory_search("secret9", archived=True), server.memory_list(limit=100), server.inbox(include_read=True),
                           server._feed(100)], ensure_ascii=False, default=str)
    finally:
        server.current_agent.reset(t)
        server._list_invalidate()
    assert "secret9" not in seen and ok["case"] in json.dumps(box.log, default=str)
    assert [r["host"] for r in server._cert_log()["rows"] if r["failed"]] == ["secret9"]


def test_renew_with_less_than_a_minute_left(box, monkeypatch):
    """剩不到一分鐘：拒絕，不會發出 0 分鐘的證。"""
    now = [time.time()]
    monkeypatch.setattr(ssh_certs.time, "time", lambda: now[0])
    out, _ = box.ask(who="claude", key=None)
    c = ssh_certs._cases[out["case"]]
    now[0] = c["start"] + ssh_certs.CASE_MAX_S - 30
    c["expires"] = now[0] + 20
    _no(box, "已經滿 60 分鐘", who="claude", key=None, case=out["case"])


def test_client_makes_key_once_and_prints_only_public(tmp_path, monkeypatch, capsys):
    k = tmp_path / "sub" / "id"
    monkeypatch.setenv("RT_ID_KEY", str(k))
    assert rt_client.id_key(argparse.Namespace()) == 0
    one = capsys.readouterr().out
    assert rt_client.id_key(argparse.Namespace()) == 0
    assert capsys.readouterr().out == one and one.startswith("ssh-ed25519 ") and "PRIVATE" not in one
    assert k.stat().st_mode & 0o077 == 0


def test_client_without_key_does_not_sign(tmp_path, monkeypatch):
    monkeypatch.setenv("RT_ID_KEY", str(tmp_path / "none"))
    assert rt_client.sign_request({"host": "a"}, str(tmp_path)) == {"host": "a"}


def test_board_log_lists_ok_renewed_and_denied(box, monkeypatch):
    out, _ = box.ask()
    box.ask(case=out["case"])
    _no(box, "要用自己的私鑰簽名", key=None)
    box.log.append({"id": "m", "memory": "別的", "metadata": {"type": "message"}, "created_at": "2999"})
    for i, r in enumerate(box.log[:3]):
        r["created_at"] = f"2026-12-24T0{i}:00:00Z"
    monkeypatch.setattr(server, "_list_uid", lambda uid: [r for r in box.log if r.get("user_id", server.OPS_UID) == uid])
    d = server._cert_log()
    assert d["total"] == 3
    no, renewed, first = d["rows"]
    assert no["failed"] and "簽名" in no["why"] and no["host"] == "app1"
    assert renewed["renewals"] == 1 and renewed["case"] == first["case"] and first["signed"] and first["why"] == "看服務狀態"


def test_presigned_request_is_refused(box, monkeypatch):
    """先簽好、時間寫在未來：不收。"""
    real = time.time
    monkeypatch.setattr(rt_client.time, "time", lambda: real() + 120)
    eph = box.dir / "e-ahead"
    monkeypatch.setenv("RT_ID_KEY", str(box.dir / "id_codex"))
    args = rt_client.sign_request({"host": "app1", "public_key": _keygen(eph), "mode": "ro", "minutes": 10, "reason": "看服務狀態"}, str(box.dir))
    monkeypatch.setattr(rt_client.time, "time", real)
    with pytest.raises(ValueError, match="過期了，或這台的時間不準"):
        box.send(args)


def test_request_signed_before_restart_is_refused(box, monkeypatch):
    """重開後用過的簽名清單是空的：重開前簽的一律不收。"""
    _, args = box.ask()
    ssh_certs._seen_sigs.clear()
    monkeypatch.setattr(ssh_certs, "_UP_SINCE", time.monotonic())
    args = dict(args)
    real = time.time
    monkeypatch.setattr(ssh_certs.time, "time", lambda: real() + 20)
    with pytest.raises(ValueError, match="圓桌剛重開"):
        box.send(args)


@pytest.mark.parametrize("name", ["codx", "ops"])
def test_key_for_unknown_name_stops_table(box, name):
    """名字打錯或寫成組名：真正那位會變成不用簽名，所以整份停用。"""
    box.acl(keys={name: box.idpub}, groups={"ops": ["codex"]})
    _no(box, "在 grants 裡找不到")


def test_slow_snapshot_cannot_stretch_the_case(box, monkeypatch):
    """延長時拍快照拖很久：剩幾分鐘要在簽之前重算。"""
    now = [time.time()]
    monkeypatch.setattr(ssh_certs.time, "time", lambda: now[0])
    snap = {"snapshot": "s", "node": "pve1", "vmid": 111, "pruned": [], "prune_error": ""}
    slow = [0]

    def take(*a):
        now[0] += slow[0]
        return dict(snap)

    monkeypatch.setattr(ssh_certs, "take_snapshot", take)
    box.acl(max_minutes=30, hosts={**HOSTS, "app1": {"snapshot": {"node": "pve1", "vmid": 111}}})
    first, _ = box.ask(minutes=30)
    now[0] += 25 * 60
    box.ask(case=first["case"], minutes=30)
    now[0] += 25 * 60
    slow[0] = 150
    r, _ = box.ask(case=first["case"], minutes=30)
    assert now[0] + r["valid_minutes"] * 60 <= first["case_ends_at"] + 1
    now[0] += 6 * 60
    slow[0] = 120
    with pytest.raises(ValueError, match="過期|滿 60 分鐘"):
        box.ask(case=first["case"], minutes=30)
