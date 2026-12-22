"""SSH 鑰匙盤點（君子協定，2026-12-13）：
- AI 報指紋或公鑰那一行；公鑰當場算成 SHA256 指紋，公鑰本體與註解不存
- 看起來像私鑰的一律拒收、什麼都不存、錯誤訊息不引用原文
- 通得到 cluster 任一台就算整個 cluster；cluster 成員由大家報的 hosts 合起來
- 公告欄資料只給指紋前綴；頁面不顯示指紋，右鍵選單只寫能登入哪幾台
"""
import asyncio
import base64
import datetime as dt
import hashlib
import json
import uuid
from pathlib import Path

import pytest

import server
import ssh_keys

ROOT = Path(__file__).resolve().parents[1]

# 測試用假公鑰（隨機 32 位元組，不是任何真的鑰匙）
_RAW = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))
PUB = "ssh-ed25519 " + base64.b64encode(_RAW).decode() + " astra@995-secret-hostname"
FP = "SHA256:" + base64.b64encode(hashlib.sha256(_RAW).digest()).decode().rstrip("=")
FP2 = "SHA256:" + "A" * 43
FAKE_PRIV = ("-----BEGIN OPENSSH PRIVATE KEY-----\n"
             "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW\n"
             "-----END OPENSSH PRIVATE KEY-----")


@pytest.fixture
def db(monkeypatch):
    rows = []

    def add(uid, agent_id, text, md):
        r = {"id": str(uuid.uuid4()), "user_id": uid, "agent_id": agent_id, "memory": text, "metadata": dict(md),
             "created_at": dt.datetime.now(dt.timezone.utc).isoformat()}
        rows.append(r)
        return r

    def update(mid, text, md):
        for r in rows:
            if r["id"] == mid:
                r["memory"], r["metadata"] = text, dict(md)

    def delete(mid):
        rows[:] = [r for r in rows if r["id"] != mid]

    monkeypatch.setattr(server, "_list_all", lambda *a, **k: [{**r, "metadata": dict(r["metadata"])} for r in rows])
    monkeypatch.setattr(server, "_st_add", add)
    monkeypatch.setattr(server, "_st_update", update)
    monkeypatch.setattr(server, "_st_delete", delete)
    yield rows


def _as(who, fn, *a, **k):
    tok = server.current_agent.set(who)
    try:
        return fn(*a, **k)
    finally:
        server.current_agent.reset(tok)


def test_public_key_becomes_fingerprint_and_body_not_stored(db):
    out = _as("codex", server.ssh_key_report, public_key=PUB, hosts="r740", cluster="PVE-Main", note="995 的 id_ed25519",
              session="astra")
    assert out["action"] == "added" and out["fingerprint"] == FP and out["short"] == FP[:15]
    dump = json.dumps(db, ensure_ascii=False)
    assert base64.b64encode(_RAW).decode() not in dump and "995-secret-hostname" not in dump  # 公鑰本體、註解都沒存
    md = db[0]["metadata"]
    assert md["type"] == "sshkey" and md["agent"] == "codex" and md["algo"] == "ED25519" and md["cluster"] == "pve-main"
    assert md["reported_by"] == "codex:astra" and db[0]["user_id"] == server.OPS_UID
    # 同一把再報＝更新，不會多一筆
    again = _as("codex", server.ssh_key_report, fingerprint=f"256 {FP} x@y (ED25519)", hosts="r740, pve2")
    assert again["action"] == "updated" and len(db) == 1 and db[0]["metadata"]["hosts"] == "r740,pve2"


@pytest.mark.parametrize("field", ["fingerprint", "public_key", "hosts", "note", "cluster"])
@pytest.mark.parametrize("secret", [
    FAKE_PRIV,
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEow...\n-----END RSA PRIVATE KEY-----",
    "PuTTY-User-Key-File-3: ssh-ed25519\nPrivate-Lines: 1\nAAAA",
    "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQ",
])
def test_private_key_refused_nothing_stored_not_echoed(db, field, secret):
    args = {"fingerprint": FP, "hosts": "r740"}
    args[field] = secret
    if field == "public_key":
        args.pop("fingerprint")
    with pytest.raises(ValueError) as e:
        _as("codex", server.ssh_key_report, **args)
    msg = str(e.value)
    assert "私鑰" in msg and db == []
    for piece in ("b3BlbnNzaC1rZXktdjE", "MIIEow", "Private-Lines", "BEGIN"):
        assert piece not in msg


_SEED = bytes(range(100, 132))  # 假的 32 位元組（模擬 ed25519 私鑰種子）


@pytest.mark.parametrize("field", ["note", "hosts", "cluster"])
@pytest.mark.parametrize("secret", [
    base64.b64encode(_SEED).decode(),                                   # 原始種子 base64（44 字）
    _SEED.hex(),                                                        # 原始種子 hex（64 字）
    "MC4CAQAwBQYDK2VwBCIEI" + base64.b64encode(_SEED).decode()[:43],    # PKCS#8 DER base64（64 字）
    "MIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo4lgOEePzNm0tRgeLezV6ffAt0gunVTLw",  # 私鑰本體中間一行
    base64.b64encode(_SEED).decode()[:24].replace("+", "a").replace("/", "b"),  # 剛好 24 字也擋
])
def test_short_secret_forms_in_stored_fields_refused(db, field, secret):
    """會原樣存下來的欄位：短格式私鑰（沒有標頭、比 120 字短）也要擋，錯誤訊息不引用原文。"""
    args = {"fingerprint": FP, "hosts": "r740"}
    args[field] = secret
    with pytest.raises(ValueError) as e:
        _as("codex", server.ssh_key_report, **args)
    assert db == [] and secret not in str(e.value) and secret[:16] not in str(e.value)


def test_normal_notes_and_hosts_still_ok(db):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts="r740.lan, 192.168.1.20, pve-node-01",
        cluster="pve-main", note="995 上的 /home/astra/.ssh/id_ed25519_cluster")
    assert db[0]["metadata"]["note"] == "995 上的 /home/astra/.ssh/id_ed25519_cluster"


def test_public_key_pasted_into_fingerprint_field_is_accepted(db):
    out = _as("codex", server.ssh_key_report, fingerprint=PUB, hosts="r740")
    assert out["fingerprint"] == FP and "995-secret-hostname" not in json.dumps(db, ensure_ascii=False)


def test_only_sha256_and_case_insensitive_prefix(db):
    with pytest.raises(ValueError):
        _as("codex", server.ssh_key_report, fingerprint="MD5:" + ":".join(["ab"] * 16), hosts="a")
    out = _as("codex", server.ssh_key_report, fingerprint="sha256:" + FP[7:], hosts="a")
    assert out["fingerprint"] == FP
    assert _as("codex", server.ssh_key_remove, "sha256:" + FP[7:15])["removed"] == FP[:15]


@pytest.mark.parametrize("bad", ["-----BEGIN OPENSSH PRIVATE KEY-----", base64.b64encode(_SEED).decode(), "a b", "../x"])
def test_list_agent_validated_not_echoed(db, bad):
    with pytest.raises(ValueError) as e:
        _as("codex", server.ssh_key_list, agent=bad)
    assert bad not in str(e.value)
    assert _as("codex", server.ssh_key_list, agent="CODEX")["agent"] == "codex"


@pytest.mark.parametrize("bad", [
    dict(),                                              # 什麼都沒給
    dict(fingerprint=FP, public_key=PUB, hosts="a"),     # 兩個都給
    dict(fingerprint="SHA256:short", hosts="a"),
    dict(fingerprint=FP),                                # 沒寫通哪台
    dict(fingerprint=FP, hosts="root@r740"),             # 不收帳號@
    dict(fingerprint=FP, hosts="../etc"),
    dict(fingerprint=FP, cluster="a b"),
    dict(public_key="ssh-ed25519 notbase64!!", hosts="a"),
    dict(public_key="ssh-rsa " + base64.b64encode(_RAW).decode(), hosts="a"),  # 演算法對不上內容
    dict(public_key=PUB + "\n" + PUB, hosts="a"),
    dict(fingerprint=FP, hosts="a", note="x " * 41),
])
def test_validation(db, bad):
    with pytest.raises(ValueError):
        _as("codex", server.ssh_key_report, **bad)
    assert db == []


def test_cluster_reach_and_host_lookup(db):
    # Astra 只報通 pve1、屬於 pve-main；Claude 報 pve-main 裡還有 r740
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts="pve1", cluster="pve-main")
    _as("claude", server.ssh_key_report, fingerprint=FP2, hosts="r740,pve1", cluster="pve-main")
    mine = _as("codex", server.ssh_key_list, agent="me")
    assert mine["agent"] == "codex" and "r740" in mine["reach"]["all"] and mine["reach"]["hosts"] == ["pve1"]
    who = _as("codex", server.ssh_key_list, host="R740")
    assert who["clusters"] == ["pve-main"]
    got = {w["agent"]: w for w in who["who_can_reach"]}
    assert got["codex"]["via_clusters"] == ["pve-main"] and got["codex"]["direct_keys"] == []
    assert got["claude"]["direct_keys"] == [FP2[:15]]
    nobody = _as("codex", server.ssh_key_list, host="nas")
    assert nobody["who_can_reach"] == [] and "沒有任何 AI" in nobody["hint"]
    summary = _as("codex", server.ssh_key_list)
    assert summary["clusters"] == {"pve-main": ["pve1", "r740"]} and summary["agents"]["codex"]["keys"] == 1
    empty = _as("codex", server.ssh_key_list, agent="hermes")
    assert empty["keys"] == [] and "還沒上報" in empty["hint"]


def test_host_without_cluster_tag_still_pulls_in_cluster():
    """直接通的主機剛好在某 cluster 裡（別人報的），也算回得去整個 cluster。"""
    ents = [{"hosts": ["pve1"], "cluster": ""}]
    r = ssh_keys.reach(ents, {"pve-main": ["pve1", "r740"]})
    assert r["all"] == ["pve1", "r740"] and list(r["clusters"]) == ["pve-main"]


def test_remove_only_own(db):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts="pve1")
    with pytest.raises(ValueError):
        _as("claude", server.ssh_key_remove, FP[:15])  # 不是自己的
    with pytest.raises(ValueError):
        _as("codex", server.ssh_key_remove, "SHA256:")  # 太短
    out = _as("codex", server.ssh_key_remove, FP[:15])
    assert out["removed"] == FP[:15] and db == [] and out["mine"]["keys"] == []


def test_per_agent_cap(db, monkeypatch):
    monkeypatch.setattr(ssh_keys, "MAX_KEYS_PER_AGENT", 2)
    _as("codex", server.ssh_key_report, fingerprint="SHA256:" + "B" * 43, hosts="a")
    _as("codex", server.ssh_key_report, fingerprint="SHA256:" + "C" * 43, hosts="a")
    with pytest.raises(ValueError):
        _as("codex", server.ssh_key_report, fingerprint="SHA256:" + "D" * 43, hosts="a")
    _as("codex", server.ssh_key_report, fingerprint="SHA256:" + "B" * 43, hosts="b")  # 更新舊的不受上限影響


def test_board_feed_only_prefix_and_not_in_memory_page(db, monkeypatch):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts="pve1", cluster="pve-main", note="<img src=x>")
    feed = server._feed(50)
    k = feed["ssh_keys"]["codex"]
    assert k["keys"][0]["short"] == FP[:15] and FP not in json.dumps(feed["ssh_keys"])
    assert k["reach"] == ["pve1"] and k["clusters"] == {"pve-main": ["pve1"]}
    assert "sshkey" in server.OPS_TYPES


def test_board_html_renders_keys_with_textcontent():
    html = (ROOT / "ui" / "board.html").read_text(encoding="utf-8")
    assert "function keyOf(" in html and "el('div','',keyHosts(kk))" in html and 'id="avKeys"' in html
    seg = html[html.index("function keyOf("):html.index("// claude:串名")]
    assert "innerHTML" not in seg
    assert ".short" not in html  # 名單和選單都不再顯示鑰匙指紋


def test_tool_call_end_to_end_does_not_echo_private_key(db):
    """走 MCP 的 tools/call：私鑰被拒時，回給呼叫端的錯誤也不含私鑰內容。"""
    from mcp import types
    handler = server.mcp._mcp_server.request_handlers[types.CallToolRequest]
    req = types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(
        name="ssh_key_report", arguments={"public_key": FAKE_PRIV, "hosts": "r740"}))
    tok = server.current_agent.set("codex")
    try:
        out = asyncio.run(handler(req))
    finally:
        server.current_agent.reset(tok)
    dump = json.dumps(out.root.model_dump(mode="json"), ensure_ascii=False)
    assert out.root.isError and "私鑰" in dump and "b3BlbnNzaC1rZXktdjE" not in dump and db == []


def test_wrong_type_validation_error_not_echoed(db):
    """參數型別不對（例如把私鑰包成清單）：框架的驗證錯誤會引用輸入，這裡要換成固定訊息。"""
    from mcp import types
    handler = server.mcp._mcp_server.request_handlers[types.CallToolRequest]
    seed = base64.b64encode(_SEED).decode()
    for args in ({"public_key": [seed], "hosts": "r740"}, {"fingerprint": {"k": seed}, "hosts": "r740"}):
        req = types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(name="ssh_key_report", arguments=args))
        tok = server.current_agent.set("codex")
        try:
            out = asyncio.run(handler(req))
        finally:
            server.current_agent.reset(tok)
        dump = json.dumps(out.root.model_dump(mode="json"), ensure_ascii=False)
        assert out.root.isError and seed not in dump and seed[:20] not in dump and "型別不對" in dump
    assert db == []


@pytest.mark.parametrize("note", [
    "priv: 64:65:66:67:68:69:6a:6b:6c:6d:6e:6f",            # openssl pkey -text 的樣子
    "Private-Key: (256 bit)",
    "-----BEGIN PRIVATE KEY----- x",
    " ".join(_SEED.hex()[i:i + 16] for i in range(0, 64, 16)),  # 空白分段 hex
    '{"kty":"OKP","d":"abc"}',                                 # JWK
])
def test_split_or_labelled_private_forms_refused(db, note):
    with pytest.raises(ValueError):
        _as("codex", server.ssh_key_report, fingerprint=FP, hosts="r740", note=note)
    assert db == []


@pytest.mark.parametrize("hosts", ["gke-prod-cluster-default-pool-3f2a1b9c-x7kq", "kubernetes-production-worker-node-group-01.example.com",
                                   "k8sMaster1,k8sWorker1,k8sWorker2,k8sWorker3,k8sWorker4",
                                   "ESX7-HostA,ESX7-HostB,vCSA8-Prod,NSX4-Mgr01,vROps8-Node1",
                                   "MyNAS,HomeLab01,GPU-Box3,Win11-Dev,Ubuntu22-Srv,Debian12-Ct"])
def test_long_and_mixed_case_fleet_names_ok(db, hosts):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts=hosts, cluster="production-kubernetes-cluster-ap-northeast-1",
        note="~/.ssh/id_ed25519_github_actions_deploy_production")
    assert len(db) == 1


def test_whole_secret_as_one_host_refused(db):
    for h in (_SEED.hex()[:60], base64.b64encode(_SEED).decode().rstrip("=").replace("+", "a").replace("/", "b")):
        with pytest.raises(ValueError):
            _as("codex", server.ssh_key_report, fingerprint=FP, hosts=h)
    assert db == []


@pytest.mark.parametrize("q", [dict(agent=_SEED.hex()), dict(host=base64.b64encode(_SEED).decode()[:40].replace("+", "a").replace("/", "b")),
                               dict(agent="-----BEGIN OPENSSH PRIVATE KEY-----")])
def test_list_query_secret_not_echoed(db, q):
    with pytest.raises(ValueError) as e:
        _as("codex", server.ssh_key_list, **q)
    v = list(q.values())[0]
    assert v not in str(e.value) and v.lower() not in str(e.value)


def test_putty_fingerprint_line_accepted(db):
    out = _as("codex", server.ssh_key_report, fingerprint=f"ssh-ed25519 255 {FP}", hosts="r740")
    assert out["fingerprint"] == FP and out["action"] == "added"


@pytest.mark.parametrize("note", [
    "private key at ~/.ssh/id_ed25519", "給 R740 iDRAC 用", "WSL2 Ubuntu-24.04 的鑰匙", "C:\\Users\\LH317\\.ssh\\id_ed25519",
    "backup key 2026-12-13", "MyServerName key", "private-key: 存在 KeePass", "/etc/pve/priv/authorized_keys", "995 上的 /home/administrator/keys/id_rsa",
    "C:/ProgramData/ssh/administrators_authorized_keys", "網卡 aa:bb:cc:dd:ee:ff 那台", "prime1 機房", "priv: 放 vault",
    "Backup Key For Prod Server Number 2 In Rack A", "D:/HomeLab/Keys/R740_iDRAC9_Enterprise.pub",
    "Proxmox VE 8.3 cluster key, ProxyJump via pve1"])
def test_plain_notes_not_misflagged(db, note):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts="r740, 192.168.100.97, nas-ds920plus", note=note)
    assert db[0]["metadata"]["note"] == note


@pytest.mark.parametrize("hosts", ["db-01 db-02 db-03 db-04", "k8s-m1 k8s-w1 k8s-w2 k8s-w3 k8s-w4 k8s-w5 k8s-w6 k8s-w7",
                                   "r740xd2 r640xd1 r730xd3 r750xd4", "codex-desk.h.lh317.net, basalt.h.lh317.net",
                                   "nas-ds920plus w680 vm219 vm305 mac-mini-m4"])
def test_plain_hosts_not_misflagged(db, hosts):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts=hosts)
    assert len(db) == 1


def test_ipv6_hosts_and_lookup(db):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts="fe80::1, 2001:DB8:0::10")
    assert db[0]["metadata"]["hosts"] == "fe80::1,2001:db8::10"
    assert [w["agent"] for w in _as("claude", server.ssh_key_list, host="2001:db8::10")["who_can_reach"]] == ["codex"]


@pytest.mark.parametrize("ch", ["\u200b", "\u202e", "\U000e0041", "\x07"])
def test_note_invisible_chars_refused(db, ch):
    with pytest.raises(ValueError):
        _as("codex", server.ssh_key_report, fingerprint=FP, hosts="r740", note="正常" + ch + "備註")
    assert db == []


@pytest.mark.parametrize("sep", [" ", ":", "-"])
@pytest.mark.parametrize("step", [2, 4, 8])
def test_chunked_seed_in_note_refused(db, sep, step):
    """每幾碼夾一個分隔字元（貼錯時常見的樣子）。"""
    for raw in (_SEED.hex(), base64.b64encode(_SEED).decode()):
        note = sep.join(raw[i:i + step] for i in range(0, len(raw), step))[:80]
        with pytest.raises(ValueError):
            _as("codex", server.ssh_key_report, fingerprint=FP, hosts="r740", note=note)
    assert db == []


def test_cluster_reach_is_transitive():
    clusters = ssh_keys.clusters_of([{"hosts": ["h1"], "cluster": "c1"}, {"hosts": ["h1", "h2"], "cluster": "c2"},
                                     {"hosts": ["h2", "h3"], "cluster": "c3"}])
    r = ssh_keys.reach([{"hosts": [], "cluster": "c1"}], clusters)
    assert r["all"] == ["h1", "h2", "h3"] and list(r["clusters"]) == ["c1", "c2", "c3"]


def test_renamed_identity_still_owns_old_reports(db, monkeypatch):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts="pve1")
    db[0]["metadata"]["agent"] = "codex-old"  # 模擬改名前報的
    monkeypatch.setattr(server, "_canon", lambda n: ("codex" + n[len("codex-old"):]) if (n or "").startswith("codex-old") else n)
    assert list(server._feed(50)["ssh_keys"]) == ["codex"]
    assert _as("codex", server.ssh_key_report, fingerprint=FP, hosts="pve2")["action"] == "updated" and len(db) == 1
    assert _as("codex", server.ssh_key_remove, FP[:15])["removed"] == FP[:15] and db == []


@pytest.mark.parametrize("hosts", ["2001:0db8:85a3:0000:0000:8a2e:0370:7334", "2a01:4f8:c17:3b2e::1, 2a01:4f8:c17:3b2e::2",
                                   "fd12:3456:789a::1, fd12:3456:789a::2", "[2001:db8::1]", "db01, db02, cafe01, face02, bead03",
                                   "3f2a9c1b7d4e", "very-long-subdomain-name-for-testing.internal.example.corp.lh317.net"])
def test_ipv6_and_hexlike_hosts_not_misflagged(db, hosts):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts=hosts)
    assert len(db) == 1


def test_begin_rsa_prose_not_misflagged(db):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts="r740", note="begin RSA → ed25519 遷移，舊的 id_rsa 已刪")
    assert len(db) == 1


def test_ssh2_header_refused(db):
    with pytest.raises(ValueError):
        _as("codex", server.ssh_key_report, fingerprint=FP, hosts="r740", note="---- BEGIN SSH2 ENCRYPTED PRIVATE KEY ----")
    assert db == []


def test_long_identity_name_round_trip(db):
    name = "a" * 45
    out = _as(name, server.ssh_key_report, fingerprint=FP, hosts="pve1")
    assert out["mine"]["agent"] == name and len(out["mine"]["keys"]) == 1
    assert _as(name, server.ssh_key_list, agent="me")["agent"] == name
    assert _as(name, server.ssh_key_remove, FP[:15])["mine"]["keys"] == []


@pytest.mark.parametrize("hosts", [" ".join(f"db{i:02d}" for i in range(1, 11)), " ".join(f"dc{i:02d}" for i in range(1, 13)),
                                   " ".join(f"db{i}" for i in range(1, 15)), "ab01 ab02 ab03 cd01 cd02 ef01 ef02 ef03"])
def test_serial_host_names_not_misflagged(db, hosts):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts=hosts)
    assert len(db) == 1


def test_full_ipv6_in_note_ok_and_scope_id_refused(db):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts="r740", note="在 2001:0db8:85a3:0000:0000:8a2e:0370:7334 上")
    with pytest.raises(ValueError):
        _as("codex", server.ssh_key_report, fingerprint=FP2, hosts="fe80::1%" + "ab" * 32)
    assert len(db) == 1


def test_remove_with_board_prefix_without_sha256(db):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts="r740")
    assert _as("codex", server.ssh_key_remove, FP[7:15])["removed"] == FP[:15] and db == []


def test_tab_separated_public_key_in_fingerprint_field(db):
    assert _as("codex", server.ssh_key_report, fingerprint=PUB.replace(" ", "\t"), hosts="r740")["fingerprint"] == FP


@pytest.mark.parametrize("kw", [dict(note="-" * 50000), dict(note="a" * 50000), dict(hosts="a" * 50000),
                                dict(fingerprint="-" * 50000), dict(public_key="-" * 50000), dict(cluster="f" * 50000)])
def test_huge_input_rejected_fast(db, kw):
    import time
    args = {"fingerprint": FP, "hosts": "r740", **kw}
    if "public_key" in kw:
        args.pop("fingerprint")
    t = time.perf_counter()
    with pytest.raises(ValueError):
        _as("codex", server.ssh_key_report, **args)
    assert time.perf_counter() - t < 0.5 and db == []


def test_regex_worst_cases_fast():
    import time
    for s in ("-" * 20000, "a" * 20000, "0" * 20000, "a:" * 10000):
        t = time.perf_counter()
        ssh_keys.looks_private(s)
        ssh_keys.secretish(s)
        assert time.perf_counter() - t < 0.5, s[:4]
    t = time.perf_counter()
    for q in (dict(agent="a" * 50000), dict(host="-" * 50000)):
        with pytest.raises(ValueError):
            server._sshkey_list(**q)
    with pytest.raises(ValueError):
        server._sshkey_remove("codex", "-" * 50000)
    assert time.perf_counter() - t < 0.5


@pytest.mark.parametrize("sep", ["    ", "\n    ", "\n", "\t"])
def test_indented_or_wide_spaced_secret_refused(db, sep):
    """檢查的是收合空白後實際會存的樣子：縮排、多個空白隔開也擋。"""
    for raw, step in ((_SEED.hex(), 16), (base64.b64encode(_SEED).decode(), 4), (base64.b64encode(_SEED).decode(), 11)):
        note = sep.join(raw[i:i + step] for i in range(0, len(raw), step))
        with pytest.raises(ValueError):
            _as("codex", server.ssh_key_report, fingerprint=FP, hosts="r740", note=note)
    assert db == []


@pytest.mark.parametrize("note", ["~/.ssh/id_rsa_GitLab_CI on MacBookPro M1 (2021)", "~/.ssh/id_ed25519_GitHub on MacBookAir M2",
                                  "WSL2 Ubuntu on ThinkPad X1C Gen9", "Termius on iPadPro M4 and iPhone15Pro",
                                  "Key for K8s v1.29 cluster nodes M1 M2 W1 W2 W3 on ESXi 8U2", "priv: 10 台機器用", "權限 priv: 00 級",
                                  '"d": 盤 D 槽', "exponent1: 12 次", "Private-MAC 不知道是什麼",
                                  "1Password SSH agent on MacStudio M2Ultra", "from Win11 23H2 OpenSSH 9.5p1"])
def test_more_plain_notes_not_misflagged(db, note):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts="r740", note=note)
    assert len(db) == 1


def test_ip_normalized_for_lookup(db):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts="10.0.0.5, R740.LAN.")
    assert db[0]["metadata"]["hosts"] == "10.0.0.5,r740.lan"
    with pytest.raises(ValueError):
        _as("codex", server.ssh_key_report, fingerprint=FP2, hosts="192.168.001.010")
    assert _as("claude", server.ssh_key_list, host="r740.lan")["who_can_reach"][0]["agent"] == "codex"


def test_reach_long_chain_fast():
    import time
    clusters = {f"c{i}": [f"h{i}", f"h{i + 1}"] for i in range(600)}
    t = time.perf_counter()
    r = ssh_keys.reach([{"hosts": ["h600"], "cluster": ""}], clusters)
    assert len(r["all"]) == 601 and time.perf_counter() - t < 0.2


def test_named_mixed_case_machines_ok(db):
    _as("codex", server.ssh_key_report, fingerprint=FP,
        hosts="HP-ProLiant-DL380-Gen10, dc1-RACK07-U22-node3, AzureVM-ProdWeb01-EastAsia, Pi4B-8GB-HomeAssistant",
        cluster="Prod-K8s-ApNortheast1", note="~/.ssh/AzureDevOps_ProdDeployKey01")
    assert len(db) == 1


def test_remove_accepts_whole_keygen_line(db):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts="r740")
    assert _as("codex", server.ssh_key_remove, f"256 {FP} me@x (ED25519)")["removed"] == FP[:15] and db == []


@pytest.mark.parametrize("hosts", ["Win-Srv-2022-Std-Tpe-01", "Sql-Srv-2019-Ent-Prod", "Pve-R740-Gpu-4090-Lab", "Tpe-Dc1-R740-Pve-Node3",
                                   "Dev-Win-11-Pro-23H2-Vm", "MyMacBookPro2023M2Max"])
def test_three_letter_abbrev_names_ok(db, hosts):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts=hosts, note="~/.ssh/id_ed25519-sk_YubiKey5Nano")
    assert len(db) == 1


def test_unsegmented_base64url_seed_refused(db):
    """一整串 43 碼 base64url（ed25519 種子、JWK 的 d 值）：機率型判斷，固定亂數種子下 300 把最多漏 2 把。"""
    import random
    rnd = random.Random(3)
    leaked = 0
    for _ in range(300):
        seed = base64.urlsafe_b64encode(bytes(rnd.randrange(256) for _ in range(32))).decode().rstrip("=")
        try:
            ssh_keys.normalize(fingerprint=FP, hosts="r740", note=seed)
            leaked += 1
        except ssh_keys.SshKeyError:
            pass
    assert leaked <= 2


@pytest.mark.parametrize("note", ["同一把也放在 Web01 Web02 Web03 Web04 Web05 Web06 Web07 Web08", "也通 Dev1 Dev2 Stg1 Stg2 Prd1 Prd2 Prd3",
                                  "k8sMaster1 k8sWorker1 k8sWorker2 k8sWorker3 的 ~/.ssh/id_ed25519",
                                  "MBP14 MBP16 iMac27 MacPro Mini2 MacStudio", "node-A1 node-B2 node-C3 node-D4 node-E5 node-F6"])
def test_fleet_lists_in_note_ok(db, note):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts="r740", note=note)
    assert len(db) == 1


def test_numeric_alias_host_ok(db):
    _as("codex", server.ssh_key_report, fingerprint=FP, hosts="995, 305")
    assert db[0]["metadata"]["hosts"] == "995,305"
    assert _as("claude", server.ssh_key_list, host="995")["who_can_reach"][0]["agent"] == "codex"


def test_rsa4096_pub_in_fingerprint_field_ok(db):
    blob = b"\x00\x00\x00\x07ssh-rsa" + b"\x00\x00\x00\x03\x01\x00\x01" + b"\x00\x00\x02\x01\x00" + bytes(range(256)) * 2
    line = "ssh-rsa " + base64.b64encode(blob).decode() + " me@host"
    assert len(line) > 600
    assert _as("codex", server.ssh_key_report, fingerprint=line, hosts="r740")["action"] == "added"


def test_ipv6_compressed_edges_not_secret():
    import ssh_keys as k
    for ip in ("2001:db8:1234:5678:9abc:def0:1234::", "::ffff:10.0.0.1", "::1"):
        assert not k.secretish(ip), ip
        assert not k.secretish("主機在 " + ip + " 那台"), ip
