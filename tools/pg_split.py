#!/usr/bin/env python3
"""3.5 同庫拆表的搬家／搬回工具：rt_memories（3.0 的一張大表）⇄ rt_mem（按種類拆開的分區表）。

像搬辦公室：舊辦公室（rt_memories）不拆、不清空，新辦公室（rt_mem）照部門分好房間。
  check      只比對兩邊、不搬資料（表不存在時會先建好空表）：每區筆數、內容指紋一不一樣，新辦公室有沒有重複的告示牌（擋唯一鎖的那種）。
  to-split   舊 → 新：讓 rt_mem 變成跟 rt_memories 一模一樣（多的刪、少的補、改過的蓋），向量照抄不重算。
             之後 .env 設 RT_STORE=pg-split、重啟 roundtable。
  to-single  新 → 舊（回滾）：讓 rt_memories 變成跟 rt_mem 一模一樣，把切過去之後寫的也帶回來。
             之後 .env 改回 RT_STORE=pg、重啟 roundtable，就是 3.0 的樣子。
兩個方向都在一個交易裡做完、做完再核對一次，對不上就整個回滾、結束碼 2。異動紀錄 rt_history 兩邊共用，不用搬。

**搬的時候圓桌要停著**（docker compose stop roundtable），不然搬到一半有人寫入，核對會對不上（只會失敗回滾，不會弄壞資料）。
舊資料裡同一個身分對同一個目標有兩張以上告示牌時，to-split 預設停下來列出來；加 --drop-dup-claims 只搬最新那張
（舊的只是過期的開工標記；暫時留在 rt_memories，之後 to-single 搬回去時會跟新表對齊而被清掉）。
安全檢查：還有別的連線連著資料庫（--ignore-connections 跳過）、剛剛有寫入（--ignore-recent 跳過）；
方向檢查：來源是空的、目的地有來源沒有又沒刪除紀錄的列、目的地刪掉的會被救回、或目的地那份比較新，都擋下（--force 才照做，警告照印）。

環境變數：DATABASE_URL（必要）、EMB_DIMS（預設 1024）、RT_SERVER_DIR（store.py 所在資料夾，通常不用設）、
PG_SPLIT_QUIET_S（最後一次寫入要超過幾秒才肯搬，預設 15；用來抓「圓桌其實沒停」）。
用法：python tools/pg_split.py check|to-split|to-single [--drop-dup-claims] [--force] [--ignore-connections] [--ignore-recent]
結束碼：0 好了／一致；1 設定或連線問題；2 對不上或被擋下（沒有寫入）。
"""
import argparse
import os
import sys

COLS = "id, user_id, agent_id, memory, metadata, embedding, created_at, updated_at"
OLD, NEW = "rt_memories", "rt_mem"


def say(*a):
    print(*a, flush=True)


def load_store():
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (os.environ.get("RT_SERVER_DIR"), "/app", os.path.join(os.path.dirname(here), "server")):
        if d and os.path.isfile(os.path.join(d, "store.py")):
            if d not in sys.path:
                sys.path.insert(0, d)
            import store
            return store
    sys.exit("找不到 store.py：請在 roundtable 容器裡跑，或設 RT_SERVER_DIR 指到 server/ 資料夾")


def ensure_schema(store, dsn):
    """兩邊的表都先建好（已經有就不動）。不算向量，embed 給一個不會被叫到的。"""
    def no_embed(_):
        raise RuntimeError("pg_split 不算向量")
    store.PgStore(dsn=dsn, embed=no_embed).start(wait=5)
    keep = os.environ.get("RT_PG_HNSW")
    os.environ["RT_PG_HNSW"] = ""  # 搬家時先不建向量索引，搬完再照使用者的設定建（一次建比邊搬邊更新快）
    try:
        s = store.PgSplitStore(dsn=dsn, embed=no_embed)
        s.start(wait=5)
    finally:
        if keep is None:
            os.environ.pop("RT_PG_HNSW", None)
        else:
            os.environ["RT_PG_HNSW"] = keep
    return s


def risky(c, src, dst, norm):
    """搬之前的安全檢查，回 (要刪幾筆, 可疑說明清單)。方向跑反（或切過去之後又照舊方向重跑）時，dst 才是新的那邊，
    mirror 會把新資料刪掉、把已刪的救回來，所以下面這些都當可疑：
    - src 是空的、dst 不是；
    - dst 有 src 沒有、又沒有刪除紀錄（rt_history 的 DELETE）的列 → 那是 dst 這邊新寫的。
      唯一例外是 dst 自己的重複舊告示牌（to-split 本來就不搬它們），只放過這幾張，其他告示牌一樣算；
    - src 有、dst 沒有，而且 rt_history 在 src 那份最後更新之後記了一筆 DELETE → 那是 dst 這邊刪掉的，照做會讓它復活；
    - 兩邊都有、但 dst 那份比較新（updated_at 較晚）→ 會被舊的蓋掉。"""
    n_src = c.execute(f"SELECT count(*) FROM {src}").fetchone()[0]
    n_dst = c.execute(f"SELECT count(*) FROM {dst}").fetchone()[0]
    gone = c.execute(f"SELECT count(*) FROM {dst} d WHERE NOT EXISTS (SELECT 1 FROM {src} s WHERE s.id = d.id AND s.user_id = d.user_id)").fetchone()[0]
    out = []
    if n_src == 0 and n_dst > 0:
        out.append(f"{src} 是空的、{dst} 有 {n_dst} 筆：方向可能跑反了（照做會把 {dst} 清空）")
    losers = [i for _, _, ids in dup_claims(c, dst, norm) for i in ids[1:]]
    fresh = c.execute(f"SELECT count(*) FROM {dst} d WHERE NOT EXISTS (SELECT 1 FROM {src} s WHERE s.id = d.id)"
                      " AND NOT (d.id = ANY(%s::uuid[]))"
                      " AND NOT EXISTS (SELECT 1 FROM rt_history h WHERE h.memory_id = d.id AND h.event = 'DELETE' AND h.at >= d.updated_at)",
                      (losers,)).fetchone()[0]
    if fresh:
        out.append(f"{dst} 有 {fresh} 筆是 {src} 沒有、也沒有刪除紀錄的（看起來是 {dst} 這邊新寫的，照做會被刪掉）")
    revive = c.execute(f"SELECT count(*) FROM {src} s WHERE NOT EXISTS (SELECT 1 FROM {dst} d WHERE d.id = s.id)"
                       " AND EXISTS (SELECT 1 FROM rt_history h WHERE h.memory_id = s.id AND h.event = 'DELETE' AND h.at >= s.updated_at)"
                       ).fetchone()[0]
    if revive:
        out.append(f"{src} 有 {revive} 筆在 {dst} 那邊已經刪掉了（有刪除紀錄），照做會讓它們復活")
    newer = c.execute(f"SELECT count(*) FROM {dst} d JOIN {src} s ON s.id = d.id WHERE d.updated_at > s.updated_at").fetchone()[0]
    if newer:
        out.append(f"{dst} 有 {newer} 筆比 {src} 那份新（照做會被舊的蓋掉）")
    return gone, out


def others(c):
    """除了自己以外，還有誰連著這個資料庫（圓桌沒停的話會在這裡）。"""
    return c.execute("SELECT count(*), string_agg(DISTINCT coalesce(nullif(application_name, ''), usename::text), ', ')"
                     " FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()"
                     " AND backend_type = 'client backend'").fetchone()


def digest(c, table, skip=()):
    """每區：筆數＋內容指紋（編號、作者、內文、metadata、向量、時間全部串起來的 md5）。skip 裡的編號不算。"""
    rows = c.execute(
        f"SELECT user_id, count(*), md5(string_agg(md5(concat_ws('|', id::text, coalesce(agent_id, '<null>'), memory,"
        f" metadata::text, coalesce(embedding::text, '<null>'), created_at::text, updated_at::text)), ',' ORDER BY id))"
        f" FROM {table} WHERE NOT (id = ANY(%s::uuid[])) GROUP BY user_id", (list(skip),)).fetchall()
    return {r[0]: (r[1], r[2]) for r in rows}


def dup_claims(c, table, norm):
    """同一個身分對同一個目標（正規化後）有兩張以上的告示牌：回 [(目標, 身分, [編號…新的在前])]。"""
    rows = c.execute(
        f"SELECT {norm}, agent_id, array_agg(id::text ORDER BY updated_at DESC, id DESC) FROM {table}"
        " WHERE user_id = 'roundtable-ops' AND metadata->>'type' = 'claim'"
        f" GROUP BY {norm}, agent_id HAVING count(*) > 1").fetchall()
    return [(r[0], r[1], list(r[2])) for r in rows]


def compare(c, src, dst, skip=()):
    a, b = digest(c, src, skip), digest(c, dst)
    bad = []
    for uid in sorted(set(a) | set(b)):
        if a.get(uid) != b.get(uid):
            na, nb = (a.get(uid) or (0,))[0], (b.get(uid) or (0,))[0]
            bad.append(f"{uid}：{src} {na} 筆、{dst} {nb} 筆" + ("（筆數一樣但內容不同）" if na == nb else ""))
    return a, bad


def mirror(c, src, dst, skip=()):
    """讓 dst 變成跟 src 一樣：dst 多的刪、src 有的補或蓋。skip 裡的編號不搬（也會從 dst 刪掉）。"""
    skip = list(skip)
    deleted = c.execute(f"DELETE FROM {dst} d WHERE NOT EXISTS (SELECT 1 FROM {src} s WHERE s.id = d.id AND s.user_id = d.user_id)"
                        " OR d.id = ANY(%s::uuid[])", (skip,)).rowcount
    conflict = "(id)" if dst == OLD else "(user_id, id)"
    upd = ", ".join(f"{k} = EXCLUDED.{k}" for k in ("agent_id", "memory", "metadata", "embedding", "created_at", "updated_at"))
    n = c.execute(f"INSERT INTO {dst} ({COLS}) SELECT {COLS} FROM {src} WHERE NOT (id = ANY(%s::uuid[]))"
                  f" ON CONFLICT {conflict} DO UPDATE SET {upd}", (skip,)).rowcount
    return deleted, n


def main(argv=None):
    ap = argparse.ArgumentParser(description="3.5 同庫拆表：rt_memories ⇄ rt_mem")
    ap.add_argument("cmd", choices=("check", "to-split", "to-single"))
    ap.add_argument("--drop-dup-claims", action="store_true", help="重複的告示牌只搬最新那張（只對 to-split 有用）")
    ap.add_argument("--force", action="store_true", help="方向檢查覺得可能跑反時仍照做（確定要用來源蓋掉目的地才加）")
    ap.add_argument("--ignore-connections", action="store_true", help="有別的連線也照搬（確定那些不是圓桌，例如觀察期的 Mem0）")
    ap.add_argument("--ignore-recent", action="store_true", help="剛剛有寫入也照搬")
    args = ap.parse_args(argv)
    dsn = os.environ.get("DATABASE_URL", "")
    if not dsn:
        say("要設 DATABASE_URL")
        return 1
    store = load_store()
    import psycopg
    try:
        split = ensure_schema(store, dsn)
        conn = psycopg.connect(dsn, connect_timeout=10)
    except Exception as e:  # noqa: BLE001
        say(f"連不上或建表失敗：{type(e).__name__}: {e}")
        return 1
    norm = store._CLAIM_NORM
    with conn as c:
        if args.cmd == "check":
            skip = [i for _, _, ids in dup_claims(c, OLD, norm) for i in ids[1:]
                    if not c.execute(f"SELECT 1 FROM {NEW} WHERE id = %s", (i,)).fetchone()]  # 搬家時故意略過的重複舊牌
            a, bad = compare(c, OLD, NEW, skip)
            say("各區筆數（rt_memories）：" + "、".join(f"{u} {v[0]}" for u, v in sorted(a.items())) if a else "rt_memories 是空的")
            for side in (OLD, NEW):
                for t, ag, ids in dup_claims(c, side, norm):
                    say(f"  {side} 有重複的告示牌：{ag} 對 {t} 有 {len(ids)} 張（最新 {ids[0][:8]}）")
            say(("兩邊一致" + (f"（不算搬家時略過的 {len(skip)} 張重複舊牌）" if skip else "")) if not bad
                else "兩邊不一致：\n  " + "\n  ".join(bad))
            return 0 if not bad else 2
        src, dst = (OLD, NEW) if args.cmd == "to-split" else (NEW, OLD)
        try:  # 搬的期間不准別人寫這兩張表（只保證核對時沒人插隊；圓桌沒停的話搬完它還是會寫舊表，所以下面還要查連線與最近寫入）
            c.execute(f"SET lock_timeout = '10s'; LOCK TABLE {src} IN SHARE MODE; LOCK TABLE {dst} IN EXCLUSIVE MODE")
        except psycopg.errors.LockNotAvailable:
            c.rollback()
            say(f"{src} 或 {dst} 有人正在寫，鎖不到：先 docker compose stop roundtable 再搬。這次沒有寫入。")
            return 2
        n_other, who = others(c)
        if n_other and not args.ignore_connections:
            c.rollback()
            say(f"還有 {n_other} 條別的連線連著這個資料庫（{who}）：圓桌沒停的話，搬完之後它還會往舊的那邊寫。"
                "先 docker compose stop roundtable 再搬；確定那些不是圓桌（例如 Mem0、你自己開的 psql）才加 --ignore-connections"
                "（只跳過這一項，方向檢查照做）。這次沒有寫入。")
            return 2
        try:
            quiet = float(os.environ.get("PG_SPLIT_QUIET_S") or 15)
        except ValueError:
            say("PG_SPLIT_QUIET_S 要是秒數")
            return 1
        last = c.execute("SELECT extract(epoch FROM now() - max(t)) FROM (SELECT max(updated_at) t FROM rt_memories"
                         " UNION ALL SELECT max(updated_at) FROM rt_mem UNION ALL SELECT max(at) FROM rt_history) x").fetchone()[0]
        if quiet > 0 and last is not None and float(last) < quiet and not args.ignore_recent:
            c.rollback()
            say(f"{float(last):.0f} 秒前還有人寫入記憶（圓桌每次動作都開新連線，光看連線抓不到）：圓桌真的停了嗎？"
                f"停好後等 {quiet:.0f} 秒再搬（確定沒人在寫才加 --ignore-recent）。這次沒有寫入。")
            return 2
        gone, warn = risky(c, src, dst, norm)
        say(f"計畫：{src} → {dst}，{dst} 會刪掉 {gone} 筆 {src} 沒有的列，其餘照 {src} 補齊或蓋過。")
        if warn:
            say("方向檢查發現（" + ("--force：照樣執行" if args.force else "擋下，這次沒有寫入") + "）：\n  " + "\n  ".join(warn))
        if warn and not args.force:
            c.rollback()
            say("要搬回 3.0 是 to-single、搬去拆表是 to-split；確定方向沒錯才加 --force。")
            return 2
        skip = []
        if args.cmd == "to-split":
            dups = dup_claims(c, OLD, norm)
            if dups and not args.drop_dup_claims:
                for t, ag, ids in dups:
                    say(f"重複的告示牌：{ag} 對 {t} 有 {len(ids)} 張（{', '.join(i[:8] for i in ids)}，最新在前）")
                say("新表有「同一個身分對同一個目標只能一張」的唯一鎖，這些搬不進去。加 --drop-dup-claims 只搬最新那張"
                    "（舊的暫時留在 rt_memories；之後 to-single 搬回去時會跟新表對齊而被清掉，它們只是過期的開工標記）。這次沒有寫入。")
                return 2
            skip = [i for _, _, ids in dups for i in ids[1:]]
        try:
            deleted, n = mirror(c, src, dst, skip)
            a, bad = compare(c, src, dst, skip)
        except psycopg.Error as e:
            c.rollback()
            say(f"搬的途中資料庫報錯，整個回滾（沒有寫入）：{type(e).__name__}: {e}")
            return 2
        if bad:
            c.rollback()
            say("搬完核對不一致，整個回滾（沒有寫入）：\n  " + "\n  ".join(bad))
            say("圓桌有停著嗎？搬的時候要 docker compose stop roundtable。")
            return 2
        c.commit()
    say(f"{src} → {dst}：寫入 {n} 筆、刪掉 {deleted} 筆多出來的" + (f"、略過 {len(skip)} 張重複的舊告示牌" if skip else ""))
    say("核對：各區筆數與內容指紋一致（" + "、".join(f"{u} {v[0]}" for u, v in sorted(a.items())) + "）")
    if args.cmd == "to-split":
        s = store.PgSplitStore(dsn=dsn, embed=split.embed, hnsw_build="sync")  # 照使用者的 RT_PG_HNSW（設成空的就不建）
        s.start(wait=5)  # 搬完才建唯一鎖、每區向量索引
        for note in s.notes:
            say(f"提醒：{note}")
        say("下一步：.env 設 RT_STORE=pg-split，docker compose up -d roundtable。要回滾：python tools/pg_split.py to-single，再改回 RT_STORE=pg。")
    else:
        say("下一步：.env 改回 RT_STORE=pg，docker compose up -d roundtable（就是 3.0 的樣子）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
