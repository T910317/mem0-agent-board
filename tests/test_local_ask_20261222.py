"""local_ask：圓桌代打本地模型。重點是不改資料、不漏看不該看的、壞輸出不會變成結論。"""
import json
import uuid

import httpx
import pytest

import local_llm
import server


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_URL", "http://llm.test/v1/")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "m")
    monkeypatch.setenv("LOCAL_LLM_KEY", "k")
    calls = []

    def serve(content, status=200, finish="stop"):
        def post(url, headers, body, until):
            calls.append({"url": url, "headers": headers, "json": body})
            return status, json.dumps({"model": "m", "usage": {"prompt_tokens": 10, "completion_tokens": 3},
                                       "choices": [{"finish_reason": finish, "message": {"content": content}}]}).encode()
        monkeypatch.setattr(local_llm, "_post", post)
        return calls
    return serve


def _rows(monkeypatch, texts):
    ids = {str(uuid.uuid4()): t for t in texts}
    monkeypatch.setattr(server._MemoryBatch, "read",
                        lambda self, k: {"id": k, "text": ids[k], "created": "2026-12-20T00:00:00"} if k in ids else {"id": k, "error": "查無此編號"})
    return list(ids)


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("LOCAL_LLM_URL", raising=False)
    monkeypatch.setattr(server._MemoryBatch, "read", lambda *a: pytest.fail("沒啟用不該讀資料"))
    assert "沒有啟用" in server.local_ask("摘要", ids=str(uuid.uuid4()))["error"]


def test_summary(env):
    calls = env("一句結論")
    r = server.local_ask("摘要", text="很長的內容")
    assert r["text"] == "一句結論" and r["input_tokens"] == 10 and r["output_tokens"] == 3
    assert calls[0]["url"] == "http://llm.test/v1/chat/completions" and calls[0]["headers"]["Authorization"] == "Bearer k"
    assert calls[0]["json"]["messages"][1]["content"] == "很長的內容"


def test_classify_bad_output_becomes_unsure(env, monkeypatch):
    a, b, c, d = _rows(monkeypatch, ["甲", "乙", "丙", "丁"])
    env("\n".join(["前言", json.dumps({"id": a, "kind": "已完成", "why": "ok"}), json.dumps({"id": b, "kind": "亂寫"}),
                   json.dumps({"id": c, "kind": "已完成"}), json.dumps({"id": c, "kind": "純通知"}),
                   json.dumps({"id": "別人的", "kind": "已完成"}), "{壞掉"]))
    r = server.local_ask("分類", ids=",".join([a, b, c, d]))
    assert {k: v["kind"] for k, v in r["letters"].items()} == {a: "已完成", b: "不確定", c: "不確定", d: "不確定"}
    assert "text" not in r


def test_secret_and_missing_are_not_sent(env, monkeypatch):
    key = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    ok, bad = _rows(monkeypatch, ["一般內容", "權杖 " + key])
    gone = str(uuid.uuid4())
    calls = env("摘要")
    r = server.local_ask("摘要", ids=f"{ok},{bad},{gone},zz")
    assert set(r["skipped"]) == {bad, gone, "zz"} and key not in json.dumps(calls)
    assert "沒送" in server.local_ask("摘要", text="權杖 " + key)["error"] and len(calls) == 1


@pytest.mark.parametrize("kw", [{"mode": "摘要"}, {"mode": "摘要", "text": "a", "ids": "b"}, {"mode": "分類", "text": "a"},
                                {"mode": "刪除", "text": "a"}, {"mode": "摘要", "text": "字" * (local_llm.MAX_TEXT + 1)},
                                {"mode": "分類", "ids": ",".join(str(uuid.uuid4()) for _ in range(41))}])
def test_bad_input(env, kw):
    calls = env("x")
    assert server.local_ask(**kw)["error"] and not calls


def test_failures_and_busy(env, monkeypatch):
    env("x", status=500)
    assert "500" in server.local_ask("摘要", text="a")["error"]
    env("")
    assert "空白" in server.local_ask("摘要", text="a")["error"]

    def boom(*a, **k):
        raise httpx.ConnectError("http://secret-host")
    monkeypatch.setattr(local_llm, "_post", boom)
    assert "secret-host" not in server.local_ask("摘要", text="a")["error"]
    calls = env("好")
    n = len(calls)
    with local_llm._busy:
        assert server.local_ask("摘要", text="a")["busy"] is True and len(calls) == n
    assert server.local_ask("摘要", text="a")["text"] == "好"  # 鎖有放掉


def test_truncated_is_flagged(env):
    env("寫到一半", finish="length")
    assert server.local_ask("初稿", text="a")["truncated"] is True


def test_slow_drip_hits_total_deadline(monkeypatch):
    """端點一直慢慢吐字也要在總截止時間收手，不能一直佔著鎖。"""
    import http.server
    import threading
    import time

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(200)
            self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    time.sleep(0.1)
            except OSError:
                pass

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("LOCAL_LLM_URL", f"http://127.0.0.1:{srv.server_port}/v1")
    monkeypatch.setattr(local_llm, "DEADLINE", 1.0)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    t0 = time.monotonic()
    assert "TimeoutError" in server.local_ask("摘要", text="a")["error"]
    assert time.monotonic() - t0 < 3 and not local_llm.busy()
    srv.shutdown()


def test_closed_letter_is_marked(env, monkeypatch):
    i = str(uuid.uuid4())
    monkeypatch.setattr(server._MemoryBatch, "read", lambda self, k: {"id": k, "text": "請幫忙", "closed": {"reason": "做完了"}})
    calls = env(json.dumps([{"id": i, "kind": "已完成", "why": "結案"}], ensure_ascii=False, indent=1))
    assert server.local_ask("分類", ids=i)["letters"][i]["kind"] == "已完成"
    assert "做完了" in calls[0]["json"]["messages"][1]["content"]


def test_busy_does_not_read_letters(env, monkeypatch):
    env("x")
    monkeypatch.setattr(server._MemoryBatch, "read", lambda *a: pytest.fail("忙線不該讀信"))
    with local_llm._busy:
        assert server.local_ask("分類", ids=str(uuid.uuid4()))["busy"] is True


def test_weird_json_and_serial_mode(env, monkeypatch):
    a, = _rows(monkeypatch, ["甲"])
    env('{"id":' + "[" * 200000)
    assert server.local_ask("分類", ids=a)["letters"][a]["kind"] == "不確定"
    monkeypatch.setattr(server, "TOOL_SERIAL", True)
    assert "一次只跑一件" in server.local_ask("摘要", text="a")["error"]


def test_braces_inside_reason():
    got = local_llm.parse_kinds('[{"id":"x","kind":"純通知","why":"看{y}"}]', ["x"])
    assert got["x"]["kind"] == "純通知"


def test_busy_never_falls_through_to_send(monkeypatch):
    """忙線檢查後鎖剛好放開：不能因此把沒掃過祕密的原文送出去。"""
    sent = []
    monkeypatch.setattr(local_llm, "busy", lambda: True)
    monkeypatch.setattr(local_llm, "ask", lambda *a: sent.append(a) or {})
    assert server.local_ask("摘要", text="x").get("busy") and not sent


@pytest.mark.parametrize("sep", [" ", "\n", "\t"])  # 換行也要抓得到：不能掃 JSON 編碼過的字
def test_secret_in_closing_reason_is_not_sent(env, monkeypatch, sep):
    """結案理由也會一起送給模型，裡面有憑證一樣不能送。"""
    i = str(uuid.uuid4())
    monkeypatch.setattr(server._MemoryBatch, "read",
                        lambda self, k: {"id": k, "text": "請幫忙", "closed": {"reason": "權杖" + sep + "ghp_" + "a1B2" * 9}})
    calls = env("x")
    r = server.local_ask("分類", ids=i)
    assert i in r["skipped"] and not calls
