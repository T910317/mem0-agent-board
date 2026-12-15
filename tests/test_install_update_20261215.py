"""./install.sh update（自動更新）：用假的 docker／curl 跑真的 install.sh，檢查
沒新提交安靜結束、有新提交就快轉並登記、驗收沒過會退回並記住失敗提交、本機改過或大版號跳號就擋下。"""
import os
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(shutil.which("git") is None or shutil.which("bash") is None, reason="要 git 與 bash")

FAKE_DOCKER = "#!/bin/sh\nexit 0\n"
# 假 curl：/health 回目前 RT_COMMIT（FAIL_COMMIT 那個提交就假裝儲存層壞了）；/mcp 一律成功並把參數記到 CALLS
FAKE_CURL = r'''#!/bin/bash
url="${@: -1}"
for a in "$@"; do case "$a" in \{*) printf '%s\n' "$a" >> "$CALLS" ;; esac; done
case "$url" in
  */health) ok=true; [ "${RT_COMMIT}" = "${FAIL_COMMIT:-none}" ] && ok=false
            printf '{"ok": true, "commit": "%s", "store_ok": %s}' "$RT_COMMIT" "$ok" ;;
  *) printf '{"result":{"isError":false}}' ;;
esac
'''


def sh(cwd, *args, env=None, check=True):
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, check=check)


def commit(repo, msg, release=None):
    srv = repo / "server" / "server.py"
    text = srv.read_text(encoding="utf-8")
    if release:
        import re
        text = re.sub(r'^RT_RELEASE = ".*"$', f'RT_RELEASE = "{release}"', text, count=1, flags=re.M)
    srv.write_text(text + f"\n# {msg}\n", encoding="utf-8")
    sh(repo, "git", "commit", "-qam", msg)
    return sh(repo, "git", "rev-parse", "--short=12", "HEAD").stdout.strip()


@pytest.fixture()
def setup(tmp_path):
    up = tmp_path / "up"
    (up / "server").mkdir(parents=True)
    shutil.copy(ROOT / "install.sh", up / "install.sh")
    shutil.copy(ROOT / "server" / "server.py", up / "server" / "server.py")
    (up / ".gitignore").write_text(".env\n.update.lock\n.update.failed\n")
    sh(up, "git", "init", "-q", "-b", "main")
    sh(up, "git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init", "--allow-empty")
    sh(up, "git", "add", "-A")
    sh(up, "git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        sh(up, "git", "config", k, v)
    prod = tmp_path / "prod"
    sh(tmp_path, "git", "clone", "-q", str(up), str(prod))
    (prod / ".env").write_text("MCP_TOKEN_CLAUDE=tok\nRT_PORT=8890\n")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name, body in (("docker", FAKE_DOCKER), ("curl", FAKE_CURL), ("sleep", "#!/bin/sh\nexit 0\n")):
        (bin_ / name).write_text(body)
        (bin_ / name).chmod(0o755)
    calls = tmp_path / "calls.txt"
    env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "CALLS": str(calls), "RT_UPDATE_NAME": "測試圓桌"}
    env.pop("RT_COMMIT", None)
    return up, prod, env, calls


def run(prod, env, **extra):
    return sh(prod, "bash", "install.sh", "update", env={**env, **extra}, check=False)


def notes(calls):
    return [l for l in calls.read_text(encoding="utf-8").splitlines() if '"memory_add"' in l or '"project":"versions"' in l] if calls.exists() else []


def test_no_change_is_silent(setup):
    up, prod, env, calls = setup
    r = run(prod, env)
    assert r.returncode == 0 and r.stdout == "" and notes(calls) == []


def test_new_commit_fast_forwards_and_registers(setup):
    up, prod, env, calls = setup
    new = commit(up, "新功能")
    r = run(prod, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sh(prod, "git", "rev-parse", "--short=12", "HEAD").stdout.strip() == new
    n = notes(calls)
    assert len(n) == 1 and "版本更新：測試圓桌" in n[0] and new in n[0] and "回滾" in n[0]
    assert run(prod, env).stdout == ""  # 再跑一次：沒新東西


def test_failed_gate_rolls_back_and_remembers(setup):
    up, prod, env, calls = setup
    old = sh(prod, "git", "rev-parse", "--short=12", "HEAD").stdout.strip()
    bad = commit(up, "壞掉的版本")
    r = run(prod, env, FAIL_COMMIT=bad)
    assert r.returncode != 0
    assert sh(prod, "git", "rev-parse", "--short=12", "HEAD").stdout.strip() == old
    assert (prod / ".update.failed").read_text().strip() == bad
    assert any("失敗已退回" in l for l in notes(calls))
    before = len(notes(calls))
    r = run(prod, env, FAIL_COMMIT=bad)  # 同一個壞提交不再重試
    assert r.returncode == 0 and len(notes(calls)) == before
    good = commit(up, "修好了")
    assert run(prod, env, FAIL_COMMIT=bad).returncode == 0
    assert sh(prod, "git", "rev-parse", "--short=12", "HEAD").stdout.strip() == good


def test_local_edits_block(setup):
    up, prod, env, calls = setup
    commit(up, "新功能")
    (prod / "server" / "server.py").write_text("# 有人在正式機上手改\n", encoding="utf-8")
    r = run(prod, env)
    assert r.returncode != 0 and any("被擋" in l for l in notes(calls))


def test_major_jump_blocks_unless_allowed(setup):
    up, prod, env, calls = setup
    new = commit(up, "大改版", release="9.0.0")
    r = run(prod, env)
    assert r.returncode != 0 and any("大版號跳號" in l for l in notes(calls))
    r = run(prod, env, RT_UPDATE_MAJOR="1")
    assert r.returncode == 0 and sh(prod, "git", "rev-parse", "--short=12", "HEAD").stdout.strip() == new
