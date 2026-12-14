"""重送防重的認領帳本（2026-11-27）。

Mem0 自己沒有唯一鍵，「先查再寫」擋不住兩種情況：
1. 第一次寫入還卡在 Mem0／資料庫，同號重送又寫一筆；
2. 兩個程序同時收到同一個號碼。
所以在 MCP 這邊放一個 sqlite 帳本：同一個操作鍵（身分＋區＋操作編號的雜湊）只有一列，
先搶到這一列的人才可以寫 Mem0。sqlite 的 BEGIN IMMEDIATE 跨程序也是原子的（同一台機器、同一個檔）。
不動 Mem0 的資料表；帳本放在 MONITOR_DIR（正式是 /metrics 掛載，跟 metrics.db 同一個資料夾）。

狀態：pending（有人在寫）→ committed（寫好了，記下 memory_id）。
pending 超過租期（RT_OP_LEASE_S，預設 600 秒，遠大於 Mem0 呼叫逾時 20 秒）才准別人接手；
接手用「比對舊的認領時間」換手，同一時間只有一個人換得到。
"""
import os
import sqlite3
import threading
import time
import uuid

LEASE_S = float(os.environ.get("RT_OP_LEASE_S") or 600)


def default_path() -> str:
    return os.environ.get("RT_OP_LEDGER") or os.path.join(os.environ.get("MONITOR_DIR", "/metrics"), "op-ledger.db")


class OpLedger:
    def __init__(self, path=None, lease_s=None):
        self.path = path or default_path()
        self.lease_s = LEASE_S if lease_s is None else float(lease_s)
        self._local = threading.local()
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, exist_ok=True)
        with self._tx() as c:
            c.execute("CREATE TABLE IF NOT EXISTS op_claims (op_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,"
                      " state TEXT NOT NULL, token TEXT NOT NULL, claimed_at REAL NOT NULL, memory_id TEXT)")

    def _conn(self):
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA busy_timeout=30000")
            self._local.c = c
        return c

    class _Tx:
        def __init__(self, c): self.c = c
        def __enter__(self):
            self.c.execute("BEGIN IMMEDIATE")
            return self.c
        def __exit__(self, et, ev, tb):
            self.c.execute("COMMIT" if et is None else "ROLLBACK")
            return False

    def _tx(self):
        return self._Tx(self._conn())

    def lookup(self, key: str, fingerprint: str):
        """查操作狀態和原編號，不搶認領、不延長租期。"""
        row = self._conn().execute("SELECT fingerprint, state, memory_id FROM op_claims WHERE op_key=?",
                                   (key,)).fetchone()
        if row and row[0] != fingerprint:
            raise ValueError("operation_id 已用於另一項新增操作")
        return row[1:] if row else None

    def claim(self, key: str, fingerprint: str, now=None) -> dict:
        """回 {"kind": "won"|"committed"|"pending"|"stale", "token", "memory_id", "claimed_at"}。
        同號不同內容直接丟 ValueError。won＝這次由你寫；其他三種都不准直接寫。"""
        now = time.time() if now is None else now
        with self._tx() as c:
            row = c.execute("SELECT fingerprint, state, token, claimed_at, memory_id FROM op_claims WHERE op_key=?",
                            (key,)).fetchone()
            if row is None:
                tok = uuid.uuid4().hex
                c.execute("INSERT INTO op_claims VALUES (?,?,?,?,?,NULL)", (key, fingerprint, "pending", tok, now))
                return {"kind": "won", "token": tok, "memory_id": None, "claimed_at": now}
        fp, state, tok, at, mid = row
        if fp != fingerprint:
            raise ValueError("operation_id 已用於另一項新增操作")
        if state == "committed":
            return {"kind": "committed", "token": tok, "memory_id": mid, "claimed_at": at}
        kind = "stale" if now - at >= self.lease_s else "pending"
        return {"kind": kind, "token": tok, "memory_id": None, "claimed_at": at}

    def takeover(self, key: str, old_token: str, now=None):
        """pending 過了租期才能換手；比對舊 token，同時只有一人換得到。換到回新 token，沒換到回 None。"""
        now = time.time() if now is None else now
        tok = uuid.uuid4().hex
        with self._tx() as c:
            cur = c.execute("UPDATE op_claims SET token=?, claimed_at=? WHERE op_key=? AND state='pending' AND token=?"
                            " AND ?-claimed_at>=?", (tok, now, key, old_token, now, self.lease_s))
            return tok if cur.rowcount == 1 else None

    def commit(self, key: str, memory_id: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE op_claims SET state='committed', memory_id=? WHERE op_key=?", (memory_id, key))

    def release(self, key: str, token: str) -> None:
        """確定沒寫進去（4xx）才放掉，之後同號可以重來。"""
        with self._tx() as c:
            c.execute("DELETE FROM op_claims WHERE op_key=? AND state='pending' AND token=?", (key, token))
