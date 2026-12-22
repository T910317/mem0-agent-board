"""3.5 同庫拆表：搬家工具（tools/pg_split.py）來回搬、重複告示牌處理、每區向量索引帶篩選不少給。
要一個拋棄式 Postgres＋pgvector（見 _pgtest.py）；沒有就整個略過（印「注意：」、結束碼 0）。
向量索引那段要 pgvector 0.8 以上（有 iterative_scan）；pgserver 內建的是 0.6，那段會印「注意：」略過。
用法：python test_pg_split.py <新版 server.py 目錄>"""
import io
import math
import os
import random
import sys
import uuid
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
NEW_DIR = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.path.dirname(HERE)
ROOT = os.path.dirname(NEW_DIR)
sys.path.insert(0, HERE)
sys.path.insert(0, NEW_DIR)
sys.path.insert(0, os.path.join(ROOT, "tools"))
from _pgtest import start_pg  # noqa: E402

DIMS = 16
FAILS = []


def check(name, ok, detail=""):
    print(("通過  " if ok else "失敗  ") + name + (f"  → {detail}" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def rand_vec(rng):
    v = [rng.gauss(0, 1) for _ in range(DIMS)]
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v]


def tool(*args):
    import pg_split
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = pg_split.main(list(args))
    return rc, buf.getvalue()


def main():
    dsn, cleanup = start_pg()
    if not dsn:
        print(f"注意：test_pg_split 整個略過（{cleanup}）")
        return 0
    try:
        return run(dsn)
    finally:
        cleanup()


def run(base_dsn):
    """在同一台資料庫伺服器上另開一個拋棄式資料庫跑（會建、刪整張表，不能碰共用的那個），跑完刪掉。"""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    name = "rt_split_test_" + uuid.uuid4().hex[:8]
    with psycopg.connect(base_dsn, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    try:
        return run_in(make_conninfo(**{**conninfo_to_dict(base_dsn), "dbname": name}))
    finally:
        with psycopg.connect(base_dsn, autocommit=True) as c:
            c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def run_in(dsn):
    import psycopg
    import store
    os.environ.update({"DATABASE_URL": dsn, "EMB_DIMS": str(DIMS), "RT_SERVER_DIR": NEW_DIR})
    os.environ.pop("RT_PG_HNSW", None)
    os.environ["PG_SPLIT_QUIET_S"] = "0"  # 測試一寫完就搬；「剛剛還有人寫」那條另外測
    rng = random.Random(7)
    queue = []
    embed = lambda ts: [queue.pop(0) if queue else rand_vec(rng) for _ in ts]  # noqa: E731
    old = store.PgStore(dsn=dsn, embed=embed, dims=DIMS)
    old.start()
    ids = {}
    for uid, n in (("roundtable", 40), ("roundtable-ops", 25), ("roundtable-archive", 10), ("personas", 3)):
        for i in range(n):
            md = {"type": "note" if uid == "roundtable" else "message", "project": f"p{i % 3}"}
            ids.setdefault(uid, []).append(old.add(uid, f"a{i % 4}", f"{uid} 第 {i} 筆", md)["id"])
    # 兩張重複的告示牌（同一個身分、同一個目標寫法不同）＋一張別人的
    c1 = old.add("roundtable-ops", "codex", "[進行中] 舊", {"type": "claim", "target": "vm-101", "project": "x"})["id"]
    c2 = old.add("roundtable-ops", "codex", "[進行中] 新", {"type": "claim", "target": "VM101", "project": "x"})["id"]
    old.add("roundtable-ops", "claude", "[進行中] 別人", {"type": "claim", "target": "vm101", "project": "x"})

    rc, out = tool("check")
    check("check：還沒搬時兩邊不一致（結束碼 2）、列出重複的告示牌", rc == 2 and "重複的告示牌" in out and "codex" in out, out)
    rc, out = tool("to-single")
    check("安全檢查：還沒搬過就跑 to-single（方向反了）被擋、舊表一筆不少",
          rc == 2 and "跑反" in out and len(old.list("roundtable")) == 40, out)
    rc, out = tool("to-split")
    check("to-split：有重複的告示牌預設停下來、不寫入", rc == 2 and "--drop-dup-claims" in out, out)
    with psycopg.connect(dsn) as c:
        check("  被擋下時新表是空的", c.execute("SELECT count(*) FROM rt_mem").fetchone()[0] == 0)
    rc, out = tool("to-split", "--drop-dup-claims")
    check("to-split --drop-dup-claims：搬好、核對一致", rc == 0 and "一致" in out and "略過 1 張" in out, out)
    split = store.PgSplitStore(dsn=dsn, embed=embed, dims=DIMS)
    split.start()
    with psycopg.connect(dsn) as c:
        per = dict(c.execute("SELECT tableoid::regclass::text, count(*) FROM rt_mem GROUP BY 1").fetchall())
        vec_same = c.execute("SELECT count(*) FROM rt_mem n JOIN rt_memories o USING (id) WHERE n.embedding = o.embedding").fetchone()[0]
    check("  按種類進了各自的表（ops 25 留言＋2 張牌）", per == {"rt_mem_core": 40, "rt_mem_ops": 27, "rt_mem_trash": 10, "rt_mem_misc": 3}, repr(per))
    check("  向量照抄不重算", vec_same == 80, repr(vec_same))
    claims = [m for m in split.find("roundtable-ops", types=("claim",))]
    check("  重複的只搬最新那張", {m["id"] for m in claims if m["agent_id"] == "codex"} == {c2}, repr(claims))
    check("  舊表一筆不少（舊的那張還在）", old.get(c1) is not None)
    rc, out = tool("to-split", "--drop-dup-claims")
    check("to-split 可以重跑（一樣的結果）", rc == 0, out)
    rc, out = tool("check")
    check("check：搬完（略過重複舊牌）算一致", rc == 0 and "兩邊一致" in out, out)

    # 切過去之後的寫入：改、刪、新增，搬回去要全部帶回
    split.update(ids["roundtable"][0], "改過的內文", {"type": "note", "project": "p0"})
    split.delete(ids["roundtable"][1])
    new_id = split.add("roundtable", "a9", "切過去才寫的", {"type": "decision", "project": "p1"})["id"]
    try:
        split.add("roundtable-ops", "codex", "[進行中] 再一張", {"type": "claim", "target": "Vm 101", "project": "y"})
        check("唯一鎖：同身分同目標（大小寫、空白不同也算同一個）第二張被擋", False)
    except ValueError as e:
        check("唯一鎖：同身分同目標（大小寫、空白不同也算同一個）第二張被擋", "唯一鎖" in str(e), str(e))
    rc, out = tool("to-split", "--drop-dup-claims")
    check("安全檢查：切過去寫了新資料後又跑 to-split（會刪掉新資料）被擋",
          rc == 2 and "新寫的" in out and split.get(new_id) is not None, out)
    check("  也抓得到「切過去後刪掉的會被救回來」", "復活" in out, out)
    with psycopg.connect(dsn) as busy:  # 模擬圓桌沒停：還有別的連線
        busy.execute("SELECT 1")
        rc, out = tool("to-single")
    check("安全檢查：還有別的連線連著資料庫（圓桌沒停）被擋", rc == 2 and "別的連線" in out, out)
    os.environ["PG_SPLIT_QUIET_S"] = "600"
    rc, out = tool("to-single")
    os.environ["PG_SPLIT_QUIET_S"] = "0"
    check("安全檢查：剛剛還有人寫入（圓桌每次開新連線、光看連線抓不到）被擋", rc == 2 and "還有人寫入" in out, out)
    rc, out = tool("to-single")
    check("to-single（回滾）：搬回去、核對一致", rc == 0 and "一致" in out, out)
    check("  切過去之後的改、刪、新增都帶回舊表",
          old.get(ids["roundtable"][0])["memory"] == "改過的內文" and old.get(ids["roundtable"][1]) is None
          and old.get(new_id)["memory"] == "切過去才寫的")
    check("  舊表那張重複的舊牌：回滾＝跟新表一模一樣，所以被清掉（它只是過期的開工標記）", old.get(c1) is None)
    rc, out = tool("check")
    check("check：搬回去後兩邊一致", rc == 0 and "兩邊一致" in out, out)

    # 每區向量索引＋帶篩選的搜尋不少給（要 pgvector 0.8）
    os.environ["RT_PG_HNSW"] = "core,ops"
    split = store.PgSplitStore(dsn=dsn, embed=embed, dims=DIMS, hnsw_build="sync")
    split.start()
    if not split.iterative:
        print("注意：pgvector 沒有 iterative_scan（0.8 以下），向量索引那段略過：" + "；".join(split.notes))
    else:
        with psycopg.connect(dsn) as c:
            idx = {r[0] for r in c.execute("SELECT indexname FROM pg_indexes WHERE tablename LIKE 'rt_mem%'").fetchall()}
        check("每區一張向量索引：core、ops 有，回收桶沒有", {"rt_mem_core_hnsw", "rt_mem_ops_hnsw"} <= idx and "rt_mem_trash_hnsw" not in idx, repr(idx))
        with psycopg.connect(dsn) as c:  # 灌 2 萬筆，索引才會被用上；只有 1/10 是 rare 專案
            c.execute("SELECT setseed(0.42)")
            c.execute("INSERT INTO rt_mem (id, user_id, agent_id, memory, metadata, embedding)"
                      " SELECT gen_random_uuid(), 'roundtable', 'bulk', '灌 ' || g,"
                      " jsonb_build_object('type', 'note', 'project', CASE WHEN g % 10 = 0 THEN 'rare' ELSE 'common' END),"
                      f" (SELECT array_agg(random() - 0.5) FROM generate_series(1, {DIMS}) d WHERE g > 0)::vector"
                      " FROM generate_series(1, 20000) g")
            c.execute("ANALYZE rt_mem")
        q = rand_vec(rng)
        queue.append(q)
        with psycopg.connect(dsn, autocommit=True) as c:  # 小資料規劃器會選全掃；測試時逼它走索引，才驗得到「索引＋篩選」
            dbname = c.execute("SELECT current_database()").fetchone()[0]
            c.execute(f'ALTER DATABASE "{dbname}" SET enable_seqscan = off')
            c.execute(f'ALTER DATABASE "{dbname}" SET enable_bitmapscan = off')
        def scans(name):
            import time as _t
            _t.sleep(0.8)  # 統計在連線結束後才送出
            with psycopg.connect(dsn) as c:
                return c.execute("SELECT coalesce(sum(idx_scan), 0) FROM pg_stat_user_indexes WHERE indexrelname = %s",
                                 (name,)).fetchone()[0]
        try:
            n0 = scans("rt_mem_core_hnsw")
            hits = split.search("roundtable", "問句", {"project": "rare"}, 60)
            check("  圓桌自己的搜尋真的用到 core 的向量索引（3.0 的排序寫法用不到）", scans("rt_mem_core_hnsw") > n0)
            with psycopg.connect(dsn) as c:  # 對照組：照舊說明書只建索引、不設 ef_search／iterative_scan
                c.execute("SELECT set_config('hnsw.iterative_scan', 'off', true)")  # 新版 pgvector 預設就開，對照組要明講關掉
                naive = c.execute("SELECT id FROM rt_mem WHERE user_id = 'roundtable' AND embedding IS NOT NULL"
                                  " AND metadata @> '{\"project\": \"rare\"}' ORDER BY embedding <=> %s::vector LIMIT 60",
                                  (store._vlit(q),)).fetchall()
            with psycopg.connect(dsn) as c:
                c.execute("SELECT set_config('hnsw.ef_search', '100', true)")
                c.execute("SELECT set_config('hnsw.iterative_scan', 'strict_order', true)")
                plan = "\n".join(r[0] for r in c.execute(
                    "EXPLAIN SELECT id FROM (SELECT id, embedding <=> %s::vector AS dist FROM rt_mem"
                    " WHERE user_id = 'roundtable' AND embedding IS NOT NULL AND metadata @> '{\"project\": \"rare\"}'"
                    " ORDER BY embedding <=> %s::vector LIMIT 60) t ORDER BY dist, id",
                    (store._vlit(q), store._vlit(q))).fetchall())
        finally:
            with psycopg.connect(dsn, autocommit=True) as c:
                c.execute(f'ALTER DATABASE "{dbname}" RESET enable_seqscan')
                c.execute(f'ALTER DATABASE "{dbname}" RESET enable_bitmapscan')
        with psycopg.connect(dsn) as c:  # 標準答案：關掉索引、全掃
            c.execute("SET LOCAL enable_indexscan = off")
            exact = [{"id": str(r[0])} for r in c.execute(
                "SELECT id FROM rt_mem WHERE user_id = 'roundtable' AND metadata @> '{\"project\": \"rare\"}'"
                " ORDER BY embedding <=> %s::vector, id LIMIT 60", (store._vlit(q),)).fetchall()]
        check("  搜尋走得到 core 的向量索引", "rt_mem_core_hnsw" in plan, plan)
        check("  對照組：不開 iterative_scan 走索引會默默少給（證明這個測試咬得到）", len(naive) < 60, repr(len(naive)))
        check("  帶專案篩選要 60 筆就給 60 筆（不會默默只剩個位數）", len(hits) == 60, repr(len(hits)))
        overlap = len({h["id"] for h in hits} & {h["id"] for h in exact})
        check("  跟全掃的答案幾乎一樣（重疊 ≥ 54/60）", overlap >= 54, repr(overlap))
        # 篩選很窄、符合的又離問句很遠：預設往下找 2 萬筆就停，會一筆都不給；圓桌把上限調高，最壞等於全掃
        far = [-x for x in q]
        with psycopg.connect(dsn) as c:
            with c.cursor() as cur:
                with cur.copy("COPY rt_mem (id, user_id, agent_id, memory, metadata, embedding) FROM STDIN") as cp:
                    for i in range(1500):
                        v = [x + rng.gauss(0, 0.05) for x in far]
                        cp.write_row((str(uuid.uuid4()), "roundtable", "bulk", f"遠 {i}",
                                      '{"type": "note", "project": "far"}', store._vlit(v)))
            c.execute("ANALYZE rt_mem")
            c.execute(f'ALTER DATABASE "{dbname}" SET enable_seqscan = off')
            c.execute(f'ALTER DATABASE "{dbname}" SET enable_bitmapscan = off')
            c.commit()
        try:
            queue.append(q)
            farhits = split.search("roundtable", "問句", {"project": "far"}, 10)
        finally:
            with psycopg.connect(dsn, autocommit=True) as c:
                c.execute(f'ALTER DATABASE "{dbname}" RESET enable_seqscan')
                c.execute(f'ALTER DATABASE "{dbname}" RESET enable_bitmapscan')
        check("  窄篩選、答案離得很遠：照樣給滿 10 筆（不會因為往下找的上限停掉）", len(farhits) == 10, repr(len(farhits)))
        # RT_PG_HNSW 設成空的（不再建），但索引已經在：搜尋照樣要開 iterative_scan
        os.environ["RT_PG_HNSW"] = ""
        noidx = store.PgSplitStore(dsn=dsn, embed=embed, dims=DIMS)
        noidx.start()
        os.environ.pop("RT_PG_HNSW")
        check("  RT_PG_HNSW 設空但索引還在：搜尋照樣用安全寫法", noidx._indexed_search() is True)
    # 3.0 的表（RT_STORE=pg）原封不動：照舊說明建了索引也不走（全掃、精確），退路的行為不變
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO rt_memories (id, user_id, agent_id, memory, metadata, embedding)"
                  " SELECT gen_random_uuid(), 'roundtable', 'bulk', '灌 ' || g, '{\"type\": \"note\"}'::jsonb,"
                  f" (SELECT array_agg(random() - 0.5) FROM generate_series(1, {DIMS}) d WHERE g > 0)::vector"
                  " FROM generate_series(1, 20000) g")
        c.execute("CREATE INDEX IF NOT EXISTS rt_memories_hnsw_main ON rt_memories USING hnsw (embedding vector_cosine_ops)"
                  " WHERE user_id = 'roundtable'")
        c.execute("ANALYZE rt_memories")
    import time as _t
    _t.sleep(0.8)
    with psycopg.connect(dsn) as c:
        before = c.execute("SELECT coalesce(sum(idx_scan), 0) FROM pg_stat_user_indexes WHERE indexrelname = 'rt_memories_hnsw_main'").fetchone()[0]
    got = old.search("roundtable", "問句", {}, 10)
    _t.sleep(0.8)
    with psycopg.connect(dsn) as c:
        after = c.execute("SELECT coalesce(sum(idx_scan), 0) FROM pg_stat_user_indexes WHERE indexrelname = 'rt_memories_hnsw_main'").fetchone()[0]
    check("RT_STORE=pg：搜尋寫法跟 3.0 一樣、不走索引（不會因為升級突然變近似、少給）", after == before and len(got) == 10, repr((before, after, len(got))))
    print("\n" + ("全部通過" if not FAILS else f"{len(FAILS)} 項失敗：" + "、".join(FAILS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
