"""DGX Spark 頁（機器狀態，2026-12-19）：
- 收件口 /hoststat/report 只認 RT_HOSTSTAT_TOKEN；沒設＝404；可限來源位址
- 只留白名單欄位、數字限範圍、字串限長度；太頻繁擋 429；最多 8 台
- 超過 STALE 秒沒回報就 fresh=False；重啟後從檔案讀回
- /board/api/spark 要登入；頁面 /board/spark 跟著版本一起採用
"""
import json
import os

import hoststat
import server
from starlette.testclient import TestClient

AUTH = ("tester", "test-board-password-123")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOK = "hoststat-test-token-0123456789"


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def _setup(monkeypatch, tmp_path, ips=()):
    clock = Clock()
    hs = hoststat.HostStat(str(tmp_path / "hoststat.json"), now=clock)
    monkeypatch.setattr(server, "_hoststat", hs)
    monkeypatch.setattr(server, "RT_HOSTSTAT_TOKEN", TOK)
    monkeypatch.setattr(server, "RT_HOSTSTAT_IPS", set(ips))
    return hs, clock


def _post(client, body, token=TOK):
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    return client.post("/hoststat/report", content=json.dumps(body) if not isinstance(body, bytes) else body, headers=h)


SAMPLE = {"host": "gb10-2cfb", "role": "主節點", "ip": "192.168.100.237", "uptime_s": 3600,
          "cpu": {"load1": 1.5, "cores": 20, "temp": 55.0, "util": 12.5},
          "mem": {"total": 122000, "used": 110000, "avail": 12000},
          "gpu": [{"name": "NVIDIA GB10", "temp": 67, "util": 98, "power": 55.2, "clock_sm": 2400}],
          "disks": [{"mount": "/", "label": "內建 SSD", "size": 4e12, "used": 3.6e12, "avail": 4e11, "health": "ok", "wear_used": 3},
                    {"mount": "/mnt/scratch", "label": "外接 SSD", "size": 2e12, "used": 3.4e11, "avail": 1.66e12,
                     "health": "ok", "wear_used": 30}],
          "service": {"name": "DeepSeek 1214", "up": True, "code": 401, "ms": 12}}


def test_off_without_token(monkeypatch):
    monkeypatch.setattr(server, "_hoststat", None)
    c = TestClient(server.app)
    assert _post(c, SAMPLE).status_code == 404
    r = c.get("/board/api/spark", auth=AUTH)
    assert r.status_code == 503 and r.json()["hosts"] == []


def test_report_and_view(monkeypatch, tmp_path):
    hs, clock = _setup(monkeypatch, tmp_path)
    c = TestClient(server.app)
    assert _post(c, SAMPLE, token=None).status_code == 401
    assert _post(c, SAMPLE, token="wrong").status_code == 401
    assert c.get("/hoststat/report").status_code == 404
    r = _post(c, SAMPLE)
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert c.get("/board/api/spark").status_code == 401  # 沒登入看不到
    v = c.get("/board/api/spark", auth=AUTH).json()
    h = v["hosts"][0]
    assert h["key"] == "gb10-2cfb" and h["fresh"] is True
    assert h["data"]["gpu"][0]["temp"] == 67 and h["data"]["disks"][1]["wear_used"] == 30
    assert h["data"]["service"]["up"] is True
    assert h["hist"][-1][1:] == [67, 98, 55.2]
    # 太頻繁
    assert _post(c, SAMPLE).status_code == 429
    # 過了 STALE 秒沒回報
    clock.t += hoststat.STALE_SEC + 1
    assert c.get("/board/api/spark", auth=AUTH).json()["hosts"][0]["fresh"] is False


def test_sanitize(monkeypatch, tmp_path):
    hs, clock = _setup(monkeypatch, tmp_path)
    bad = {"host": "gb10-2467", "evil": "x" * 100, "label": "<script>alert(1)</script>" * 5,
           "gpu": [{"temp": "hot", "util": 500, "power": float("nan") if False else 1e9, "extra": 1, "name": "a\nb"}] * 20,
           "disks": [{"mount": "/", "health": "<b>", "size": -5, "used": True}],
           "service": {"up": "yes", "name": 3}, "notes": ["n"] * 50}
    c = TestClient(server.app)
    assert _post(c, bad).status_code == 200
    d = hs.view()["hosts"][0]["data"]
    assert "evil" not in d and len(d["label"]) == 40
    assert len(d["gpu"]) == 8 and d["gpu"][0] == {"name": "a b"}
    assert d["disks"][0] == {"mount": "/"}
    assert "service" not in d and len(d["notes"]) == 10


def test_bad_bodies(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    c = TestClient(server.app)
    assert _post(c, b"not json").status_code == 400
    assert _post(c, {"host": "../etc"}).status_code == 400
    assert _post(c, {"host": "A-UPPER"}).status_code == 400
    assert _post(c, {"host": "x", "notes": ["a" * 200] * 400}).status_code == 413


def test_max_hosts_and_ip_allowlist(monkeypatch, tmp_path):
    hs, clock = _setup(monkeypatch, tmp_path)
    c = TestClient(server.app)
    for i in range(hoststat.MAX_HOSTS):
        assert _post(c, {"host": f"h{i}"}).status_code == 200
    assert _post(c, {"host": "one-more"}).status_code == 409
    monkeypatch.setattr(server, "RT_HOSTSTAT_IPS", {"192.168.100.237"})
    assert _post(c, {"host": "h0"}).status_code == 403  # TestClient 的來源是 testclient


def test_persist_reload(monkeypatch, tmp_path):
    hs, clock = _setup(monkeypatch, tmp_path)
    assert hs.report(dict(SAMPLE))["ok"]
    clock.t += 60
    assert hs.report(dict(SAMPLE))["ok"]
    again = hoststat.HostStat(str(tmp_path / "hoststat.json"), now=clock)
    v = again.view()["hosts"][0]
    assert v["key"] == "gb10-2cfb" and len(v["hist"]) == 2 and v["online_since"] == 1_000_000.0
    (tmp_path / "broken.json").write_text("{nope", encoding="utf-8")
    assert hoststat.HostStat(str(tmp_path / "broken.json")).view()["hosts"] == []


def test_spark_page_served_and_versioned():
    for which in ("stable", "preview"):
        os.makedirs(os.path.join(server.UI_DIR, which), exist_ok=True)
        with open(os.path.join(ROOT, "ui", "spark.html"), encoding="utf-8") as f, \
                open(os.path.join(server.UI_DIR, which, "spark.html"), "w", encoding="utf-8") as g:
            g.write(f.read())
    c = TestClient(server.app)
    r = c.get("/board/spark", auth=AUTH)
    assert r.status_code == 200 and "DGX Spark" in r.text and "/board/api/spark" in r.text
    assert c.get("/board/preview/spark", auth=AUTH).status_code == 200
    # 每一頁的版號、流水號要一致，導覽列都有 DGX Spark
    import re
    seen = set()
    for name, kind in (("board", "board"), ("memory", "memory"), ("versions", "release"), ("monitor", "monitor"),
                       ("usage", "usage"), ("spark", "spark")):
        t = open(os.path.join(ROOT, "ui", name + ".html"), encoding="utf-8").read()
        v = re.search(r'<meta name="%s-version" content="([^"]+)"><meta name="%s-revision" content="(\d+)"' % (kind, kind), t) \
            or (re.search(r'<meta name="%s-version" content="([^"]+)"' % kind, t), None)
        ver = re.search(r'<meta name="%s-version" content="([^"]+)"' % kind, t).group(1)
        rev = re.search(r'<meta name="%s-revision" content="([^"]+)"' % kind, t).group(1)
        seen.add((ver, rev))
        assert 'id="navSpark"' in t, name
    assert len(seen) == 1, seen
