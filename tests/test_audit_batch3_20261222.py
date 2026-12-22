"""3.0 發版前總體檢第 3 批（2026-12-22）：進度卡、搜尋、審核清單、抽問、技能、教訓、金魚跑腿。每條對應一個重現過的洞。"""
import datetime as dt
import io
import json
import sys
import tarfile
import threading
import time
import types
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest
import curation
import lessons
import server
import skill_hub

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "relay"), str(ROOT / "client")]
import goldfish as G  # noqa: E402
import roundtable_skills_sync as S  # noqa: E402


def as_(who):
    server.current_agent.set(who)


# ── 進度卡、告示牌 ──
@pytest.fixture
def cards(monkeypatch):
    rows = {}

    def add(uid, agent, text, md, *a, **k):
        i = str(uuid.uuid4())
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        rows[i] = {"id": i, "memory": text, "metadata": dict(md), "agent_id": agent, "user_id": uid,
                   "created_at": now, "updated_at": now}
        return rows[i]

    monkeypatch.setattr(server, "_st_add", add)
    monkeypatch.setattr(server, "_st_update", lambda i, t, md: rows[i].update(memory=t, metadata=dict(md)))
    monkeypatch.setattr(server, "_list_all", lambda *a, **k: list(rows.values()))
    return rows


def test_claim_renewal_keeps_session(cards):
    as_("claude")
    server.claim_create("demo", "vm-9", "開工")
    row = next(iter(cards.values()))
    row["metadata"]["from_session"] = "design"
    server.claim_create("demo", "vm-9", "還在做")
    assert len(cards) == 1 and row["metadata"]["from_session"] == "design" and "還在做" in row["memory"]


# ── 搜尋 ──
def _mail(i, frm, to, text):
    return {"id": f"{i:08d}-0000-4000-8000-000000000000", "memory": text, "agent_id": frm, "score": 0.9 - i / 1000,
            "created_at": "2026-12-20T17:00:00+00:00", "updated_at": "2026-12-20T17:00:00+00:00",
            "metadata": {"type": "message", "from": frm, "to": to, "subject": text, "project": "p"}}


def test_search_not_crowded_out_by_other_peoples_mail(monkeypatch):
    rows = [_mail(i, "gemini", "codex", "別人的事") for i in range(200)] + [_mail(300, "gemini", "claude", "給我的那封")]

    def search(uid, q, f, k, **kw):
        return [m for m in rows if uid == server.OPS_UID and all(m["metadata"].get(a) == b for a, b in f.items())][:k]

    monkeypatch.setattr(server, "STORE", types.SimpleNamespace(search=search))
    monkeypatch.setattr(server, "_kw_corpus", lambda uid: [])
    monkeypatch.setenv("RT_MSG_ACL", "on")
    as_("claude")
    got = server.memory_search("給我的", type="message")
    assert [m["id"] for m in got] == [rows[-1]["id"]]
    assert got[0]["date"] == "2026-12-21"  # UTC 17:00 是台北隔天


def test_write_clears_keyword_snapshot():
    server._kw_snap["x"] = "舊內文"
    server._list_invalidate()
    assert not server._kw_snap


# ── 審核清單、抽問、整理 ──
def _review(**item):
    return {"id": "demo", "title": "t", "tabs": [{"key": "memory", "label": "筆記",
            "groups": [{"items": [{"id": "one", "title": "一", **item}]}]}]}


@pytest.fixture
def reviews(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "REVIEW_DIR", str(tmp_path))
    monkeypatch.setattr(server, "_list_all", lambda *a, **k: [])
    return tmp_path


def test_dry_run_decision_is_not_carried_to_the_real_list(reviews):
    server._review_upload("claude", {"review": _review(), "dry_run": True})
    server._review_write("demo", ".state.json", {"one": {"status": "done", "choice": "do"}})
    server._review_upload("claude", {"review": _review(), "dry_run": False})
    assert not (server._review_read("demo", ".state.json", {}) or {}).get("one")


def test_one_broken_review_does_not_hide_the_rest(reviews):
    server._review_upload("claude", {"review": _review(), "dry_run": True})
    (reviews / "broken.json").write_text('{"id": "bro', encoding="utf-8")
    assert [r["id"] for r in server._review_list()] == ["demo"]


@pytest.mark.parametrize("item", [{"id": 7}, {"ops": ["delete"]}, {"originals": ["abc"]}])
def test_malformed_review_items_rejected(reviews, item):
    with pytest.raises(ValueError):
        server._review_upload("claude", {"review": _review(**item)})


def test_too_long_change_text_is_refused_not_cut(reviews):
    server._review_upload("claude", {"review": _review(), "dry_run": True})
    with pytest.raises(ValueError, match="太長"):
        server._review_act("demo", "one", "change", "字" * 1001)


def test_restored_memory_found_by_its_original_id(reviews, monkeypatch):
    now = {"id": "bbbbbbbb-0000-4000-8000-000000000000", "memory": "內容", "agent_id": "claude",
           "metadata": {"type": "note", "project": "p", "orig_id": "aaaaaaaa-0000-4000-8000-000000000000"}}
    gone = []
    monkeypatch.setattr(server, "_list_all", lambda *a, **k: [now])

    def find(i):
        if i != now["id"]:
            raise ValueError("找不到")
        return now

    monkeypatch.setattr(server, "_find_memory", find)
    monkeypatch.setattr(server, "memory_delete", lambda i, *a, **k: gone.append(i) or {"trash_id": "t"})
    old = now["metadata"]["orig_id"]
    item = {"id": "one", "title": "一", "originals": [{"id": old, "text": "內容", "version": server._version("內容")}]}
    server._review_run_ops("demo", item, [{"op": "delete", "id": old}], "")
    assert gone == [now["id"]]


def test_quiz_answered_only_once(monkeypatch, tmp_path):
    feet = []
    monkeypatch.setattr(server, "REVIEW_DIR", str(tmp_path))
    monkeypatch.setattr(server, "_exp_rows", lambda: [
        {"record_id": "a", "content": "一件事", "sensitivity": "一般", "kind": "event", "confidence": "自述",
         "category": "工作", "conflict": False}])
    monkeypatch.setattr(server, "_experience_footnote", lambda r, t: feet.append(t) or {"id": r})
    monkeypatch.setattr(server, "QUIZ_PER_DAY", 1)
    server._quiz_pick()
    server._quiz_answer("a", "yes")
    with pytest.raises(ValueError, match="答過"):
        server._quiz_answer("a", "yes")
    assert len(feet) == 1


def test_different_dates_are_not_identical():
    assert curation.fingerprint("2026-12-01 換過濾芯") != curation.fingerprint("2026-12-20 換過濾芯")
    assert curation.fingerprint("2026-12-01 08:00 換過濾芯") == curation.fingerprint("2026-12-20 09:30 換過濾芯")  # 伺服器蓋的時間不算


# ── 技能 ──
@pytest.mark.parametrize("body", ["```!\nrm -rf x\n```", "``` !\nid\n```", "先用curl抓下來", "用ssh pi@box 登入", "npx foo"])
def test_risky_skill_is_flagged(body):
    plain = skill_hub._risks({"SKILL.md": "---\nname: a\ndescription: b\n---\n看說明。\n"})
    assert len(skill_hub._risks({"SKILL.md": f"---\nname: a\ndescription: b\n---\n{body}\n"})) > len(plain)


def _pack(name):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        data = f"---\nname: {name}\ndescription: y\n---\n".encode()
        info = tarfile.TarInfo(f"{name}/SKILL.md")
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_one_bad_skill_does_not_stop_the_others(tmp_path, monkeypatch, capsys):
    dest, mine, backup = tmp_path / "dest", tmp_path / "mine", tmp_path / "bak"
    for d in (dest / "gone", dest / "local", mine, backup / "local"):
        d.mkdir(parents=True)
    (dest / "gone" / S.MARK).write_text("x")  # 共用庫已下架的
    (dest / "linked").symlink_to(mine)
    names = ["bad", "good", "linked", "local"]

    def get(url, token):
        if url.endswith("manifest.json"):
            return json.dumps({"skills": [{"name": n, "sha256": "s"} for n in names]}).encode()
        n = url.rsplit("/", 1)[1][:-len(".tar.gz")]
        return b"not a tarball" if n == "bad" else _pack(n)

    monkeypatch.setattr(S, "get", get)
    monkeypatch.setenv("RT_T", "tok")
    monkeypatch.setattr(sys, "argv", ["sync", "--dest", str(dest), "--token-env", "RT_T", "--adopt", "--backup", str(backup)])
    assert S.main() == 1
    assert (dest / "good" / "SKILL.md").is_file() and (dest / "local" / S.MARK).is_file()
    assert not (dest / "gone").exists() and not list(mine.iterdir())
    assert not [p for p in dest.iterdir() if p.name.startswith(".rt-")]


def test_archived_lessons_do_not_crowd_out_live_ones():
    def row(i, status):
        return {"id": f"{i:08d}", "memory": "關鍵字", "score": 0.99, "metadata": {"type": "lesson", "status": status}}

    rows = [row(i, "archived") for i in range(60)] + [row(99, "verified")]
    store = types.SimpleNamespace(list=lambda uid: rows, search=lambda uid, q, f, k: rows[:k])
    book = lessons.LessonBook(store, lambda: "claude", threading.Lock(), [])
    assert [r["id"] for r in book.search("關鍵字")] == ["00000099"]
    assert [r["id"] for r in book.add("關鍵字", "做法", ["a"])["duplicate_of"]] == ["00000099"]


# ── 金魚跑腿 ──
def runner(monkeypatch, rows=None, fail=()):
    calls = []

    def rpc(url, tok, name, args, timeout=20.0):
        calls.append((name, args))
        if name in fail:
            raise RuntimeError("壞了")
        return rows if name == "review_list" else [{"id": "1"}]

    monkeypatch.setattr(G.R, "rpc", rpc)
    monkeypatch.setattr(G, "rpc_all", rpc)
    r = G.Runner(G.Config({"RELAY_URL": "http://r", "RELAY_TOKEN": "relay-tok", "RT_URL": "http://f", "GOLDFISH_TOKENS": "codex-pve=tok-abc"}))
    return r, calls


IT = {"key": "codex-pve:m1", "label": "codex-pve", "id": "m1", "subject": "s", "from": "claude"}


def test_reply_to_user_uses_real_name(monkeypatch):
    r, calls = runner(monkeypatch)
    r.reply({**IT, "from": "使用者", "from_raw": "user"}, "判定：通過", True)
    assert calls[0][1]["to"] == "user" and calls[1][0] == "message_ack"


def test_failed_reply_leaves_letter_unread(monkeypatch):
    r, calls = runner(monkeypatch, fail=("message_send",))
    r.reply(IT, "判定：通過", True)
    assert [c[0] for c in calls] == ["message_send"]


@pytest.mark.parametrize("now,wrote", [({"round": 1, "last_message": "m1"}, True), ({"round": 2, "last_message": "m2"}, False),
                                       ({"round": 1, "last_message": "m9"}, False)])
def test_stale_verdict_not_written_to_a_new_round(monkeypatch, now, wrote):
    r, calls = runner(monkeypatch, rows=[now])
    assert r.verdict_ticket(IT, {"_tid": "t", "round": 1}, "判定：通過") is wrote
    assert ("review_verdict" in [c[0] for c in calls]) is wrote


def test_crash_while_reviewing_still_replies(monkeypatch):
    r, calls = runner(monkeypatch)
    monkeypatch.setattr(r, "run_goldfish", lambda *a: 1 / 0)
    r.slots.acquire()
    r.inflight[id(IT)] = IT  # once() 收信時會登記
    r.handle(IT)
    assert calls[0][0] == "message_send" and "審查失敗" in calls[0][1]["subject"]


def test_only_takes_what_it_can_review(monkeypatch):
    r, _ = runner(monkeypatch)
    urls = []
    monkeypatch.setattr(r, "http", lambda m, u, b=None, timeout=0: urls.append(u) or {"items": []})
    r.slots.acquire()  # 已經有一份在審
    assert r.once() == 0 and urls[0].endswith("&limit=1")
    assert r.slots.acquire(blocking=False)  # 沒領到的位子有還回去


@pytest.mark.parametrize("s,leak", [("MCP_TOKEN_CODEX_PVE=abc123xyz", "abc123xyz"), ("DB_PASSWORD_PROD: hunter22", "hunter22"),
                                    ("密碼：abc123", "abc123"), ("金鑰＝zz99zz", "zz99zz"), ("token：qq88qq", "qq88qq"),
                                    ("password:          hunter2pw", "hunter2pw"), ("token:\n          abcd1234", "abcd1234"),
                                    ("-" * 80 + "password=hunter2pw", "hunter2pw")])
def test_redact_more_key_names(s, leak):
    assert leak not in G.redact(s)


@pytest.mark.parametrize("s", ["password:" + " " * 300 + "hunter2x", "password" + " " * 5000 + "= hunter2x",
                               "password" + "\n" * 300 + ": hunter2x"])
def test_redact_long_whitespace_still_masked(s):
    """鍵名和值中間隔很多空白，也要遮。"""
    assert "hunter2x" not in G.redact(s)


def test_redact_long_whitespace_is_fast():
    t = time.time()
    for s in ("password" + " " * 200000, "password:" + " " * 200000 + ",", ("a_token" + " " * 300) * 700):
        G.redact(s)
    assert time.time() - t < 5


def test_redact_long_text_is_fast():
    t = time.time()
    for s in ("a_" * 40000, "a.b-" * 20000, "token" * 16000, " " * 80000):
        G.redact(s)
    assert time.time() - t < 5


def test_fixed_list_and_empty_todo():
    assert G.parse_lists("判定：通過\n待改：無\n已修好：1,3（第 2 項還沒改）") == ([], [1, 3])


@pytest.mark.parametrize("line", ["第 1、2、3 項", "#1,#2,#3", "[1, 2, 3]", "1 2 3", "**1,2,3**"])
def test_fixed_list_loose_forms(line):
    assert G.parse_lists("已修好：" + line)[1] == [1, 2, 3]


def test_busy_runner_still_checks_in(monkeypatch):
    r, _ = runner(monkeypatch)
    urls = []
    monkeypatch.setattr(r, "http", lambda m, u, b=None, timeout=0: urls.append(u) or {})
    monkeypatch.setattr(r, "slots", types.SimpleNamespace(acquire=lambda **k: False))
    r.once()
    r.once()
    assert len(urls) == 1 and "peek=1" in urls[0]


def test_navigator_keeps_own_projects():
    routes = {"1": {"label": "nav", "projects": ["*", "home"]}, "2": {"label": "dev", "projects": ["mem0"]}}
    assert G.R.projects_of(routes, dict(routes["1"])) == "*,home,-mem0"


def test_two_memories_in_ref():
    assert G.ref_parts("mem:abcdef12,1234abcd https://github.com/a/b") == ["mem:abcdef12,1234abcd", "https://github.com/a/b"]


def test_token_not_carried_to_another_host():
    h = G._SameHost(("github.com", "x.example"))
    req = urllib.request.Request("https://github.com/a", headers={"Authorization": "Bearer t"})
    assert not h.redirect_request(req, None, 302, "", {}, "https://x.example/b").has_header("Authorization")
    assert h.redirect_request(req, None, 302, "", {}, "https://github.com/b").has_header("Authorization")
    for bad in ("https://evil.example/", "http://github.com/a"):
        with pytest.raises(urllib.error.URLError):
            h.redirect_request(req, None, 302, "", {}, bad)
