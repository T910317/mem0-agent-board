"""工具涵蓋率：誰近 7 天沒用過哪些核心工具（數字取自 calls_raw）。"""
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server"))
import monitor  # noqa: E402

NOW = 1_800_000_000.0


class Col:
    def __init__(self, path):
        self.db_path = str(path)

    def now(self):
        return NOW


def _db(path, rows):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE calls_raw (ts REAL, agent TEXT, tool TEXT, ms REAL, ok INTEGER, err TEXT, poll INTEGER)")
    c.executemany("INSERT INTO calls_raw VALUES (?, ?, ?, 1, ?, '', 0)", rows)
    c.commit()
    c.close()


def test_coverage_counts_only_real_recent_success(tmp_path):
    p = tmp_path / "metrics.db"
    full = [(NOW - 60, "全勤", alts[-1], 1) for _, alts in monitor.CORE_USES]
    _db(p, full + [(NOW - 60, "只收信", "inbox", 1), (NOW - 60, "只收信", "message_send", 1),   # 收信可能是轉送站叫的，不算一項
                   (NOW - 60, "只收信", "claim_create", 0),          # 失敗不算用過
                   (NOW - 8 * 86400, "只收信", "message_ack", 1),    # 超過 7 天不算
                   (NOW - 60, "monitor-eval", "memory_search", 1),   # 考題身分不列
                   (NOW - 60, "", "inbox", 1)])
    r = monitor.tool_coverage(collector=Col(p), now=NOW)
    n = len(monitor.CORE_USES)
    assert [a["agent"] for a in r["agents"]] == ["只收信", "全勤"]
    low, top = r["agents"]
    assert low["used"] == 1 and low["calls"] == 2 and "簽收" in low["missing"] and "掛門牌" in low["missing"]
    assert top["used"] == n and top["missing"] == []
    assert r["coverage"] == round((n + 1) / (2 * n), 3)


def test_coverage_without_db_or_calls(tmp_path):
    r = monitor.tool_coverage(collector=Col(tmp_path / "none.db"), now=NOW)
    assert r["agents"] == [] and r["coverage"] is None
    assert not (tmp_path / "none.db").exists()
    p = tmp_path / "metrics.db"
    _db(p, [])
    assert monitor.tool_coverage(days=99, collector=Col(p), now=NOW)["days"] == monitor.RAW_DAYS - 1


def test_core_tools_exist():
    src = open(os.path.join(os.path.dirname(monitor.__file__), "server.py"), encoding="utf-8").read()
    for _, alts in monitor.CORE_USES:
        for t in alts:
            assert f"\ndef {t}(" in src or f"\nasync def {t}(" in src, t
