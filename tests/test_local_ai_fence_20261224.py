"""本地模型的圍欄 tools/local-ai-fence.sh（2026-12-24）：用真的 bubblewrap 跑。
- 名單沒寫的家目錄內容、別人的程序與環境變數、/run 裡的控制口，裡面都看不到；名單上的照常讀寫
- 名單寫錯（放進鑰匙、整個家目錄、不存在的路徑）或圍欄起不來：不跑，不會退回「沒有圍欄照跑」
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

FENCE = Path(__file__).resolve().parents[1] / "tools" / "local-ai-fence.sh"
AS = []
if os.name != "nt" and os.getuid() == 0:   # 測試機是 root 時換一般帳號跑（腳本拒絕 root）
    AS = ["setpriv", "--reuid=65534", "--regid=65534", "--clear-groups"]


def _works():
    if os.name == "nt" or not shutil.which("bwrap") or (AS and not shutil.which("setpriv")):
        return False
    return subprocess.run(AS + ["bwrap", "--unshare-user", "--unshare-pid", "--ro-bind", "/", "/", "--proc", "/proc", "true"],
                          capture_output=True).returncode == 0


pytestmark = pytest.mark.skipif(not _works(), reason="需要能用的 bubblewrap")


@pytest.fixture
def home():
    import tempfile
    d = Path(tempfile.mkdtemp(prefix="fence-", dir="/var/tmp"))
    h = d / "u"
    for p in (".ssh", ".claude/projects", ".config/gh", ".config/orca", "bots/fish/.git/hooks", "data"):
        (h / p).mkdir(parents=True)
    for p in (".ssh/id", ".claude.json", ".claude/projects/log", ".config/gh/hosts.yml", ".config/orca/db", "new-ai-key", "data/x"):
        (h / p).write_text("SECRET")
    (h / "bots/fish/.git/config").write_text("[core]\n")
    (h / "fish.json").write_text("mine")
    (h / ".config/local-ai-fence.conf").write_text("# 名單\nrepo ~/bots/fish\nro ~/data\nmap ~/fish.json ~/.config/opencode/opencode.json\nenv KEEP_ME")
    if AS:
        subprocess.run(["chown", "-R", "65534:65534", str(d)], check=True)
    yield h
    shutil.rmtree(d, ignore_errors=True)


def run(home, *cmd, cwd="bots/fish", mode="run", **env):
    return subprocess.run(AS + ["bash", str(FENCE), mode, *cmd], cwd=home / cwd, capture_output=True, text=True, timeout=60,
                          stdin=subprocess.DEVNULL, env={"PATH": os.environ["PATH"], "HOME": str(home), **env})


def test_keys_hidden_and_work_still_works(home):
    r = run(home, "sh", "-c", "grep -rl SECRET $HOME 2>/dev/null; echo hi > note; cat note ~/.config/opencode/opencode.json; echo no > ~/data/x")
    assert r.stdout == f"{home}/data/x\nhi\nmine", r
    assert (home / "bots/fish/note").read_text() == "hi\n" and (home / "data/x").read_text() == "SECRET"


def test_cannot_plant_for_others(home):
    run(home, "sh", "-c", "echo x > .git/hooks/pre-commit; echo x >> .git/config; mkdir -p ~/.ssh ~/.config/systemd/user; echo x > ~/.ssh/authorized_keys; echo x > ~/.bashrc")
    assert not (home / "bots/fish/.git/hooks/pre-commit").exists() and (home / "bots/fish/.git/config").read_text() == "[core]\n"
    assert not (home / ".ssh/authorized_keys").exists() and not (home / ".bashrc").exists()


def test_other_processes_env_and_sockets_hidden(home):
    p = subprocess.Popen(AS + ["sleep", "30"], env={"TOKEN_OF_CLAUDE": "SECRET"})
    try:
        r = run(home, "sh", "-c", "cat /proc/[0-9]*/environ | tr '\\0' '\\n'; ls -A /run", GH_TOKEN="SECRET", KEEP_ME="yes", SSH_AUTH_SOCK="/x")
    finally:
        p.kill()
        p.wait()
    assert "SECRET" not in r.stdout and "SSH_AUTH_SOCK" not in r.stdout and "KEEP_ME=yes" in r.stdout
    assert "docker" not in r.stdout and "user" not in r.stdout.splitlines()


def test_no_new_privileges(home):
    assert "NoNewPrivs:\t1" in run(home, "cat", "/proc/self/status").stdout  # sudo 這類程式在裡面升不了權


def test_exit_code_stdin_and_check(home):
    assert run(home, "sh", "-c", "exit 7").returncode == 7
    r = run(home, mode="check")
    assert r.returncode == 0 and "✗" not in r.stdout and "看不到（正確）：~/.claude.json" in r.stdout, r


@pytest.mark.parametrize("line", ["rw ~/.ssh", "ro ~/.claude/projects", "rw ~/.config", "rw ~/", "ro /", "ro ~/nope", "rw ~/link", "ro /run", "xx ~/data", "rw data",
                                  "map ~/.claude.json ~/ok", "ro /var", "ro /var/lib/lxd", "rw /tmp", "rw ~/.local/bin", "rw ~/.local", "ro ~/.config/local-ai-fence.conf",
                                  "env SSH_AUTH_SOCK", "env LD_PRELOAD", "env OPENAI_API_KEY", "map ~/data/x /", "rw ~/bin", "ro /mnt", "env MY_AUTH", "repo ~/data", "ro ~/link2", "map ~/link2/x ~/ok"])
def test_bad_list_refuses_to_run(home, line):
    (home / "link").symlink_to(home / ".ssh")
    (home / "link2").symlink_to(home / "data")
    with open(home / ".config/local-ai-fence.conf", "a") as f:
        f.write("\n" + line + "\n")
    r = run(home, "echo", "ran")
    assert r.returncode == 3 and "ran" not in r.stdout, r


def test_unlisted_folder_and_fake_bwrap(home):
    assert run(home, "echo", "ran", cwd=".claude").returncode == 3
    b = home / "bin"
    b.mkdir()
    (b / "bwrap").write_text(f"#!/bin/sh\ntouch {b}/used\n")
    (b / "bwrap").chmod(0o755), b.chmod(0o777)
    assert run(home, "echo", "ran", PATH=f"{b}:{os.environ['PATH']}").stdout == "ran\n"
    assert not (b / "used").exists()


def test_listed_project_git_is_locked(home):
    """直接列出來的專案：.git 改不了，也不能改名後做一個假的。"""
    run(home, "sh", "-c", "mv .git old; rm -rf .git; mkdir -p .git/hooks; echo x > .git/hooks/pre-commit; echo x > .git/config; echo x > .git/HEAD")
    g = home / "bots/fish/.git"
    assert not (home / "bots/fish/old").exists() and not (g / "hooks/pre-commit").exists() and not (g / "HEAD").exists()
    assert (g / "config").read_text() == "[core]\n"


@pytest.mark.parametrize("lines", ["rw ~/bots/fish/\nro ~/bots/fish/skills", "ro ~/bots/fish/skills\nrw ~/bots/fish", "rw ~/bots/fish\nmap ~/data/../bots/fish/skills ~/s",
                                   "rw ~/bots/fish\nmap ~/fish.json ~/bots/fish/x"])
def test_overlapping_entries_refused(home, lines):
    """互相包住就不開：不用猜誰蓋過誰，也不能從裡面把名單上的子資料夾換成連到別處的連結。"""
    (home / "bots/fish/skills").mkdir()
    (home / ".config/local-ai-fence.conf").write_text(lines + "\n")
    r = run(home, "echo", "ran")
    assert r.returncode == 3 and "互相包住" in r.stderr, r


def test_own_key_can_be_mapped_in_but_not_the_folder(home):
    k = home / ".config/local-ai-keys/fish"
    k.mkdir(parents=True)
    (k / "token").write_text("mine")
    subprocess.run(["chown", "-R", "65534:65534", str(home / ".config")], check=bool(AS))
    conf = home / ".config/local-ai-fence.conf"
    conf.write_text("rw ~/bots/fish\nmap ~/.config/local-ai-keys/fish/token ~/.config/roundtable/fish.token\n")
    r = run(home, "sh", "-c", "cat ~/.config/roundtable/fish.token; ls ~/.config")
    assert r.stdout == "mineroundtable\n", r
    conf.write_text("rw ~/bots/fish\nro ~/.config/local-ai-keys/fish\n")
    assert run(home, "echo", "ran").returncode == 3


def test_repo_lock_does_not_depend_on_what_it_sees(home):
    """開著的那個正在改權限、掉包 .git：第二個不是鎖得好好的，就是不開。"""
    p = home / "bots/fish"
    p.chmod(0)
    try:
        assert "ran" not in subprocess.run(AS + ["bash", str(FENCE), "run", "echo", "ran"], cwd="/", capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                           env={"PATH": os.environ["PATH"], "HOME": str(home)}).stdout
    finally:
        p.chmod(0o755)
    shutil.move(p / ".git", home / "real-git")
    (p / ".git").symlink_to("../..")
    r = run(home, "echo", "ran")
    assert r.returncode == 3 and "ran" not in r.stdout, r


def test_rw_never_mounts_what_dot_git_points_to(home):
    """rw 的 .git 是它自己的東西：就算換成指向家目錄的連結，也不會被掛進去。"""
    (home / ".config/local-ai-fence.conf").write_text("rw ~/data\n")
    (home / "data/.git").symlink_to("..")
    assert run(home, "sh", "-c", "ls -A .git/", cwd="data").stdout == "data\n"
    assert "請改寫成 repo" in run(home, mode="check").stdout


def test_list_file_must_be_a_plain_file(home):
    assert run(home, mode="check", FENCE_CONF=str(home / "data")).returncode == 3
    (home / "data/c").symlink_to(home / ".config/local-ai-fence.conf")
    assert run(home, "echo", "ran", FENCE_CONF=str(home / "data/c")).returncode == 3
