"""版本看板：誰落後、誰太久沒回報、別人蓋不掉、沒開就不存在；用戶端只看不改。"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import machine_versions as mv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "client"))
import report_versions as rv  # noqa: E402


@pytest.fixture
def on(monkeypatch, tmp_path):
    monkeypatch.setenv("RT_VERSION_BOARD", "1")
    monkeypatch.setenv("MONITOR_DIR", str(tmp_path))


def rep(machine="mini", **kw):
    return {"machine": machine, "items": [dict({"name": "gh", "current": "2.1.0", "latest": "2.2.0", "source": "brew"}, **kw)]}


@pytest.mark.parametrize("a,b,want", [
    ("2.108.0", "2.106.1", True), ("2.9", "2.10", False), ("1.0", "1.0.0", False), ("v1.2", "1.1", True),
    ("3.5.10", "3.6.2", False),                       # 索引比較舊：不叫人降版
    ("1.0.0-rc.53", "1.0.0-rc.52", True), ("1.0.0", "1.0.0-rc.53", True), ("1.0.0-rc.1", "1.0.0", False), ("1.0", "1.0rc1", True),
    ("9.1_1", "9.1", True), ("39c7d74", "7e5e551", True), ("39c7d74", "39c7d74", False), ("", "1.0", False)])
def test_newer(a, b, want):
    assert mv.newer(a, b) is want


def test_states_and_order(on):
    mv.put({"machine": "mini", "items": [
        {"name": "新的", "current": "1.0", "latest": "1.0"}, {"name": "gh", "current": "1.0", "latest": "1.1"},
        {"name": "上報", "failed": True}, {"name": "App", "current": "3.0"}, {"name": "系統套件", "pending": 0}]}, "a")
    m = mv.view()["machines"][0]
    assert [i["state"] for i in m["items"]] == ["failed", "behind", "ok", "ok", "seen"]
    assert (m["behind"], m["failed"], m["stale"]) == (1, 1, False)


def test_stale_after_two_days(on):
    t = time.time()
    mv.put(rep(), "a", now=t)
    assert not mv.view(t + 47 * 3600)["machines"][0]["stale"] and mv.view(t + 49 * 3600)["machines"][0]["stale"]


def test_other_agent_cannot_overwrite(on):
    t = time.time()
    assert mv.put(rep(), "a", now=t)["ok"]
    assert "別的身分" in mv.put(rep(current="9"), "b", now=t)["error"]
    assert "別的身分" in mv.put({"machine": "mini", "forget": True}, "b", now=t + 90 * 86400)["error"]
    assert mv.view(t)["machines"][0]["items"][0]["current"] == "2.1.0"
    assert mv.put(rep(), "b", now=t + 31 * 86400)["ok"]
    assert mv.put({"machine": "mini", "forget": True}, "b")["forgot"] == 1 and mv.view()["machines"] == []


def test_compare_across_machines_only_for_cli_tools(on):
    mv.put(rep("a", name="git", current="2.56.1", latest="", source="cli"), "a")
    mv.put(rep("b", name="git", current="2.50.0", latest="", source="cli"), "b")
    mv.put(rep("c", name="git", current="2.40.0", latest="", source="app"), "c")
    got = {m["name"]: m["items"][0] for m in mv.view()["machines"]}
    assert got["a"]["state"] == "seen" and got["c"]["state"] == "seen"
    assert got["b"]["state"] == "behind" and got["b"]["latest"] == "2.56.1" and "a 已經是" in got["b"]["note"]


@pytest.mark.parametrize("bad", [None, [], {}, {"machine": "../x", "items": [{"name": "a"}]}, {"machine": "m", "items": []},
                                 {"machine": "m", "items": [1]}, {"machine": "m", "items": [{"current": "1"}]},
                                 {"machine": "m", "items": [{"name": {"a": 1}}]}, {"machine": "m", "items": [{"name": "a"}] * 501}])
def test_bad_report_is_refused(on, bad):
    assert "error" in mv.put(bad, "a") and mv.view()["machines"] == []


def _server(code, **env):
    boot = "import sys;sys.path[:0]=['tests','server'];import conftest,server;"
    return subprocess.run([sys.executable, "-c", boot + code], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                          env=dict({k: v for k, v in os.environ.items() if k != "RT_VERSION_BOARD"}, PYTHONIOENCODING="utf-8", **env))


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("RT_VERSION_BOARD", raising=False)
    assert mv.view() == {"enabled": False} and "沒有啟用" in mv.put(rep(), "a")["error"]
    p = _server("print(hasattr(server,'versions_report'))")
    assert p.stdout.strip().endswith("False"), p.stderr[-500:]


def test_tool_when_on_and_secrets_refused():
    p = _server("server.current_agent.set('claude');"
                "print(server.versions_report({'machine':'m','items':[{'name':'gh','current':'1.0'}]}));"
                "\ntry:\n server.versions_report({'machine':'m','items':[{'name':'x','note':'ghp_'+'a1B2'*9}]});print('LEAK')\n"
                "except Exception as e: print('REFUSED')", RT_VERSION_BOARD="1")
    assert "'ok': True" in p.stdout and "REFUSED" in p.stdout and "LEAK" not in p.stdout, p.stdout + p.stderr[-500:]


def _fake(monkeypatch, answers):
    seen = []

    def run(*cmd, timeout=0, nil=""):
        seen.append(cmd)
        return answers.get(" ".join(cmd), nil)
    monkeypatch.setattr(rv, "run", run)
    monkeypatch.setattr(rv.shutil, "which", lambda n: "/usr/bin/" + n)
    return seen


def test_client_brew(monkeypatch):
    seen = _fake(monkeypatch, {
        "brew list --formula --versions": "gh 2.106.1\nnode 26.1 26.2\n",
        "brew outdated --greedy --json=v2": json.dumps({"formulae": [{"name": "gh", "current_version": "2.108.0", "pinned": True}], "casks": []})})
    got = {i["name"]: i for i in rv.brew(False)}
    assert got["gh"]["latest"] == "2.108.0" and "釘住" in got["gh"]["note"] and got["node"]["current"] == got["node"]["latest"] == "26.2"
    assert not {"update", "upgrade", "install"} & {c[1] for c in seen}


def test_client_does_not_claim_latest_when_unknown(monkeypatch):
    ls = json.dumps({"dependencies": {"a": {"version": "1.0"}}})
    _fake(monkeypatch, {"brew list --formula --versions": "gh 1.0\n", "npm ls -g --depth=0 --json": ls})
    assert "latest" not in rv.brew(False)[0] and "latest" not in rv.npm()[0]
    _fake(monkeypatch, {"npm ls -g --depth=0 --json": ls, "npm outdated -g --json": '{"error": {"code": "ENOTFOUND"}}'})
    assert "latest" not in rv.npm()[0]
    _fake(monkeypatch, {"npm ls -g --depth=0 --json": ls, "npm outdated -g --json": ""})
    assert rv.npm()[0]["latest"] == "1.0"


def test_client_failed_command_is_not_latest(monkeypatch):
    assert rv.run(sys.executable, "-c", "raise SystemExit(1)", nil=None) is None
    assert rv.run(sys.executable, "-c", "print(1);raise SystemExit(1)", nil=None).strip() == "1"
    assert rv.run(sys.executable, "-c", "", nil=None) == ""
    _fake(monkeypatch, {})
    assert "current" not in rv.apt()[0] and "pending" not in rv.apt()[0]
    _fake(monkeypatch, {"apt list --upgradable": "Listing...\ngh/stable 2.1 amd64 [upgradable from: 2.0]\n"})
    assert rv.apt()[0]["pending"] >= 1


def test_client_watch(tmp_path):
    f = tmp_path / "log"
    f.write_text("x")
    now = f.stat().st_mtime
    row = {"name": "上報", "path": str(f), "hours": 2}
    assert "failed" not in rv.watch([row], now + 3600)[0]
    assert rv.watch([row], now + 3 * 3600)[0]["failed"] and rv.watch([dict(row, path="/nope")], now)[0]["failed"]
