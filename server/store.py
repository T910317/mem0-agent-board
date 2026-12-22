"""儲存層：圓桌記憶的所有讀寫都經過這裡，Mem0 從「必備」變成「可選的後端之一」。

介面（Store）8 個方法：list、count、add、get、update、delete、search、history。
每一列統一長這樣：{id, memory, metadata, agent_id, user_id, created_at, updated_at[, score]}。
- RT_STORE=pg（2.0.0 預設）：PgStore，psycopg 3 直連 Postgres＋pgvector，向量自己算，資料放 rt_memories／rt_history。
- RT_STORE=mem0：Mem0Store，一比一包 1.0.0 原本的 httpx 呼叫（含 _items、/entities 核對、cap 分批撈），行為零改變。
- RT_STORE=pg-split（3.5，選用）：PgSplitStore，同一個 Postgres 裡按種類拆表（rt_mem_*），多 find／claim_guard／每區向量索引。
"""
import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import sys
import threading
import time
import uuid

import httpx
from http_pool import ClientPool

LIST_CAP = 10000  # Mem0 列表一次最多回這麼多筆（mem0-api 的 ALL_MEMORIES_LIMIT，兩邊要一致）；
                  # 不帶 top_k 只會拿到預設筆數，資料多了會默默漏看；滿了 list() 會改依作者分批撈


class Store:
    """後端共同介面。子類別只要實作這 8 個方法，server.py 不用知道資料放哪。"""
    name = "base"

    def start(self) -> None:
        """服務啟動時呼叫一次：連線、建表（Mem0 後端不用做事）。"""

    def ping(self) -> bool:
        """/health 用：後端現在連得上嗎。"""
        return True

    def list(self, uid: str, agent_id=None) -> list:
        """某一區（user_id）的全部記憶，一筆不漏；撈不完整要直接報錯，不要默默少給。agent_id 有給就只列那個作者的。"""
        raise NotImplementedError

    def count(self, uid: str):
        """某一區的總筆數；後端算不出來就回 None。"""
        raise NotImplementedError

    def add(self, uid: str, agent_id, text: str, metadata: dict) -> dict:
        """新增一筆，回統一格式的那一列（至少有 id、memory、metadata、agent_id、user_id）。"""
        raise NotImplementedError

    @staticmethod
    def _op_key(uid, agent_id, operation_id) -> str:
        return hashlib.sha256(f"{uid}\x1f{agent_id}\x1f{operation_id}".encode()).hexdigest()

    def add_once(self, uid, agent_id, text, metadata, operation_id, fingerprint):
        """同一身分＋同一 operation_id 只新增一次，回 (那一列, 這次是否新建)；後端不支援就拒絕、不寫入。"""
        raise ValueError("此儲存後端未支援 operation_id；這次沒有寫入")

    def message_replay(self, uid, agent_id, operation_id, fingerprint):
        """有已寄紀錄就回原信，讓重送不用再解析路由。新增仍須經過 add_once 的原子檢查。"""
        raise ValueError("此儲存後端未支援帶 operation_id 寄信，沒有寫入")

    def get(self, memory_id: str):
        """讀一筆；不存在回 None。"""
        raise NotImplementedError

    def update(self, memory_id: str, text: str, metadata: dict) -> None:
        """整筆覆寫內文與 metadata（server.py 每次都送完整 metadata，所以「覆寫」和 Mem0 的「合併」結果一樣）。
        不存在要報錯（跟 Mem0 回 404 一樣）。"""
        raise NotImplementedError

    def delete(self, memory_id: str) -> None:
        """刪一筆；刪不存在的不算錯。"""
        raise NotImplementedError

    def search(self, uid: str, query: str, filters: dict, top_k: int, threshold=None) -> list:
        """向量搜尋：filters 裡的 agent_id 比對作者欄位，其他鍵比對 metadata（相等）；每列多一個 score（越大越像）。
        先取最像的 top_k 筆，再把 score 低於 threshold 的去掉（跟 Mem0 一樣，所以可能不到 top_k 筆）。"""
        raise NotImplementedError

    def history(self, memory_id: str) -> list:
        """一筆的異動紀錄（舊的在前），每列至少有 event（ADD／UPDATE／DELETE）、old_memory、new_memory、at、actor。"""
        raise NotImplementedError

    # ---- 3.5 起的選配能力（只有 PgSplitStore 有；其他後端 server.py 照舊整批撈再篩）----
    can_find = False

    def find(self, uid: str, types=None, since=None) -> list:
        """某一區裡 metadata.type 在 types 裡（None＝不限）、且（有給 since 時）created_at 不早於 since 的列，
        舊的在前。跟 list 一樣一筆不漏；只是讓資料庫先篩，不用把整區搬出來。can_find 為 False 的後端不用實作。"""
        raise NotImplementedError

    def claim_guard(self, key: str):
        """認領同一個目標時的跨程序鎖（with 區塊）。不支援的後端回一個什麼都不做的 with。"""
        return contextlib.nullcontext()


def _items(data) -> list:
    if isinstance(data, dict):
        return data.get("results", [])
    return data or []


class Mem0Store(Store):
    """包 Mem0 REST 的 8 個端點。`http` 是 client 工廠，測試可以換成假的：STORE.http = lambda: FakeClient()。"""
    name = "mem0"

    def __init__(self, url=None, key=None, http=None, cap: int = LIST_CAP):
        self.url = (url or os.environ.get("MEM0_URL", "http://mem0:8000")).rstrip("/")
        self.key = key if key is not None else os.environ.get("MEM0_API_KEY", "")
        self.cap = cap  # 測試會改小（原本改 server.LIST_CAP，現在改 STORE.cap）
        self.http = http or self._client
        self._pool = ClientPool()

    def _client(self) -> httpx.Client:
        if not self.key:
            raise RuntimeError("RT_STORE=mem0 需要 MEM0_API_KEY")
        return self._pool.client(base_url=self.url, headers={"X-API-Key": self.key},
                                 timeout=httpx.Timeout(20.0, connect=5.0))

    def close(self):
        self._pool.close()

    def ping(self) -> bool:
        try:
            with self.http() as c:
                c.get("/entities").raise_for_status()
            return True
        except Exception:
            return False

    @staticmethod
    def _total(ents, uid: str):
        return next((e.get("total_memories") for e in ents if e.get("type") == "user" and e.get("id") == uid), None)

    def list(self, uid: str, agent_id=None) -> list:
        """Mem0 一次最多回 cap 筆、沒有分頁：沒滿就是全部；滿了改依作者（agent_id）分批撈，
        再用 /entities 的該區總數核對一筆不漏，對不上就報錯（寧可停也不默默漏看）。"""
        with self.http() as c:
            params = {"user_id": uid, "top_k": self.cap}
            if agent_id is not None:
                params["agent_id"] = agent_id
            r = c.get("/memories", params=params)
            r.raise_for_status()
            items = _items(r.json())
            if len(items) < self.cap:
                return items
            if agent_id is not None:
                raise RuntimeError(f"{uid} 區裡 {agent_id} 一個作者就有 {self.cap} 筆以上，列表會不完整；請使用者先整理舊記憶")
            r = c.get("/entities")
            r.raise_for_status()
            ents = r.json()
            total = self._total(ents, uid)
            seen = {}
            for agent in sorted({e.get("id") for e in ents if e.get("type") == "agent" and e.get("id")}):
                r = c.get("/memories", params={"user_id": uid, "agent_id": agent, "top_k": self.cap})
                r.raise_for_status()
                part = _items(r.json())
                if len(part) >= self.cap:
                    raise RuntimeError(f"{uid} 區裡 {agent} 一個作者就有 {self.cap} 筆以上，列表會不完整，"
                                       "claim 與 status 檢查不可靠；請使用者先整理舊記憶")
                seen.update((m.get("id"), m) for m in part)
        if total is None or len(seen) != total:
            raise RuntimeError(f"{uid} 區超過 {self.cap} 筆，分批撈到 {len(seen)} 筆但總數是 {total}，列表可能不完整，"
                               "claim 與 status 檢查不可靠；請使用者先整理舊記憶")
        return list(seen.values())

    def count(self, uid: str):
        with self.http() as c:
            r = c.get("/entities")
            r.raise_for_status()
            return self._total(r.json(), uid)

    def add(self, uid: str, agent_id, text: str, metadata: dict) -> dict:
        body = {
            "messages": [{"role": "user", "content": text}],
            "user_id": uid,
            "infer": False,
            "metadata": metadata,
        }
        if agent_id is not None:  # 1.0.0 的 _add 連空字串都會送；留言封存只在有作者時才帶，呼叫端傳 None 就不送
            body["agent_id"] = agent_id
        with self.http() as c:
            r = c.post("/memories", json=body)
            r.raise_for_status()
            res = r.json()
        rows = _items(res)
        first = rows[0] if rows else {}
        return {
            "id": first.get("id"),
            "memory": first.get("memory", text),
            "metadata": metadata,
            "agent_id": agent_id,
            "user_id": uid,
            "raw": res,  # Mem0 原始回應（{"results":[{"id","memory","event":"ADD",...}]}），message_send 回給呼叫端用
        }

    # ---- 同一次新增的重送防重（operation_id）----
    # 誰能寫由認領帳本（op_ledger.py，sqlite，跨程序原子）決定：同一個操作鍵只有一列，搶到的人才寫 Mem0。
    # 操作鍵＝雜湊（區＋作者身分＋操作編號），別的身分算出的鍵不同，拿不到彼此的結果。
    # 鍵和內容指紋也寫進該筆的 metadata，帳本還在 pending（上次結果不確定）時靠它從 Mem0 找回原筆記。
    OP_KEY, OP_FP = "rt_op_key", "rt_op_fp"
    _ledger_obj = None
    _ledger_guard = threading.Lock()
    BUSY = "同一個 operation_id 的上一次新增還沒確定結果；請稍後用同一個 operation_id 重送"

    def _ledger(self):
        with self._ledger_guard:
            if self._ledger_obj is None:
                from op_ledger import OpLedger
                self._ledger_obj = OpLedger()
            return self._ledger_obj

    def message_replay(self, uid, agent_id, operation_id, fingerprint):
        key = self._op_key(uid, agent_id, operation_id)
        ledger = self._ledger()
        status = ledger.lookup(key, fingerprint)
        if not status:
            return None
        state, mid = status
        if state == "pending":
            # 回應遺失且先前未查到，現在若已可見，就算自動路由變了也能回原信。
            found = self._op_find(uid, agent_id, key)
            if not found:
                return None
            reply = self._op_reply(found[0], fingerprint, uid, agent_id)
            ledger.commit(key, reply["id"])
            return reply
        row = self.get(mid)
        if not row:
            raise ValueError(f"原留言 {mid} 已不在交流區，不會重寄")
        return self._op_reply(row, fingerprint, uid, agent_id)

    def _op_find(self, uid, agent_id, key, text=None):
        """找同一作者、同一 op_key 的筆記。
        先用原文做搜尋並過濾 op_key（不用撈整個作者；作者超過列表上限 LIST_CAP 也找得到）；
        搜不到再用列表補查一次（防搜尋索引晚到）。列表撈不完整時：搜尋有正常回應就當沒有，搜尋也失敗才報錯。"""
        def mine(m):
            return (m.get("metadata") or {}).get(self.OP_KEY) == key and m.get("agent_id", agent_id) == agent_id
        rows, search_ok = {}, False
        if text:
            try:
                hits = self.search(uid, text, {"agent_id": agent_id, self.OP_KEY: key}, 10)
                search_ok = True
                rows = {m.get("id"): m for m in hits if mine(m)}
            except Exception:
                search_ok = False
        if not rows:
            try:
                rows = {m.get("id"): m for m in self.list(uid, agent_id) if mine(m)}
            except Exception:
                if not search_ok:
                    raise
        out = [{k: v for k, v in m.items() if k != "score"} for m in rows.values()]
        out.sort(key=lambda m: (m.get("created_at") or "", m.get("id") or ""))
        return out

    def _op_reply(self, m, fingerprint, uid, agent_id):
        md = dict(m.get("metadata") or {})
        if md.get(self.OP_FP) != fingerprint:
            raise ValueError("operation_id 已用於另一項新增操作")
        return {"id": m.get("id"), "memory": m.get("memory"), "metadata": md,
                "agent_id": m.get("agent_id", agent_id), "user_id": m.get("user_id", uid)}

    def _op_adopt(self, led, key, tok, m, fingerprint, uid, agent_id):
        """自己搶到認領、卻在 Mem0 查到同號的舊筆記：先比內容再記完成。內容不對就放掉認領再拒絕，
        不然帳本會記著錯內容的指紋，之後正確的重送永遠被拒（Ping d55-recheck 1b）。"""
        try:
            reply = self._op_reply(m, fingerprint, uid, agent_id)
        except ValueError:
            led.release(key, tok)
            raise
        led.commit(key, m.get("id"))
        return reply

    @staticmethod
    def _ambiguous(exc) -> bool:
        """這種錯誤發生時，Mem0 可能已經存好了（逾時、連線斷、5xx）。4xx 是確定沒存。"""
        if isinstance(exc, httpx.HTTPStatusError):
            return exc.response.status_code >= 500
        # 回 2xx 但內容看不懂（JSONDecodeError）：很可能已經存了，當成確定沒存就會寫兩筆
        return isinstance(exc, (httpx.TransportError, json.JSONDecodeError))

    def add_once(self, uid, agent_id, text, metadata, operation_id, fingerprint):
        """回 (那一列, 這次是否新建)。同號同內容只會有一筆；同號不同內容拒絕；結果不確定時不寫、請呼叫端稍後同號重送。"""
        key = self._op_key(uid, agent_id, operation_id)
        led = self._ledger()
        c = led.claim(key, fingerprint)
        if c["kind"] == "committed":
            m = self.get(c["memory_id"])
            if not m:
                raise ValueError("這個 operation_id 寫過的那筆記憶已被刪除，不會重建；要再寫請換一個 operation_id")
            return self._op_reply(m, fingerprint, uid, agent_id), False
        tok = c["token"]
        if c["kind"] == "won":
            # 帳本第一次見到這個號，Mem0 也可能早就有（帳本檔不見、或另一台用別的帳本寫同一個 Mem0）：先查再寫
            try:
                found = self._op_find(uid, agent_id, key, text)
            except Exception:
                led.release(key, tok)
                raise
            if found:
                return self._op_adopt(led, key, tok, found[0], fingerprint, uid, agent_id), False
        elif c["kind"] in ("pending", "stale"):
            found = self._op_find(uid, agent_id, key, text)
            if found:
                reply = self._op_reply(found[0], fingerprint, uid, agent_id)  # 內容不對會在這裡拒絕，不能先記成完成
                led.commit(key, found[0].get("id"))
                return reply, False
            if c["kind"] == "pending":
                # 別的程序正在寫同一號：最多等 RT_OP_WAIT_S 秒（預設 8）看帳本變 committed，等到就回原 ID
                deadline = time.monotonic() + float(os.environ.get("RT_OP_WAIT_S") or 8)
                while True:
                    if time.monotonic() >= deadline:
                        raise RuntimeError(self.BUSY)
                    time.sleep(0.2)
                    c2 = led.claim(key, fingerprint)
                    if c2["kind"] == "committed":
                        m = self.get(c2["memory_id"])
                        if not m:
                            raise ValueError("這個 operation_id 寫過的那筆記憶已被刪除，不會重建；要再寫請換一個 operation_id")
                        return self._op_reply(m, fingerprint, uid, agent_id), False
                    if c2["kind"] == "won":
                        # 對方確定沒存（4xx）、放掉了認領，這次 claim 等於換我搶到：照搶到的流程寫，不留一筆沒人管的認領
                        tok = c2["token"]
                        # 對方也可能是「查不了」才放掉（不確定有沒有存）：跟搶到時一樣先查一次再寫
                        try:
                            found = self._op_find(uid, agent_id, key, text)
                        except Exception:
                            led.release(key, tok)
                            raise
                        if found:
                            return self._op_adopt(led, key, tok, found[0], fingerprint, uid, agent_id), False
                        break
                    if c2["kind"] != "pending":
                        raise RuntimeError(self.BUSY)
            else:
                # 信件一旦可能已出站，租期結束仍不能證明沒寄出。只允許查回，不讓第二個人再寄。
                if metadata.get("type") == "message":
                    raise RuntimeError(self.BUSY)
                tok = led.takeover(key, tok)
                if tok is None:
                    raise RuntimeError(self.BUSY)
        md = {**metadata, self.OP_KEY: key, self.OP_FP: fingerprint}
        try:
            row = self.add(uid, agent_id, text, md)
        except Exception as exc:
            # 回應格式損壞等情形也可能已寄出。信件只在明確被拒時才釋放認領。
            if metadata.get("type") == "message":
                # 連不上（拒絕連線、連線逾時）時請求根本沒送出，也算明確沒寄，放掉認領讓同號重送能成功
                rejected = (isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
                            or (isinstance(exc, httpx.HTTPStatusError)
                                and 400 <= exc.response.status_code < 500 and exc.response.status_code != 408))
            else:
                rejected = not self._ambiguous(exc)
            if rejected:
                led.release(key, tok)
                raise
            err = exc
        else:
            if row.get("id"):
                led.commit(key, row.get("id"))
                return row, True
            # Mem0 回 2xx 卻沒給編號：不能當成功記帳（記了就是 None，這個號從此不能用），改走「再查一次」
            err = RuntimeError("Mem0 回應裡沒有新筆記的編號")
        # 回覆丟了但可能已存：再查一次，查到就記下來回原 ID；查不到就讓帳本停在 pending，不准別人馬上重寫。
        try:
            found = self._op_find(uid, agent_id, key, text)
        except Exception:
            found = []
        if found:
            led.commit(key, found[0].get("id"))
            return self._op_reply(found[0], fingerprint, uid, agent_id), True
        raise RuntimeError("不確定這筆有沒有存進去；請稍後用同一個 operation_id 重送") from err

    def get(self, memory_id: str):
        if not _safe_id(memory_id):
            return None
        with self.http() as c:
            r = c.get(f"/memories/{memory_id}")
            r.raise_for_status()
            return r.json() or None  # Mem0 找不到時回 200＋null（跟 1.0.0 的讀回檢查一樣，不另看 404）

    def update(self, memory_id: str, text: str, metadata: dict) -> None:
        if not _safe_id(memory_id):
            raise KeyError(f"記憶編號格式不對：{memory_id}")
        with self.http() as c:
            c.put(f"/memories/{memory_id}", json={"text": text, "metadata": metadata}).raise_for_status()

    def delete(self, memory_id: str) -> None:
        if not _safe_id(memory_id):
            raise KeyError(f"記憶編號格式不對：{memory_id}")
        with self.http() as c:
            c.delete(f"/memories/{memory_id}").raise_for_status()

    def search(self, uid: str, query: str, filters: dict, top_k: int, threshold=None) -> list:
        body = {"query": query, "filters": {**(filters or {}), "user_id": uid}, "top_k": top_k}  # 分區放最後，過濾條件蓋不掉
        if threshold is not None:
            body["threshold"] = threshold
        with self.http() as c:
            r = c.post("/search", json=body)
            r.raise_for_status()
            return _items(r.json())

    def history(self, memory_id: str) -> list:
        if not _safe_id(memory_id):
            return []
        with self.http() as c:
            r = c.get(f"/memories/{memory_id}/history")
            r.raise_for_status()
            rows = _items(r.json())
        out = []
        for h in rows:
            h = dict(h)
            h.setdefault("at", h.get("created_at"))   # Mem0 的欄位名照留，另外補統一名稱
            h.setdefault("actor", h.get("actor_id"))
            out.append(h)
        return out


# ---- Postgres＋pgvector ----

_COLS = "id, user_id, agent_id, memory, metadata, created_at, updated_at"
_SCHEMA = (
    "CREATE EXTENSION IF NOT EXISTS vector",
    "CREATE TABLE IF NOT EXISTS rt_memories ("
    " id uuid PRIMARY KEY,"
    " user_id text NOT NULL,"
    " agent_id text,"
    " memory text NOT NULL,"
    " metadata jsonb NOT NULL DEFAULT '{}'::jsonb,"
    " embedding vector({dims}),"
    " created_at timestamptz NOT NULL DEFAULT now(),"
    " updated_at timestamptz NOT NULL DEFAULT now())",
    "CREATE INDEX IF NOT EXISTS rt_memories_user_id ON rt_memories (user_id)",
    "CREATE INDEX IF NOT EXISTS rt_memories_metadata ON rt_memories USING gin (metadata jsonb_path_ops)",
    # 向量索引先不建：資料少時全掃最準也夠快；筆數破十萬再建 HNSW（見 docs/operations.md）
    "CREATE TABLE IF NOT EXISTS rt_history ("
    " id bigserial PRIMARY KEY,"
    " memory_id uuid NOT NULL,"
    " event text NOT NULL,"
    " old_memory text,"
    " new_memory text,"
    " old_metadata jsonb,"
    " new_metadata jsonb,"
    " actor text,"
    " at timestamptz NOT NULL DEFAULT now())",
    "CREATE INDEX IF NOT EXISTS rt_history_memory_id ON rt_history (memory_id)",
    "CREATE INDEX IF NOT EXISTS rt_history_op ON rt_history ((new_metadata->>'rt_op_key'))"
    " WHERE event='ADD' AND new_metadata ? 'rt_op_key'",
)


def _iso(d):
    """timestamptz → ISO 字串（統一轉 UTC，帶 +00:00；server.py 顯示時再換成當地時區）。"""
    return d.astimezone(dt.timezone.utc).isoformat() if d else None


def _vlit(vec) -> str:
    """向量 → pgvector 的文字寫法 '[0.1,0.2,...]'（不用另裝 pgvector 套件）。"""
    return "[" + ",".join(repr(float(x)) for x in vec) + "]"


def _jd(md) -> str:
    return json.dumps(md or {}, ensure_ascii=False)


def _safe_id(s) -> bool:
    """Mem0 後端的記憶編號會拼進網址路徑，只准英數、底線、減號（擋 ../ 之類）。"""
    return isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", s) is not None


def _is_uuid(s) -> bool:
    try:
        uuid.UUID(str(s))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def _row(r) -> dict:
    return {"id": str(r[0]), "user_id": r[1], "agent_id": r[2], "memory": r[3], "metadata": r[4] or {},
            "created_at": _iso(r[5]), "updated_at": _iso(r[6])}


class PgStore(Store):
    """直連 Postgres＋pgvector（2.0.0 預設）。向量用 embed(texts)->vectors 自己算；每次呼叫開一條連線、做完就關
    （圓桌是單一程序、量不大，不用連線池；資料庫重啟也不會留壞掉的連線）。psycopg 用到才 import，RT_STORE=mem0 的人不用裝。"""
    name = "pg"
    T = "rt_memories"  # 記憶放哪張表（3.5 的 PgSplitStore 換成按種類拆開的 rt_mem）

    def __init__(self, dsn=None, embed=None, actor=None, dims=None):
        self.dsn = dsn or os.environ.get("DATABASE_URL", "")
        if not self.dsn:
            raise RuntimeError("RT_STORE=pg 需要 DATABASE_URL（例如 postgresql://roundtable:密碼@postgres:5432/roundtable）")
        if embed is None:
            raise RuntimeError("PgStore 需要 embed(texts) 函式來算向量")
        self.embed = embed
        self.actor = actor or (lambda: None)
        self.dims = int(dims or os.environ.get("EMB_DIMS", "1024"))

    def _connect(self):
        import psycopg  # 用到才載入
        return psycopg.connect(self.dsn, connect_timeout=10,
                               options="-c statement_timeout=30000 -c lock_timeout=10000")  # with 區塊結束自動 commit（有例外就 rollback）再關閉

    def _who(self):
        """異動紀錄裡的操作者；server.py 的 current_agent 沒設時是空字串，存成 NULL。"""
        return self.actor() or None

    def _vec(self, text: str) -> str:
        v = self.embed([text])[0]
        if len(v) != self.dims:
            raise RuntimeError(f"embedding 回 {len(v)} 維，EMB_DIMS 是 {self.dims}；EMB_MODEL 跟 EMB_DIMS 要成對改")
        return _vlit(v)

    def start(self, wait: float = 60) -> None:
        """連得上就建擴充、建表；連不上每 5 秒重試、wait 秒（預設 60）後放棄。
        表已存在但向量維度跟 EMB_DIMS 不同就停（換模型要重建表）。"""
        deadline = time.monotonic() + wait
        while True:
            try:
                with self._connect() as c:
                    # 兩個程序同時在空資料庫起動，CREATE … IF NOT EXISTS 還是會互撞；排隊一個一個建
                    c.execute("SELECT pg_advisory_xact_lock(hashtextextended('rt_schema', 0))")
                    for stmt in self._schema_for(c):
                        c.execute(stmt.replace("{dims}", str(self.dims)))  # 不用 str.format：SQL 裡的 '{}' 會被當成佔位
                    have = c.execute("SELECT atttypmod FROM pg_attribute WHERE attrelid = %s::regclass AND attname = 'embedding'",
                                     (self.T,)).fetchone()
                break
            except Exception as e:
                import psycopg
                if not isinstance(e, psycopg.OperationalError):  # 不是連線問題（例如沒裝 pgvector、SQL 錯）就不用等，直接報
                    raise RuntimeError(f"Postgres 建表失敗：{e}") from e
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"連不上 Postgres（DATABASE_URL）：{e}") from e
                print(f"[store] 等 Postgres（{e}）", file=sys.stderr)
                time.sleep(min(5, max(0.1, deadline - time.monotonic())))
        if have and have[0] > 0 and have[0] != self.dims:
            raise RuntimeError(f"{self.T} 的向量是 {have[0]} 維，EMB_DIMS 設 {self.dims}；換 embedding 模型要重建表（見 docs/operations.md）")
        self._after_start()

    def _schema_for(self, c):
        return _SCHEMA

    def _after_start(self) -> None:
        """建完表、核對過維度之後的額外工作（PgSplitStore 用來建唯一索引、每區向量索引）。"""

    def ping(self) -> bool:
        try:
            with self._connect() as c:
                c.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False

    def list(self, uid: str, agent_id=None) -> list:
        sql, args = f"SELECT {_COLS} FROM {self.T} WHERE user_id = %s", [uid]
        if agent_id is not None:
            sql += " AND agent_id = %s"
            args.append(agent_id)
        with self._connect() as c:
            return [_row(r) for r in c.execute(sql + " ORDER BY created_at, id", args).fetchall()]

    def count(self, uid: str):
        with self._connect() as c:
            return c.execute(f"SELECT count(*) FROM {self.T} WHERE user_id = %s", (uid,)).fetchone()[0]

    def add(self, uid: str, agent_id, text: str, metadata: dict) -> dict:
        mid, md, vec = str(uuid.uuid4()), dict(metadata or {}), self._vec(text)
        with self._connect() as c:
            r = c.execute(f"INSERT INTO {self.T} (id, user_id, agent_id, memory, metadata, embedding)"
                          f" VALUES (%s, %s, %s, %s, %s::jsonb, %s::vector) RETURNING {_COLS}",
                          (mid, uid, agent_id, text, _jd(md), vec)).fetchone()
            c.execute("INSERT INTO rt_history (memory_id, event, new_memory, new_metadata, actor) VALUES (%s, 'ADD', %s, %s::jsonb, %s)",
                      (mid, text, _jd(md), self._who()))
        return _row(r)

    # ---- 同一次新增的重送防重（operation_id）----
    OP_KEY, OP_FP = "rt_op_key", "rt_op_fp"

    def _sent(self, c, key, fingerprint):
        # ADD 與原信同交易提交。即使原信已搬走，仍能阻止重寄。封存副本沿用原指紋，不能當成新信。
        receipt = c.execute("SELECT memory_id, new_metadata->>'rt_op_fp' FROM rt_history"
                            " WHERE event='ADD' AND new_metadata->>'type'='message' AND new_metadata ? 'rt_op_key'"
                            " AND new_metadata->>'rt_op_key'=%s AND NOT (new_metadata ? 'orig_id')"
                            " ORDER BY id LIMIT 1", (key,)).fetchone()
        if not receipt:
            return None
        mid, saved = receipt
        if saved != fingerprint:
            raise ValueError("operation_id 已用於另一項新增操作")
        row = c.execute(f"SELECT {_COLS} FROM {self.T} WHERE id=%s", (mid,)).fetchone()
        if not row:
            raise ValueError(f"原留言 {mid} 已不在交流區，不會重寄")
        return _row(row)

    def message_replay(self, uid, agent_id, operation_id, fingerprint):
        key = self._op_key(uid, agent_id, operation_id)
        with self._connect() as c:
            return self._sent(c, key, fingerprint)

    def add_once(self, uid, agent_id, text, metadata, operation_id, fingerprint):
        """回 (那一列, 這次是否新建)。同號同內容只存一筆；同號不同內容拒絕。
        用 Postgres 交易鎖（pg_advisory_xact_lock）把「查有沒有、沒有才寫」包成一步，兩個重送同時到也只會寫一筆。"""
        key = self._op_key(uid, agent_id, operation_id)
        md = {**(metadata or {}), self.OP_KEY: key, self.OP_FP: fingerprint}
        vec = self._vec(text)  # 先算向量，不在持鎖時打 embedding
        with self._connect() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
            if md.get("type") == "message":
                sent = self._sent(c, key, fingerprint)
                if sent:
                    return sent, False
            old = c.execute(f"SELECT {_COLS} FROM {self.T} WHERE user_id = %s AND metadata->>%s = %s"
                            " ORDER BY created_at, id LIMIT 1", (uid, self.OP_KEY, key)).fetchone()
            if old:
                row = _row(old)
                if (row.get("metadata") or {}).get(self.OP_FP) != fingerprint:
                    raise ValueError("operation_id 已用於另一項新增操作")
                return row, False
            gone = c.execute("SELECT memory_id FROM rt_history WHERE event='ADD' AND new_metadata ? 'rt_op_key'"
                             " AND new_metadata->>'rt_op_key'=%s ORDER BY id LIMIT 1", (key,)).fetchone()
            if gone:  # 寫過、後來被刪掉：遲來的重送不能讓它復活
                raise ValueError(f"這次新增早就寫過（{gone[0]}），後來被刪除，不會重建；真的要再寫一筆請換 operation_id")
            mid = str(uuid.uuid4())
            r = c.execute(f"INSERT INTO {self.T} (id, user_id, agent_id, memory, metadata, embedding)"
                          f" VALUES (%s, %s, %s, %s, %s::jsonb, %s::vector) RETURNING {_COLS}",
                          (mid, uid, agent_id, text, _jd(md), vec)).fetchone()
            c.execute("INSERT INTO rt_history (memory_id, event, new_memory, new_metadata, actor) VALUES (%s, 'ADD', %s, %s::jsonb, %s)",
                      (mid, text, _jd(md), self._who()))
        return _row(r), True

    def get(self, memory_id: str):
        if not _is_uuid(memory_id):
            return None
        with self._connect() as c:
            r = c.execute(f"SELECT {_COLS} FROM {self.T} WHERE id = %s", (memory_id,)).fetchone()
        return _row(r) if r else None

    def update(self, memory_id: str, text: str, metadata: dict) -> None:
        if not _is_uuid(memory_id):
            raise KeyError(f"記憶編號格式不對：{memory_id}")
        md = dict(metadata or {})
        with self._connect() as c:
            old = c.execute(f"SELECT memory, metadata FROM {self.T} WHERE id = %s FOR UPDATE", (memory_id,)).fetchone()
            if not old:
                raise KeyError(f"記憶 {memory_id} 不存在，不能更新")
            if text != old[0]:  # 內文有改才重算向量；多數更新只改 metadata（已讀、狀態），不用打 embedding
                c.execute(f"UPDATE {self.T} SET memory = %s, metadata = %s::jsonb, embedding = %s::vector, updated_at = now() WHERE id = %s",
                          (text, _jd(md), self._vec(text), memory_id))
            else:
                c.execute(f"UPDATE {self.T} SET metadata = %s::jsonb, updated_at = now() WHERE id = %s", (_jd(md), memory_id))
            c.execute("INSERT INTO rt_history (memory_id, event, old_memory, new_memory, old_metadata, new_metadata, actor)"
                      " VALUES (%s, 'UPDATE', %s, %s, %s::jsonb, %s::jsonb, %s)",
                      (memory_id, old[0], text, _jd(old[1]), _jd(md), self._who()))

    def delete(self, memory_id: str) -> None:
        if not _is_uuid(memory_id):
            return
        with self._connect() as c:
            old = c.execute(f"SELECT memory, metadata FROM {self.T} WHERE id = %s FOR UPDATE", (memory_id,)).fetchone()
            if not old:
                return  # 刪不存在的不算錯
            c.execute("INSERT INTO rt_history (memory_id, event, old_memory, old_metadata, actor) VALUES (%s, 'DELETE', %s, %s::jsonb, %s)",
                      (memory_id, old[0], _jd(old[1]), self._who()))
            c.execute(f"DELETE FROM {self.T} WHERE id = %s", (memory_id,))

    def search(self, uid: str, query: str, filters: dict, top_k: int, threshold=None) -> list:
        vec, f = self._vec(query), dict(filters or {})
        agent = f.pop("agent_id", None)
        where = f" FROM {self.T} WHERE user_id = %s AND embedding IS NOT NULL"
        args = [uid]
        if agent is not None:
            where += " AND agent_id = %s"
            args.append(agent)
        if f:
            where += " AND metadata @> %s::jsonb"
            args.append(_jd(f))
        if self._indexed_search():
            # 向量索引只在 ORDER BY「只有距離」時才用得上（多排一個 id，資料庫就整個不走索引）：內層只照距離取 top_k，
            # 外層再照「距離、id」排。同分剛好卡在第 top_k 名時挑到哪幾筆不保證跟全掃一樣（同樣內文存好幾次才會遇到）。
            sql = (f"SELECT {_COLS}, 1 - dist AS score FROM (SELECT {_COLS}, embedding <=> %s::vector AS dist{where}"
                   " ORDER BY embedding <=> %s::vector LIMIT %s) t ORDER BY dist, id")
            args = [vec] + args + [vec, int(top_k)]
        else:
            # 3.0 的寫法原封不動（RT_STORE=pg 的退路）：多排一個 id，同分時順序固定；資料庫因此不走向量索引、一律全掃（精確）
            sql = (f"SELECT {_COLS}, 1 - (embedding <=> %s::vector) AS score{where}"
                   " ORDER BY embedding <=> %s::vector, id LIMIT %s")
            args = [vec] + args + [vec, int(top_k)]
        with self._connect() as c:
            self._search_prep(c, top_k)
            rows = c.execute(sql, args).fetchall()
        out = []
        for r in rows:
            score = max(0.0, float(r[7]))  # cosine 距離 0～2 → 分數 1～-1，負的視為 0（跟 Mem0 的 pgvector 後端一樣）
            if threshold is not None and score < threshold:
                continue
            out.append({**_row(r), "score": score})
        return out

    def _indexed_search(self) -> bool:
        """要不要用「走得到向量索引」的寫法。3.0 的表不用（全掃、結果跟以前一模一樣）；PgSplitStore 在 pgvector 0.8 以上才用。"""
        return False

    def _search_prep(self, c, top_k: int) -> None:
        """搜尋前在同一個交易裡調參數（PgSplitStore 用來開 iterative_scan）。"""

    def history(self, memory_id: str) -> list:
        if not _is_uuid(memory_id):
            return []
        with self._connect() as c:
            rows = c.execute("SELECT id, memory_id, event, old_memory, new_memory, old_metadata, new_metadata, actor, at"
                             " FROM rt_history WHERE memory_id = %s ORDER BY id", (memory_id,)).fetchall()
        return [{"id": r[0], "memory_id": str(r[1]), "event": r[2], "old_memory": r[3], "new_memory": r[4],
                 "old_metadata": r[5], "new_metadata": r[6], "actor": r[7], "actor_id": r[7],
                 "at": _iso(r[8]), "created_at": _iso(r[8])} for r in rows]


# ---- 3.5：同一個 Postgres 裡按種類拆表（RT_STORE=pg-split）----
# 一張分區表 rt_mem，照「區」（user_id）拆成幾張實體表；查詢寫法不變，資料庫自己只去翻該翻的那張：
#   rt_mem_core   原則記憶層（決策、筆記、進度卡）  ← 會一直長，建向量索引
#   rt_mem_ops    交流層（留言、認領、審查單、公告、鑰匙） ← 熱區，建向量索引＋認領唯一鎖
#   rt_mem_trash  回收桶／改版舊稿（roundtable-archive）
#   rt_mem_msgarc 舊留言封存區（roundtable-msg-archive）
#   rt_mem_misc   其他區（人格、經歷……），之後要再拆一張出來也不用動程式
# 舊表 rt_memories 不動、不刪：改回 RT_STORE=pg 就是 3.0 的樣子（搬回去用 tools/pg_split.py to-single）。
SPLIT_TABLE = "rt_mem"
SPLIT_PARTS = (("core", "roundtable"), ("ops", "roundtable-ops"),
               ("trash", "roundtable-archive"), ("msgarc", "roundtable-msg-archive"))
SPLIT_HNSW_DEFAULT = "core,ops"  # 哪幾張建向量索引（RT_PG_HNSW；設空字串＝都不建，全掃最準）
# target 比對跟 server.py 的 _norm 一樣：小寫、去掉空白、dash、底線（vm101 與 VM-101 視為同一個）
_CLAIM_NORM = "regexp_replace(lower(metadata->>'target'), '[[:space:]_-]', '', 'g')"


def _split_schema():
    """(物件名, SQL)；物件已經在就跳過不送（對分區表下 CREATE INDEX IF NOT EXISTS 就算已存在也會鎖住整張表，
    正在背景建向量索引時會連帶卡住所有寫入）。物件名是 None 的每次都送。"""
    yield None, "CREATE EXTENSION IF NOT EXISTS vector"
    yield "rt_mem", ("CREATE TABLE IF NOT EXISTS rt_mem ("
                     " id uuid NOT NULL,"
                     " user_id text NOT NULL,"
                     " agent_id text,"
                     " memory text NOT NULL,"
                     " metadata jsonb NOT NULL DEFAULT '{}'::jsonb,"
                     " embedding vector({dims}),"
                     " created_at timestamptz NOT NULL DEFAULT now(),"
                     " updated_at timestamptz NOT NULL DEFAULT now(),"
                     " PRIMARY KEY (user_id, id)"  # 分區表的主鍵必須含分區欄；編號本身是 uuid4，另有 rt_mem_id 索引給單筆讀
                     ") PARTITION BY LIST (user_id)")
    for part, uid in SPLIT_PARTS:
        yield f"rt_mem_{part}", f"CREATE TABLE IF NOT EXISTS rt_mem_{part} PARTITION OF rt_mem FOR VALUES IN ('{uid}')"
    yield "rt_mem_misc", "CREATE TABLE IF NOT EXISTS rt_mem_misc PARTITION OF rt_mem DEFAULT"
    yield "rt_mem_id", "CREATE INDEX IF NOT EXISTS rt_mem_id ON rt_mem (id)"
    yield "rt_mem_metadata", "CREATE INDEX IF NOT EXISTS rt_mem_metadata ON rt_mem USING gin (metadata jsonb_path_ops)"
    yield "rt_mem_type", "CREATE INDEX IF NOT EXISTS rt_mem_type ON rt_mem ((metadata->>'type'), created_at)"
    yield "rt_mem_created", "CREATE INDEX IF NOT EXISTS rt_mem_created ON rt_mem (created_at)"
    for stmt in _SCHEMA:  # 異動紀錄跟舊表共用（只認記憶編號，換表不用搬）：照抄舊表那邊所有 rt_history 的表與索引
        m = re.match(r"CREATE (?:TABLE|INDEX) IF NOT EXISTS (rt_history\w*)", stmt)
        if m:
            yield m.group(1), stmt


class PgSplitStore(PgStore):
    """3.5：同庫按種類拆表。讀寫介面跟 PgStore 一模一樣，多三件事：
    1. find()：收件匣、認領直接叫資料庫篩（只拿留言／認領／最近幾天的），不再整批撈兩層；
    2. 認領唯一鎖：同一個身分對同一個目標只能有一張牌（唯一索引），加上 claim_guard 的資料庫鎖，
       兩個程序（或兩台）同時認領同一個目標也只會有一個先查完、寫完；
    3. 每區一張向量索引（HNSW，只建 core、ops），搜尋時開 iterative_scan，帶專案篩選也不會默默少給。"""
    name = "pg-split"
    T = SPLIT_TABLE
    can_find = True
    CLAIM_UNIQUE = "rt_mem_ops_claim_one"
    DUP_CLAIM = "同一個身分對同一個目標已經有一張告示牌（資料庫唯一鎖擋下）；請再呼叫一次 claim_create 續期那一張"

    def __init__(self, *a, hnsw_build: str = "background", **kw):
        super().__init__(*a, **kw)
        raw = os.environ.get("RT_PG_HNSW", SPLIT_HNSW_DEFAULT)
        known = {p for p, _ in SPLIT_PARTS} | {"misc"}
        self.hnsw = [p for p in (x.strip() for x in raw.split(",")) if p in known]
        self.hnsw_build = hnsw_build  # background：伺服器用，開機不等；sync：搬家工具用，建完才回
        self.hnsw_thread = None
        self.iterative = False   # pgvector 0.8 以上才有 hnsw.iterative_scan
        self.notes = []          # 啟動時的提醒（/health 可看）

    def _schema_for(self, c):
        have = {r[0] for r in c.execute("SELECT relname FROM pg_class WHERE relname LIKE 'rt\\_%' AND pg_table_is_visible(oid)").fetchall()}
        return [sql for name, sql in _split_schema() if name is None or name not in have]

    def _note(self, msg: str) -> None:
        self.notes.append(msg)
        print(f"[store] {msg}", file=sys.stderr)

    def _after_start(self) -> None:
        with self._connect() as c:
            ver = (c.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone() or [""])[0]
            try:
                self.iterative = tuple(int(x) for x in ver.split(".")[:2]) >= (0, 8)
            except ValueError:
                self.iterative = False
            if not c.execute("SELECT to_regclass(%s)", (self.CLAIM_UNIQUE,)).fetchone()[0]:
                try:
                    c.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {self.CLAIM_UNIQUE} ON rt_mem_ops ({_CLAIM_NORM}, agent_id)"
                              " WHERE metadata->>'type' = 'claim' AND agent_id IS NOT NULL")
                    c.commit()
                except Exception as e:  # 多半是舊資料裡已經有重複的牌：照常啟動（主要靠 claim_guard），提醒用工具查
                    c.rollback()
                    self._note(f"認領唯一索引沒建成（常見原因是舊資料有重複的牌，用 tools/pg_split.py check 看）：{type(e).__name__}")
        if self.hnsw and not self.iterative:
            # 舊版 pgvector 沒有 iterative_scan，帶篩選的搜尋會默默少給（見 docs/operations.md），寧可不建、全掃
            self._note(f"pgvector {ver or '?'} 沒有 iterative_scan，不建向量索引（升到 0.8 以上才會建）")
        elif self.hnsw:
            if self.hnsw_build == "sync":
                self._build_hnsw()
            else:  # 資料多時建索引要好幾分鐘：不擋開機，背景慢慢建（建好之前搜尋照樣正確，只是全掃）
                self.hnsw_thread = threading.Thread(target=self._build_hnsw_bg, name="rt-hnsw-build", daemon=True)
                self.hnsw_thread.start()

    def _build_hnsw_bg(self) -> None:
        try:
            self._build_hnsw()
        except Exception as e:  # noqa: BLE001 背景執行緒不能把錯誤吞掉不講
            self._note(f"背景建向量索引失敗，搜尋照舊全掃：{type(e).__name__}: {e}")

    def _build_hnsw(self) -> None:
        """缺的向量索引用 CONCURRENTLY 建（不擋寫入）、不受逾時限制。同一時間只有一個程序在建（advisory lock，
        搶不到就交給正在建的那個）；上次建到一半失敗留下的「無效」索引先丟掉再建（不然 IF NOT EXISTS 會默默跳過它）。"""
        c = self._connect()
        try:
            c.autocommit = True
            if not c.execute("SELECT pg_try_advisory_lock(hashtextextended('rt-hnsw-build', 7))").fetchone()[0]:
                return
            c.execute("SET statement_timeout = 0")
            c.execute("SET lock_timeout = 0")
            for part in self.hnsw:
                name = f"rt_mem_{part}_hnsw"
                try:
                    row = c.execute("SELECT i.indisvalid FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid"
                                    " WHERE x.relname = %s AND pg_table_is_visible(x.oid)", (name,)).fetchone()
                    if row and row[0]:
                        continue
                    if row:
                        c.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
                    c.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON rt_mem_{part}"
                              " USING hnsw (embedding vector_cosine_ops)")
                except Exception as e:  # noqa: BLE001 建不成就照舊全掃（搜尋寫法在 0.8 以上兩種都正確）
                    self._note(f"{name} 向量索引沒建成，搜尋改全掃：{type(e).__name__}: {e}")
        finally:
            c.close()  # 關連線就放掉 advisory lock

    def add(self, uid: str, agent_id, text: str, metadata: dict) -> dict:
        import psycopg
        try:
            return super().add(uid, agent_id, text, metadata)
        except psycopg.errors.UniqueViolation as e:
            if self.CLAIM_UNIQUE in str(e):
                raise ValueError(self.DUP_CLAIM) from None
            raise

    def find(self, uid: str, types=None, since=None) -> list:
        sql, args = f"SELECT {_COLS} FROM {self.T} WHERE user_id = %s", [uid]
        if types is not None:
            sql += " AND metadata->>'type' = ANY(%s)"
            args.append(list(types))
        if since is not None:
            sql += " AND created_at >= %s"
            args.append(since)
        with self._connect() as c:
            return [_row(r) for r in c.execute(sql + " ORDER BY created_at, id", args).fetchall()]

    @contextlib.contextmanager
    def claim_guard(self, key: str):
        """資料庫的 advisory lock（同一個 key 同時只有一條連線拿得到）；最多等 lock_timeout（10 秒）。
        用獨立連線、autocommit，區塊裡的寫入照舊各自開連線，不會卡在這條上。"""
        import psycopg
        c = self._connect()
        try:
            c.autocommit = True
            try:
                c.execute("SELECT pg_advisory_lock(hashtextextended(%s, 7))", ("rt-claim:" + key,))
            except psycopg.errors.LockNotAvailable:
                raise RuntimeError("同一個目標有人正在認領或放掉，等了 10 秒還沒好；請稍後再試") from None
            try:
                yield
            finally:
                try:
                    c.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 7))", ("rt-claim:" + key,))
                except Exception:  # noqa: BLE001 關連線時資料庫也會自己放掉
                    pass
        finally:
            c.close()

    def _indexed_search(self) -> bool:
        # 只看 pgvector 版本、不看 RT_PG_HNSW：設成空的時索引可能早就建好了（例如搬家工具建的），照樣要開 iterative_scan
        return self.iterative

    def _search_prep(self, c, top_k: int) -> None:
        if not self.iterative:
            return
        # 向量索引是「近似」：一次至少看 100 個候選；被專案、作者篩掉不夠就照順序繼續往下找（strict_order）。
        # 往下找的上限調到 100 萬筆（預設 2 萬，篩選很窄、符合的又離問句很遠時會一筆都不給）：最壞就是把這一區翻完，跟全掃一樣。
        c.execute("SELECT set_config('hnsw.ef_search', %s, true)", (str(min(1000, max(100, int(top_k)))),))  # pgvector 上限 1000
        c.execute("SELECT set_config('hnsw.iterative_scan', 'strict_order', true)")
        c.execute("SELECT set_config('hnsw.max_scan_tuples', '1000000', true)")
        c.execute("SELECT set_config('hnsw.scan_mem_multiplier', '8', true)")


def make_store(embed=None, actor=None) -> Store:
    """照 RT_STORE 挑後端。embed(texts)->vectors、actor()->agent 名稱 只有 PgStore 會用到。"""
    kind = os.environ.get("RT_STORE", "pg").strip().lower()
    if kind == "mem0":
        return Mem0Store(key=os.environ["MEM0_API_KEY"])  # 跟 1.0.0 一樣：沒給金鑰啟動就失敗
    if kind == "pg":
        return PgStore(embed=embed, actor=actor)
    if kind == "pg-split":
        return PgSplitStore(embed=embed, actor=actor)
    raise RuntimeError(f"RT_STORE 只能是 pg、pg-split 或 mem0，不是 {kind!r}")
