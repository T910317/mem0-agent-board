"""rt_client.py ssh（2026-12-23）：一行做完「領一次性憑證 → 連線 → 刪掉臨時鑰匙」。
- 交給圓桌的只有公鑰；私鑰不出暫存資料夾、不印出來；不管成功失敗，結束後暫存資料夾都不在
- ssh 只用這張憑證（不試本機其他鑰匙、不留共用連線）
- 圓桌拒發、連不上、回的不是憑證：不叫 ssh，回 3，把圓桌說的原因講出來
"""
import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))
import rt_client as C  # noqa: E402

pytestmark = pytest.mark.skipif(not shutil.which("ssh-keygen") or os.name == "nt", reason="需要 ssh-keygen")


def args(**kw):
    base = dict(host="w680", rw=False, reason="看溫度", minutes=10, addr="", user="", port=22, command=[])
    base.update(kw)
    return argparse.Namespace(**base)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """假的 ssh（把收到的參數和當下暫存資料夾裡有什麼記下來）＋假的圓桌（用臨時 CA 真的簽一張）。"""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "ssh.json"
    fake = bindir / "ssh"
    fake.write_text(f"""#!{sys.executable}
import json, os, sys
a = sys.argv[1:]
key = a[a.index("-i") + 1]
d = os.path.dirname(key)
json.dump({{"argv": a, "dir": d, "files": sorted(os.listdir(d)), "mode": oct(os.stat(d).st_mode & 0o777),
           "cert": open(key + "-cert.pub").read()}}, open({str(log)!r}, "w"))
sys.exit(7)
""")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    real_keygen = os.path.dirname(shutil.which("ssh-keygen"))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{real_keygen}{os.pathsep}{os.environ['PATH']}")
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / "ca")], check=True)
    seen = {}

    def call_text(ep, tool, a, timeout=60):
        seen.update(tool=tool, args=a, ep=ep)
        pub = tmp_path / "in.pub"
        pub.write_text(a["public_key"] + "\n")
        subprocess.run(["ssh-keygen", "-q", "-s", str(tmp_path / "ca"), "-I", "t", "-n", f"{a['host']}-{a['mode']}",
                        "-V", "+5m", str(pub)], check=True)
        return False, json.dumps({"cert": (tmp_path / "in-cert.pub").read_text().strip(), "principal": f"{a['host']}-{a['mode']}",
                                  "valid_minutes": 5})

    monkeypatch.setattr(C, "call_text", call_text)
    monkeypatch.setattr(C, "endpoint", lambda: ("http://rt.invalid/mcp", "tok"))
    monkeypatch.setattr(C, "CONF_FILE", tmp_path / "client.json")
    return {"log": log, "seen": seen, "tmp": tmp_path}


def test_happy_path(env, capsys):
    rc = C.ssh_run(args(command=["nvidia-smi", "-L"]))
    assert rc == 7                                                   # 遠端命令的結束碼原樣傳回
    got = json.loads(env["log"].read_text())
    seen = env["seen"]
    assert seen["tool"] == "ssh_cert_request" and seen["args"]["host"] == "w680" and seen["args"]["mode"] == "ro"
    assert seen["args"]["reason"] == "看溫度" and seen["args"]["public_key"].startswith("ssh-ed25519 ")
    assert "PRIVATE" not in json.dumps(seen["args"])                 # 交出去的只有公鑰
    a = got["argv"]
    assert a[-3:] == ["claude-ro@w680", "nvidia-smi", "-L"]
    for opt in ("IdentitiesOnly=yes", "IdentityAgent=none", "ControlMaster=no", "ControlPath=none", "ForwardAgent=no",
                "BatchMode=yes"):
        assert opt in a
    assert got["files"] == ["k", "k-cert.pub", "k.pub"] and got["mode"] == "0o700"
    assert "-cert-v01@openssh.com" in got["cert"]
    assert not os.path.exists(got["dir"])                            # 用完整個暫存資料夾刪掉
    out = capsys.readouterr()
    assert "PRIVATE" not in out.out + out.err and "w680-ro" in out.err


def test_rw_user_addr_port_and_interactive(env):
    (env["tmp"] / "client.json").write_text(json.dumps({"ssh_hosts": {"gb10-2cfb": "192.0.2.237"}}))
    C.ssh_run(args(host="GB10-2CFB", rw=True, port=2222))
    a = json.loads(env["log"].read_text())["argv"]
    assert env["seen"]["args"]["mode"] == "rw" and env["seen"]["args"]["host"] == "gb10-2cfb"
    assert a[-1] == "claude-rw@192.0.2.237" and a[a.index("-p") + 1] == "2222"   # 位址查 client.json，帳號跟著模式
    assert "BatchMode=yes" not in a                                              # 沒給命令＝互動終端機
    C.ssh_run(args(addr="192.0.2.9", user="svc_ro"))
    assert json.loads(env["log"].read_text())["argv"][-1] == "svc_ro@192.0.2.9"


@pytest.mark.parametrize("kw", [dict(host="-oProxyCommand=id"), dict(host="a b"), dict(host="root@w680"), dict(addr="-oX=y"),
                                dict(addr="h;id"), dict(user="-l"), dict(user="a@b"), dict(host="")])
def test_option_injection_refused(env, kw):
    assert C.ssh_run(args(**kw)) == 3
    assert not env["log"].exists() and not env["seen"]               # 沒問圓桌、也沒叫 ssh


def _no_leftovers(before):
    import tempfile
    return sorted(p for p in os.listdir(tempfile.gettempdir()) if p.startswith("rt-ssh-")) == before


@pytest.mark.parametrize("reply,needle", [
    ((True, "權限表沒有授權 codex 用 rw 進 w680（你目前能領：w680(ro)）"), "權限表沒有授權"),
    ((False, "不是 JSON"), "看不懂"),
    ((False, json.dumps({"principal": "w680-ro"})), "看不懂"),
    ((False, json.dumps({"cert": "-----BEGIN OPENSSH PRIVATE KEY-----"})), "不是一張 SSH 憑證"),
    ((False, json.dumps({"cert": "ssh-ed25519-cert-v01@openssh.com AAAA\nProxyCommand evil"})), "不是一張 SSH 憑證"),
])
def test_refusals_do_not_run_ssh(env, monkeypatch, capsys, reply, needle):
    import tempfile
    before = sorted(p for p in os.listdir(tempfile.gettempdir()) if p.startswith("rt-ssh-"))
    monkeypatch.setattr(C, "call_text", lambda *a, **k: reply)
    assert C.ssh_run(args(rw=True)) == 3
    assert needle in capsys.readouterr().err and not env["log"].exists()
    assert _no_leftovers(before)


def test_roundtable_down(env, monkeypatch, capsys):
    def boom(*a, **k):
        raise OSError("connection refused")
    monkeypatch.setattr(C, "call_text", boom)
    assert C.ssh_run(args()) == 3
    assert "連不上圓桌" in capsys.readouterr().err and not env["log"].exists()


def test_no_token(env, monkeypatch, capsys):
    monkeypatch.setattr(C, "endpoint", lambda: ("http://rt.invalid/mcp", ""))
    assert C.ssh_run(args()) == 3 and "權杖" in capsys.readouterr().err


def test_cli_wiring(env, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["rt_client.py", "ssh", "w680", "--rw", "--reason", "重啟服務", "--", "systemctl", "status", "x"])
    assert C.main() == 7
    assert json.loads(env["log"].read_text())["argv"][-4:] == ["claude-rw@w680", "systemctl", "status", "x"]
    assert env["seen"]["args"]["reason"] == "重啟服務" and env["seen"]["args"]["mode"] == "rw"
    monkeypatch.setattr(sys, "argv", ["rt_client.py", "ssh", "w680", "--", "ls", "--rw", "--reason", "x"])  # 命令自己的選項不被吃掉
    C.main()
    assert json.loads(env["log"].read_text())["argv"][-5:] == ["claude-ro@w680", "ls", "--rw", "--reason", "x"]
    assert env["seen"]["args"]["mode"] == "ro"
