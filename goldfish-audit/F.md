# 盲審包裹 F：技能與人格檔

你是「金魚」審查員：你對這個專案一無所知，也不該知道。只根據下面的說明和程式碼判斷，不要猜測包裹外的東西。

## 這塊在做什麼（由設計者寫的需求）
同一個 AI 共用伺服器。「技能」是一包給 AI 讀的操作說明檔，可列出與讀取；「人格」是每個 AI 自己的設定檔，可讀與寫入（可能分段）。期望：讀檔不能路徑穿越、寫人格只能寫自己的、分段拼接不會壞、大檔有上限。

## 請回答
1. 第一行寫 `判定：PASS` 或 `判定：FAIL`（有任何「嚴重」或「中」等級的洞就 FAIL）。
2. 一張洞表：| # | 等級（嚴重/中/小） | 位置（檔名:行號） | 問題（白話一句） | 會造成什麼後果 | 建議修法（一句） |
3. 只列你有把握、能在下面程式碼裡指出行號的問題；猜測的放最後「不確定」段，最多 3 條。
4. 不要評論風格、命名、註解語言。

## 程式碼

### server/server.py（第 2409–2621 行）
```
2409: def _skill_dir(name: str) -> str:
2410:     n = (name or "").strip()
2411:     if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,80}", n):
2412:         raise ValueError("技能名稱只能用小寫英文、數字與 . _ -")
2413:     d = os.path.join(SKILLS_ROOT, "skills", n)
2414:     if not os.path.isfile(os.path.join(d, "SKILL.md")):
2415:         raise ValueError(f"共用技能庫沒有 {n}")
2416:     return d
2417: 
2418: 
2419: def _manifest() -> list:
2420:     import json
2421:     with open(os.path.join(SKILLS_ROOT, "manifest.json"), encoding="utf-8") as f:
2422:         return json.load(f)["skills"]
2423: 
2424: 
2425: def _embed_raw(texts: list) -> list:
2426:     """打 embedding 服務算向量，不快取（儲存層的新增、更新、搜尋用這個，內容量大、不該留在記憶體）。"""
2427:     r = httpx.post(EMB_URL + "/v1/embeddings", json={"model": EMB_MODEL, "input": texts}, timeout=60)
2428:     r.raise_for_status()
2429:     return [d["embedding"] for d in r.json()["data"]]
2430: 
2431: 
2432: def _embed(texts: list) -> list:
2433:     """技能搜尋用：同一段文字只算一次。"""
2434:     todo = list(dict.fromkeys(t for t in texts if t not in _emb_cache))
2435:     if todo:
2436:         if len(_emb_cache) + len(todo) > EMB_CACHE_MAX:
2437:             _emb_cache.clear()
2438:             todo = list(dict.fromkeys(texts))
2439:         for t, v in zip(todo, _embed_raw(todo)):
2440:             _emb_cache[t] = v
2441:     return [_emb_cache[t] for t in texts]
2442: 
2443: 
2444: @mcp.tool()
2445: def skill_list(query: str = "", limit: int = 20) -> list:
2446:     """列出圓桌共用技能庫（所有 AI 共用的自訂技能唯一正本）。
2447:     新增或修改技能前，先用 query 描述你想做的技能，查有沒有相似的已存在（score 越高越像，>0.8 多半重複）。"""
2448:     rows = _manifest()
2449:     if not query.strip():
2450:         return [{k: r[k] for k in ("name", "description", "sha256")} for r in rows][: max(1, min(limit, 200))]
2451:     descs = [f"{r['name']}: {r['description']}" for r in rows]
2452:     vecs = _embed(descs + [_clean(query, "query", 500)])
2453:     q = vecs[-1]
2454:     qn = sum(x * x for x in q) ** 0.5 or 1.0
2455:     scored = []
2456:     for r, v in zip(rows, vecs[:-1]):
2457:         vn = sum(x * x for x in v) ** 0.5 or 1.0
2458:         scored.append({"name": r["name"], "description": r["description"], "sha256": r["sha256"],
2459:                        "score": round(sum(a * b for a, b in zip(q, v)) / (qn * vn), 3)})
2460:     scored.sort(key=lambda x: -x["score"])
2461:     return scored[: max(1, min(limit, 50))]
2462: 
2463: 
2464: @mcp.tool()
2465: def skill_get(name: str, file: str = "SKILL.md") -> dict:
2466:     """讀共用技能庫裡某個技能的檔案（預設 SKILL.md）。要整包安裝請用 HTTPS GET /skills/<name>.tar.gz（同一把權杖）。"""
2467:     d = _skill_dir(name)
2468:     p = os.path.normpath(os.path.join(d, file))
2469:     if not p.startswith(d + os.sep) or not os.path.isfile(p):
2470:         raise ValueError(f"{name} 裡沒有 {file}")
2471:     files = sorted(os.path.relpath(os.path.join(r, f), d) for r, _, fs in os.walk(d) for f in fs)
2472:     with open(p, encoding="utf-8", errors="replace") as f:
2473:         text = f.read()
2474:     return {"name": name, "file": file, "files": files, "text": text[:60000], "truncated": len(text) > 60000}
2475: 
2476: 
2477: PERSONA_UID = "personas"  # 人格另放一區，一般工具都碰不到
2478: 
2479: 
2480: @mcp.tool()
2481: def persona_get(name: str, kind: str = "soul") -> dict:
2482:     """取得某個人格的備份（PERSONA_NAMES 設定的名字，另有 default）。
2483:     只有使用者明確說「扮演某某」「用某某人格」時才可以呼叫，平常做事一律不要呼叫。
2484:     kind：soul＝說話方式與個性；notes＝該人格自己的筆記。"""
2485:     n, k = _clean(name, "name", 40).lower(), (kind or "soul").strip().lower()
2486:     if k not in ("soul", "notes"):
2487:         raise ValueError("kind 只能是 soul 或 notes")
2488:     items = _list_uid(PERSONA_UID)
2489:     pick =lambda who: [m for m in items if (m.get("metadata") or {}).get("persona") == who
2490:                         and (m.get("metadata") or {}).get("kind") == k]
2491:     parts = pick(n)
2492:     if not parts and k == "notes":
2493:         parts = pick("default")  # 人格沒有自己的筆記時用 default 的
2494:     if not parts:
2495:         names = sorted({(m.get("metadata") or {}).get("persona") for m in items} - {None})
2496:         raise ValueError(f"找不到 {n} 的 {k}；有的人格：{names}")
2497:     # 2026-11-21 審查第 6 條：同一人格同一種類若同時有幾版（寫到一半失敗留下的），只取「段數齊全」的同一個 sha256 那一版
2498:     groups: dict = {}
2499:     for m in parts:
2500:         groups.setdefault((m.get("metadata") or {}).get("sha256"), []).append(m)
2501:     if len(groups) > 1:
2502:         full = [g for g in groups.values()
2503:                 if len(g) == int((g[0].get("metadata") or {}).get("parts") or 0)]
2504:         if full:
2505:             parts = max(full, key=lambda g: max(str(x.get("created_at") or "") for x in g))
2506:     parts.sort(key=lambda m: int((m.get("metadata") or {}).get("part") or 0))
2507:     md = parts[0].get("metadata") or {}
2508:     return {"persona": n, "kind": k, "source": md.get("source"), "text": "\n\n".join(m.get("memory") or "" for m in parts)}
2509: 
2510: 
2511: PERSONA_WRITERS = {x.strip().lower() for x in os.environ.get("PERSONA_WRITERS", "").split(",") if x.strip()}  # 只有這些身分能寫人格區
2512: PERSONA_NAMES = {x.strip().lower() for x in os.environ.get("PERSONA_NAMES", "").split(",") if x.strip()}  # 可寫的人格名字；default 不自動同步
2513: PERSONA_MAX_CHARS = 20000
2514: PERSONA_CHUNK = 800
2515: SECRET_PATTERNS = [
2516:     ("私鑰區塊", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
2517:     ("sk- 類金鑰", re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}")),
2518:     ("GitHub 權杖", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
2519:     ("AWS 金鑰", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
2520:     ("Bearer 權杖", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{20,}")),
2521:     ("密碼／金鑰賦值", re.compile(r"(?i)\b(password|passwd|secret|api[_-]?key|token)\b\s*[:=]\s*\S{6,}")),
2522:     ("長十六進位字串", re.compile(r"\b[0-9a-fA-F]{32,}\b")),
2523: ]
2524: 
2525: 
2526: def _persona_chunks(text: str) -> list:
2527:     """依空行分段後合併到約 PERSONA_CHUNK 字；過長的段落硬切。結果用 \\n\\n 接回即為標準形。"""
2528:     paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
2529:     pieces = []
2530:     for p in paras:
2531:         while len(p) > PERSONA_CHUNK:
2532:             pieces.append(p[:PERSONA_CHUNK])
2533:             p = p[PERSONA_CHUNK:]
2534:         pieces.append(p)
2535:     out, cur = [], ""
2536:     for p in pieces:
2537:         if cur and len(cur) + 2 + len(p) > PERSONA_CHUNK:
2538:             out.append(cur)
2539:             cur = p
2540:         else:
2541:             cur = f"{cur}\n\n{p}" if cur else p
2542:     if cur:
2543:         out.append(cur)
2544:     return out
2545: 
2546: 
2547: def _persona_parts(items: list, name: str, kind: str) -> list:
2548:     return sorted([m for m in items if (m.get("metadata") or {}).get("persona") == name
2549:                    and (m.get("metadata") or {}).get("kind") == kind],
2550:                   key=lambda m: int((m.get("metadata") or {}).get("part") or 0))
2551: 
2552: 
2553: @mcp.tool()
2554: def persona_put(name: str, kind: str, text: str, source: str = "") -> dict:
2555:     """（只有被授權的 Hermes 人格可用）更新某個人格的備份：name＝PERSONA_NAMES 裡的名字，kind＝soul 或 notes。
2556:     text 是該檔完整內容（整份取代，不是追加）。寫前會檢查機密、內容沒變就不寫、寫後讀回比對。
2557:     不收 USER.md、聊天紀錄、私人筆記。"""
2558:     me = current_agent.get()
2559:     if not (_names(me) & PERSONA_WRITERS):  # 改名後用舊名登記的權限照樣有效
2560:         raise ValueError("你的身分沒有寫入人格區的權限")
2561:     n, k = _clean(name, "name", 40).lower(), (kind or "").strip().lower()
2562:     if n not in PERSONA_NAMES:
2563:         raise ValueError(f"name 只能是 {sorted(PERSONA_NAMES)}")
2564:     if k not in ("soul", "notes"):
2565:         raise ValueError("kind 只能是 soul 或 notes")
2566:     t = _clean(text, "text", PERSONA_MAX_CHARS)
2567:     hits = [label for label, rx in SECRET_PATTERNS if rx.search(t)]
2568:     if hits:
2569:         raise ValueError(f"內容疑似含機密（{'、'.join(hits)}），已拒絕寫入；請移除後再送，不要把機密放進記憶")
2570:     chunks = _persona_chunks(t)
2571:     canon = "\n\n".join(chunks)
2572:     sha = hashlib.sha256(canon.encode("utf-8")).hexdigest()
2573:     src = (source or "").strip()[:200]
2574:     with _write_lock:
2575:         def listing():
2576:             return _list_uid(PERSONA_UID)
2577:         old = _persona_parts(listing(), n, k)
2578:         if old and "\n\n".join(m.get("memory") or "" for m in old) == canon:
2579:             return {"persona": n, "kind": k, "changed": False, "parts": len(old), "sha256": sha}
2580:         src_final = src or ((old[0].get("metadata") or {}).get("source") or "") if old else src
2581:         try:
2582:             for i, ch in enumerate(chunks, 1):
2583:                 _st_add(PERSONA_UID, f"hermes-{n}", ch,
2584:                           {"type": "persona", "persona": n, "kind": k, "part": i, "parts": len(chunks),
2585:                            "source": src_final, "sha256": sha, "written_by": me})
2586:         except Exception:
2587:             # 2026-11-21 審查第 6 條：分段寫到一半失敗，把這次已寫的段撤掉（舊的保留），不讓新舊混在庫裡
2588:             with contextlib.suppress(Exception):
2589:                 for m in _persona_parts(listing(), n, k):
2590:                     if (m.get("metadata") or {}).get("sha256") == sha:
2591:                         _st_delete(m["id"])
2592:             raise
2593:         now = listing()
2594:         fresh = [m for m in _persona_parts(now, n, k) if (m.get("metadata") or {}).get("sha256") == sha]
2595:         if "\n\n".join(m.get("memory") or "" for m in fresh) != canon or len(fresh) != len(chunks):
2596:             for m in fresh:  # 讀回不一致：撤掉剛寫的，保留舊的（撤不掉也照樣報下面那個錯）
2597:                 with contextlib.suppress(Exception):
2598:                     _st_delete(m["id"])
2599:             raise ShownError("寫後讀回比對不一致，已撤回這次寫入，舊內容保持不變")
2600:         for m in old:
2601:             with contextlib.suppress(Exception):
2602:                 _st_delete(m["id"])
2603:     return {"persona": n, "kind": k, "changed": True, "parts": len(chunks), "sha256": sha, "by": me}
2604: 
2605: 
2606: # 搜尋的混合排序：
2607: # Mem0 內建的關鍵字比對照英文斷詞，中文整句黏成一個詞、IP 因為有小數點被丟掉，而且只幫向量已撈到的加分，
2608: # 所以設備名、IP、VM 編號這類短詞幾乎搜不到。改成在這裡排：向 Mem0 多要一些向量結果，
2609: # 拿整區快照一字不差比對問句裡的英數詞（少見的詞加比較多），向量沒撈到但關鍵字中的也補進來，最後依類型微調。
2610: # 參數用報告的 20 題加 8 題短詞題掃過；改參數前先重跑那份評測。
2611: SEARCH_POOL = 60     # 向 Mem0 要幾筆向量結果（它內部本來就先撈 60 筆再截）
2612: KW_WEIGHT = 0.3      # 關鍵字分（0～1）乘上這個加進相似度；相似度大約落在 0.25～0.8
2613: KW_POWER = 2.0       # 詞的稀有度（0～1）再平方：IP、CT42 這種少見的詞幾乎全加，PVE、IP、Mem0 這種常見詞只加一點
2614: KW_MIN = 0.3         # 向量沒撈到、只靠關鍵字補進來的，關鍵字分至少要這麼高
2615: KW_EXTRA = 20        # 只靠關鍵字補進來的最多幾則
2616: TYPE_ADJ = {"decision": 0.2, "status": 0.2, "message": -0.2}  # 決策、狀態往前，留言往後（按相關程度的比例，見 final）
2617: KW_TTL = 30          # 關鍵字比對用的整區快照留幾秒（672 則時列一次約 0.12 秒）
2618: _KW_RE = re.compile(r"[a-z0-9](?:[a-z0-9._:/-]*[a-z0-9])?")
2619: _kw_snap: dict = {}  # 區（user_id）→ (列出的時間, [(記憶, 小寫內文)])
2620: 
2621: 
```
