"""store.py 修補 2026-11-22（第二批第 11 條）：Mem0 後端驗記憶編號、分區放最後；PG 連線加逾時。
用法：uv run --no-project --with httpx python test_store_hardening_20261122.py .."""
import sys
import types

sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else "..")
import store as S  # noqa: E402

res = []
def check(n, ok): res.append((n, bool(ok)))

calls = []
class R:
    def raise_for_status(self): pass
    def json(self): return {"results": []}
class C:
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def get(self, p, **k): calls.append(("get", p)); return R()
    def put(self, p, **k): calls.append(("put", p)); return R()
    def delete(self, p, **k): calls.append(("delete", p)); return R()
    def post(self, p, json=None, **k): calls.append(("post", p, json)); return R()

st = S.Mem0Store(url="http://x", key="k", http=lambda: C())
check("get 壞編號回 None 且不送出", st.get("../admin") is None and not calls)
for fn, name in ((lambda: st.update("a/b", "t", {}), "update"), (lambda: st.delete("..%2f"), "delete")):
    try:
        fn(); check(f"{name} 壞編號丟 KeyError", False)
    except KeyError:
        check(f"{name} 壞編號丟 KeyError", not calls)
check("history 壞編號回空", st.history("../x") == [] and not calls)
st.get("abc-123_X"); check("好編號照送", calls and calls[-1] == ("get", "/memories/abc-123_X"))
st.search("u1", "q", {"user_id": "別人", "agent_id": "a"}, 3)
check("過濾條件蓋不掉分區", calls[-1][2]["filters"]["user_id"] == "u1" and calls[-1][2]["filters"]["agent_id"] == "a")

got = {}
fake = types.ModuleType("psycopg")
fake.connect = lambda dsn, **k: got.update(k) or "conn"
sys.modules["psycopg"] = fake
pg = S.PgStore(dsn="postgresql://x", embed=lambda t: [])
pg._connect()
check("PG 連線有 connect_timeout", got.get("connect_timeout"))
check("PG 有查詢與鎖定逾時", "statement_timeout" in got.get("options", "") and "lock_timeout" in got.get("options", ""))

bad = [n for n, ok in res if not ok]
for n, ok in res: print(("通過 " if ok else "失敗 ") + n)
print(f"共 {len(res)} 項，失敗 {len(bad)} 項")
sys.exit(1 if bad else 0)
