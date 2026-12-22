"""一次性 SSH 鑰匙的權限表分組（2026-12-23）：
- groups（身分組）、host_groups（主機組）用 "@組名" 引用，讀進來就展開；沒用分組的舊權限表結果不變
- 同一個身分從單獨寫和所屬的組拿到的權限合起來算；組外的人、組外的機器一樣被拒
- 分組寫錯（沒定義的組、空的組、組裡放組、from 寫兩處、主機組設 snapshot…）整份停用，一張都不簽
"""
import json
import shutil
import subprocess

import pytest

import ssh_certs

pytestmark = pytest.mark.skipif(not shutil.which("ssh-keygen"), reason="需要 ssh-keygen")

BASE = {"max_minutes": 15,
        "groups": {"ops": ["codex-mini", "claude-mini"], "readers": ["claude-chat", "hermes"]},
        "host_groups": {"spark": ["gpu-a", "gpu-b"], "pve": ["r740", "t140", "r540"]},
        "hosts": {"@spark": {"from": "192.0.2.99/32,192.0.2.4/32"}, "kali": {"from": "192.0.2.99/32"}},
        "grants": {"@ops": {"@spark": ["ro", "rw"], "@pve": ["ro"], "kali": ["ro"]},
                   "@readers": {"@spark": ["ro"]},
                   "claude-mini": {"kali": ["rw"], "w680": ["ro"]}}}


def _keygen(path):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)
    return (path.parent / (path.name + ".pub")).read_text().strip()


@pytest.fixture
def ca(tmp_path, monkeypatch):
    _keygen(tmp_path / "ca_key")
    monkeypatch.setenv("RT_SSH_CA_KEY", str(tmp_path / "ca_key"))
    monkeypatch.setenv("RT_SSH_ACL", str(tmp_path / "acl.json"))
    ssh_certs._recent.clear()
    return tmp_path


def _load(ca, acl):
    (ca / "acl.json").write_text(acl if isinstance(acl, str) else json.dumps(acl), encoding="utf-8")
    return ssh_certs.load_acl(str(ca / "acl.json"))


def _with(**changes):
    acl = json.loads(json.dumps(BASE))
    acl.update(changes)
    return acl


def test_groups_expand_to_plain_table(ca):
    acl = _load(ca, BASE)
    g = acl["grants"]
    assert set(g) == {"codex-mini", "claude-mini", "claude-chat", "hermes"}  # 組名本身不會變成一個身分
    assert g["codex-mini"] == {"gpu-a": ["ro", "rw"], "gpu-b": ["ro", "rw"], "r740": ["ro"], "t140": ["ro"],
                               "r540": ["ro"], "kali": ["ro"]}
    assert g["claude-chat"] == {"gpu-a": ["ro"], "gpu-b": ["ro"]}
    assert g["claude-mini"]["kali"] == ["ro", "rw"] and g["claude-mini"]["w680"] == ["ro"]  # 單獨寫的跟組給的合起來
    assert acl["hosts"]["gpu-a"]["from"] == acl["hosts"]["gpu-b"]["from"] == "192.0.2.99/32,192.0.2.4/32"
    assert acl["hosts"]["kali"]["from"] == "192.0.2.99/32" and "r740" not in acl["hosts"]


def test_same_result_as_writing_it_out_by_hand(ca):
    by_hand = {"max_minutes": 15,
               "hosts": {"gpu-a": {"from": "192.0.2.99/32,192.0.2.4/32"}, "gpu-b": {"from": "192.0.2.99/32,192.0.2.4/32"},
                         "kali": {"from": "192.0.2.99/32"}},
               "grants": {"codex-mini": {"gpu-a": ["ro", "rw"], "gpu-b": ["ro", "rw"], "r740": ["ro"], "t140": ["ro"],
                                         "r540": ["ro"], "kali": ["ro"]},
                          "claude-mini": {"gpu-a": ["ro", "rw"], "gpu-b": ["ro", "rw"], "r740": ["ro"], "t140": ["ro"],
                                          "r540": ["ro"], "kali": ["ro", "rw"], "w680": ["ro"]},
                          "claude-chat": {"gpu-a": ["ro"], "gpu-b": ["ro"]}, "hermes": {"gpu-a": ["ro"], "gpu-b": ["ro"]}}}
    assert _load(ca, BASE) == _load(ca, by_hand)


def test_issue_through_groups(ca, tmp_path):
    _load(ca, BASE)
    pub = _keygen(tmp_path / "k")
    out = ssh_certs.issue("codex-mini", "gpu-b", pub, "rw", 5, "換風扇曲線")
    assert out["principal"] == "gpu-b-rw"
    p = tmp_path / "c-cert.pub"
    p.write_text(out["cert"] + "\n")
    info = subprocess.run(["ssh-keygen", "-L", "-f", str(p)], capture_output=True, text=True, check=True).stdout
    assert "source-address 192.0.2.99/32,192.0.2.4/32" in info  # 主機組的來源限制有寫進憑證


@pytest.mark.parametrize("who,host,mode", [
    ("claude-chat", "gpu-a", "rw"),   # 唯讀組拿不到可寫
    ("claude-chat", "r740", "ro"),    # 唯讀組沒有這組主機
    ("hermes", "kali", "ro"),         # 組沒給這台
    ("codex-mini", "kali", "rw"),     # rw 只單獨給了 claude-mini，同組的別人沒有
    ("codex-vm228", "gpu-a", "ro"),   # 不在任何組
    ("ops", "gpu-a", "ro"),           # 組名不是身分
    ("@ops", "gpu-a", "ro"),
    ("codex-mini", "@spark", "ro"),   # 領證時不能寫組名
    ("codex-mini", "spark", "ro"),
])
def test_outside_the_group_still_denied(ca, tmp_path, who, host, mode):
    _load(ca, BASE)
    with pytest.raises(ValueError):
        ssh_certs.issue(who, host, _keygen(tmp_path / "k"), mode)


def test_denied_message_lists_expanded_hosts(ca, tmp_path):
    _load(ca, BASE)
    with pytest.raises(ValueError, match=r"gpu-a\(ro\)、gpu-b\(ro\)"):
        ssh_certs.issue("claude-chat", "r740", _keygen(tmp_path / "k"), "ro")


def test_removing_member_revokes(ca, tmp_path):
    pub = _keygen(tmp_path / "k")
    _load(ca, BASE)
    ssh_certs.issue("hermes", "gpu-a", pub)
    _load(ca, _with(groups={"ops": ["codex-mini", "claude-mini"], "readers": ["claude-chat"]}))
    with pytest.raises(ValueError, match="沒有授權"):
        ssh_certs.issue("hermes", "gpu-a", pub)


def test_group_names_case_insensitive(ca):
    acl = _load(ca, {"groups": {"Ops": ["Codex-Mini"]}, "host_groups": {"Spark": ["GPU-A"]},
                     "grants": {"@OPS": {"@spark": "ro"}}})
    assert acl["grants"] == {"codex-mini": {"gpu-a": ["ro"]}}


def test_unused_group_is_harmless(ca):
    acl = _load(ca, {"groups": {"later": ["codex-mini"]}, "grants": {"claude-chat": {"w680": ["ro"]}}})
    assert acl["grants"] == {"claude-chat": {"w680": ["ro"]}}


BAD = [
    _with(grants={"@nobody": {"w680": ["ro"]}}),                                  # 沒定義的身分組
    _with(grants={"@ops": {"@nowhere": ["ro"]}}),                                 # 沒定義的主機組
    _with(grants={"@spark": {"w680": ["ro"]}}),                                   # 把主機組當身分組用
    _with(grants={"@ops": {"@readers": ["ro"]}}),                                 # 把身分組當主機組用
    _with(hosts={"@ops": {"from": "192.0.2.99/32"}}),                             # hosts 裡用了身分組
    _with(groups={"ops": []}),                                                    # 空的組
    _with(groups={"ops": "codex-mini"}),                                          # 不是一串
    _with(groups={"ops": ["codex-mini", 7]}),
    _with(groups=["ops"]),
    _with(groups={"@ops": ["codex-mini"]}),                                       # 定義時不寫 @
    _with(groups={"o p s": ["codex-mini"]}),
    _with(groups={"ops": ["codex-mini", "@readers"], "readers": ["claude-chat"]}),  # 組裡放組
    _with(groups={"ops": ["codex-mini", "Codex-Mini"]}),                          # 同一個成員兩次
    _with(groups={"ops": ["codex mini"]}),                                        # 成員名不合法
    _with(host_groups={"spark": ["gpu-a", "root@gpu-b"]}),
    _with(host_groups={"spark": ["gpu-a", "@pve"], "pve": ["r740"]}),
    _with(Groups={"x": ["codex-mini"]}),                                          # 欄位大小寫打錯
    _with(hosts={"@spark": {"from": "192.0.2.99/32"}, "gpu-a": {"from": "192.0.2.4/32"}}),  # 同一台 from 兩處
    _with(host_groups={"spark": ["gpu-a", "gpu-b"], "pve": ["r740", "t140", "r540"], "both": ["gpu-a"]},
          hosts={"@spark": {"from": "192.0.2.99/32"}, "@both": {"from": "192.0.2.4/32"}}),
    _with(hosts={"@spark": {"from": "192.0.2.99/32", "snapshot": {"node": "pve1", "vmid": 111}}}),  # 主機組不能設快照
    _with(hosts={"@spark": {}}),
    _with(host_groups={"spark": ["gpu-a", "gpu-b"], "pve": ["r740"], "idle": ["nas"]},
          hosts={"@idle": {"from": "192.0.2.99/32"}}),                            # 這組主機沒有人被授權
    _with(grants={"@ops": {"@spark": ["ro", "root"]}}),
    _with(grants={"@ops": {"@spark": []}}),
    _with(grants={"ops": {"w680": ["ro"]}}),                                      # 忘了寫 @：跟組名同名的身分
    _with(grants={"@ops": {"spark": ["ro"]}}),                                    # 忘了寫 @：跟主機組同名的主機
    _with(hosts={"spark": {"from": "192.0.2.99/32"}}),
    {"groups": {"x": ["\u212a"]}, "grants": {"@x": {"w680": ["ro"]}}},            # 轉小寫後變成 k 的怪字
    {"grants": {"\u212a": {"w680": ["ro"]}}},
    pytest.param('{"grants":' + "[" * 100000 + "]" * 100000 + "}", id="nested-too-deep"),  # 不給短名字的話，20 萬字會變成測試名塞進環境變數
    '{"groups": {"ops": ["a"], "ops": ["b"]}, "grants": {"@ops": {"w680": ["ro"]}}}',  # JSON 重複欄位
    '{"groups": {"ops": ["a"], "OPS": ["b"]}, "grants": {"@ops": {"w680": ["ro"]}}}',  # 大小寫不同的同名組
    '{"groups": {"ops": ["a"]}, "grants": {"@ops": {"w680": ["ro"]}, "@OPS": {"w680": ["rw"]}}}',
    '{"host_groups": {"s": ["gpu-a"]}, "grants": {"a": {"@s": ["ro"], "@S": ["rw"]}}}',
    '{"host_groups": {"s": ["gpu-a"]}, "hosts": {"@s": {"from": "192.0.2.9"}, "@S": {"from": "192.0.2.8"}}, "grants": {"a": {"@s": ["ro"]}}}',
]


@pytest.mark.parametrize("acl", BAD)
def test_group_mistakes_fail_closed(ca, tmp_path, acl):
    with pytest.raises(ValueError, match="權限表"):
        _load(ca, acl)
    with pytest.raises(ValueError, match="權限表"):  # 原本有權限的人這時也領不到：整份停用
        ssh_certs.issue("codex-mini", "gpu-a", _keygen(tmp_path / "k"), "ro")


def test_snapshot_on_single_host_inside_group_ok(ca):
    acl = _load(ca, {"host_groups": {"lab": ["kali", "win-lab"]},
                     "hosts": {"@lab": {"from": "192.0.2.99/32"}, "kali": {"snapshot": {"node": "pve1", "vmid": 111}}},
                     "grants": {"codex-mini": {"@lab": ["ro"]}}})
    assert acl["hosts"]["kali"]["from"] == "192.0.2.99/32" and acl["hosts"]["kali"]["snapshot"]["vmid"] == 111
    assert "snapshot" not in acl["hosts"]["win-lab"]
