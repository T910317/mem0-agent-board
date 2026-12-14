"""監控警報、月報、Home Assistant 感測器端點（2026-12-14）。"""
import datetime as dt
import json

from starlette.testclient import TestClient

import monitor
import server

AUTH = ("tester", "test-board-password-123")


def _data(**over):
    sm = {"search_ms_24h": {"p50": 300, "p95": 900}, "tool_ms_24h": {"p50": 50, "p95": 400},
          "emb_24h": {"calls": 500, "p50_ms": 30, "primary_share": 1.0},
          "errors_24h": {"mcp": 0, "tool": 0, "emb": 0, "mcp_proto": 0},
          "calls_24h": {"total": 120, "human": 100, "poll": 20},
          "eval": {"date": "2026-12-14", "hit1": 0.86, "hit5": 0.95, "scored": 200}}
    sm.update(over.pop("summary", {}))
    d = {"generated": "2026-12-14T10:00:00Z", "summary": sm,
         "nodes": [{"key": "emb-gw", "label": "EMB 閘道", "state": "up", "ms": 20, "since": None}]}
    d.update(over)
    return d


NOW = dt.datetime(2026, 12, 14, 18, 0, tzinfo=monitor.TZ).timestamp()


def test_alerts_quiet_when_healthy():
    assert monitor.alerts(_data(), {"state": "closed"}, NOW) == []


def test_alerts_cover_each_rule_and_crit_first():
    d = _data(summary={"search_ms_24h": {"p50": 4100, "p95": 8000},
                       "errors_24h": {"mcp": 25, "tool": 30, "emb": 0, "mcp_proto": 0},
                       "emb_24h": {"calls": 500, "p50_ms": 30, "primary_share": 0.5},
                       "eval": {"date": "2026-12-10", "hit1": 0.6, "hit5": 0.8, "scored": 200}},
              nodes=[{"key": "rerank", "label": "RNK 重排序", "state": "slow", "ms": 900},
                     {"key": "w680", "label": "W680", "state": "down", "since": "2026-12-13T13:29:00Z"},
                     {"key": "laya", "label": "LAYA", "state": "unknown"}])
    al = monitor.alerts(d, {"state": "open", "last_code": "UPSTREAM_TIMEOUT", "reopen_in_s": 42}, NOW)
    keys = [a["key"] for a in al]
    assert al[0]["key"] == "node_down:w680" and al[0]["level"] == "crit" and "12/13 21:29" in al[0]["text"]
    for k in ("node_slow:rerank", "node_unknown:laya", "search_p50", "search_p95", "rerank_open",
              "tool_err", "mcp_err", "emb_primary", "eval_hit1", "eval_stale"):
        assert k in keys, k
    assert "4.1 秒" in next(a["text"] for a in al if a["key"] == "search_p50")


def test_alert_thresholds_from_env(monkeypatch):
    monkeypatch.setenv("MONITOR_ALERT_SEARCH_P50_MS", "200")
    assert [a["key"] for a in monitor.alerts(_data(), None, NOW)] == ["search_p50"]


def test_ha_state_flat_and_text_capped():
    nodes = [{"key": f"n{i}", "label": "很長的節點名稱" * 3 + str(i), "state": "down"} for i in range(20)]
    st = monitor.ha_state(_data(nodes=nodes), {"state": "open", "trips": 2}, NOW)
    assert st["nodes_down"] == 20 and st["alerts_crit"] == 20 and st["rerank_state"] == "open"
    assert st["search_p50_ms"] == 300 and len(st["alert_text"]) <= 250
    assert monitor.ha_state(_data(), None, NOW)["alert_text"] == "正常"


def _blob(human, p50, up=1):
    return {"calls": {"human": human, "poll": 1}, "by_tool": {"memory_search": human}, "by_agent": {"claude": human},
            "tool_ms": {"p50": p50, "p95": p50 * 2, "n": human}, "search_ms": {"p50": p50, "p95": p50 * 2, "n": human},
            "errors": {"mcp": 0, "tool": 1, "emb": 0, "mcp_proto": 0},
            "emb": {"calls": 10, "p50_ms": 20, "p95_ms": 40, "primary": 9},
            "node": {"rerank": {"n": 1440, "up": 1440 if up else 720, "ms_n": 10, "ms_sum": 100.0}},
            "writes": {"add": 3, "update": 1, "delete": 0}}


def test_monthly_merges_days_and_compares_prev(tmp_path):
    col = monitor.Collector(db_path=str(tmp_path / "m.db"), now=lambda: NOW)
    c = col.db()
    for day, b in (("2026-11-30", _blob(10, 100)), ("2026-12-01", _blob(50, 200)),
                   ("2026-12-02", _blob(30, 900, up=0)), ("2027-01-01", _blob(99, 1))):
        c.execute("INSERT INTO agg_1d (day, ts, data) VALUES (?, 0, ?)", (day, json.dumps(b)))
    c.execute("INSERT INTO eval_daily (day, ts, hit1, hit5, finished) VALUES ('2026-12-01', 0, 0.8, 0.9, 1)")
    c.execute("INSERT INTO eval_daily (day, ts, hit1, hit5, finished) VALUES ('2026-12-02', 0, 0.9, 1.0, 1)")
    c.execute("INSERT INTO node_state (node, label) VALUES ('rerank', 'RNK 重排序')")
    c.commit()
    r = monitor.monthly("", col)
    assert r["month"] == "2026-12" and r["days_with_data"] == 2 and r["days_in_month"] == 31
    assert r["calls"]["human"] == 80 and r["writes"]["add"] == 6
    assert r["busiest_day"]["day"] == "2026-12-01" and r["slowest_day"] == {"day": "2026-12-02", "search_p50": 900}
    assert r["nodes"][0]["label"] == "RNK 重排序" and r["nodes"][0]["uptime"] == 0.75
    assert r["eval"]["n"] == 2 and abs(r["eval"]["hit1_avg"] - 0.85) < 1e-9 and r["eval"]["hit1_min"] == 0.8
    assert r["prev"]["month"] == "2026-11" and r["prev"]["calls"]["human"] == 10
    assert monitor.monthly("2026-01", col)["days_with_data"] == 0
    for bad in ("2026-13", "26-12", "x"):
        try:
            monitor.monthly(bad, col)
            assert False, bad
        except ValueError:
            pass


def test_ha_endpoint_token_only(monkeypatch):
    c = TestClient(server.app)
    monkeypatch.setattr(server, "RT_HA_TOKEN", "")
    assert c.get("/ha/state", headers={"Authorization": "Bearer x"}).status_code == 404  # 沒設就不存在
    monkeypatch.setattr(server, "RT_HA_TOKEN", "ha-secret-token")
    assert c.get("/ha/state").status_code == 401
    assert c.get("/ha/state", headers={"Authorization": "Bearer test-token-claude-0123456789abcdef0123456789"}).status_code == 401
    assert c.get("/ha/state", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.post("/ha/state", headers={"Authorization": "Bearer ha-secret-token"}).status_code == 404
    monkeypatch.setattr(server, "_ha_state", lambda: {"alerts_count": 0, "alert_text": "正常"})
    r = c.get("/ha/state", headers={"Authorization": "Bearer ha-secret-token"})
    assert r.status_code == 200 and r.json()["alert_text"] == "正常" and r.headers["cache-control"] == "no-store"


def test_board_monthly_and_series_need_login(monkeypatch):
    c = TestClient(server.app)
    assert c.get("/board/api/monitor/monthly").status_code in (302, 303, 401, 403)
    monkeypatch.setattr(server, "_mon_monthly", lambda m: {"month": m or "now"})
    r = c.get("/board/api/monitor/monthly?month=2026-11", auth=AUTH)
    assert r.status_code == 200 and r.json()["month"] == "2026-11"

    def bad(m):
        raise ValueError("月份格式要像 2026-12")
    monkeypatch.setattr(server, "_mon_monthly", bad)
    assert c.get("/board/api/monitor/monthly?month=zz", auth=AUTH).status_code == 400


def test_series_carries_alerts_and_breaker(monkeypatch):
    class Fake:
        alerts = staticmethod(monitor.alerts)
        calls = []

        @staticmethod
        def series(rng):
            Fake.calls.append(rng)
            return _data(summary={"search_ms_24h": {"p50": 5000, "p95": 6000}})
    monkeypatch.setattr(server, "_monitor", Fake)
    d = server._mon_series("7d")
    assert d["rerank"]["state"] in ("off", "closed", "open") and Fake.calls == ["7d", "24h"]
    assert any(a["key"] == "search_p50" for a in d["alerts"])


def test_monthly_without_db_and_null_hit5(tmp_path):
    col = monitor.Collector(db_path=str(tmp_path / "none" / "m.db"), now=lambda: NOW)
    r = monitor.monthly("", col)
    assert r["days_with_data"] == 0 and not (tmp_path / "none").exists()  # 讀月報不建檔
    col2 = monitor.Collector(db_path=str(tmp_path / "m2.db"), now=lambda: NOW)
    c = col2.db()
    c.execute("INSERT INTO agg_1d (day, ts, data) VALUES ('2026-12-01', 0, ?)", (json.dumps(_blob(5, 100)),))
    c.execute("INSERT INTO eval_daily (day, ts, hit1, hit5, finished) VALUES ('2026-12-01', 0, 0.8, NULL, 1)")
    c.commit()
    assert monitor.monthly("", col2)["eval"]["hit5_avg"] is None


def test_board_monthly_db_error_is_503(monkeypatch):
    def boom(m):
        raise RuntimeError("database is locked /secret/path")
    monkeypatch.setattr(server, "_mon_monthly", boom)
    r = TestClient(server.app).get("/board/api/monitor/monthly", auth=AUTH)
    assert r.status_code == 503 and "secret" not in r.text


def test_monthly_skips_malformed_day(tmp_path):
    col = monitor.Collector(db_path=str(tmp_path / "m.db"), now=lambda: NOW)
    c = col.db()
    c.execute("INSERT INTO agg_1d (day, ts, data) VALUES ('2026-12-01', 0, ?)", (json.dumps(_blob(5, 100)),))
    c.execute("INSERT INTO agg_1d (day, ts, data) VALUES ('2026-12-02', 0, '{\"calls\": {}}')")
    c.commit()
    assert monitor.monthly("", col)["days_with_data"] == 1


def test_ha_state_db_error_is_503(monkeypatch):
    monkeypatch.setattr(server, "RT_HA_TOKEN", "ha-secret-token")

    def boom():
        raise RuntimeError("database is locked /secret")
    monkeypatch.setattr(server, "_ha_state", boom)
    r = TestClient(server.app).get("/ha/state", headers={"Authorization": "Bearer ha-secret-token"})
    assert r.status_code == 503 and "secret" not in r.text and r.json()["alerts_count"] == 1
