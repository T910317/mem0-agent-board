# 盲審包裹 G：記憶搜尋

你是「金魚」審查員：你對這個專案一無所知，也不該知道。只根據下面的說明和程式碼判斷，不要猜測包裹外的東西。

## 這塊在做什麼（由設計者寫的需求）
同一個 AI 共用伺服器。memory_search 讓 AI 用意思或關鍵字（IP、編號等英數）搜共用記憶，先用向量搜、再加關鍵字分數、可選重排序服務，最後依專案/類型/作者過濾並回摘要。期望：過濾後結果不少給、權限外的不露出、重排序服務掛了能退回、英數詞能命中。

## 請回答
1. 第一行寫 `判定：PASS` 或 `判定：FAIL`（有任何「嚴重」或「中」等級的洞就 FAIL）。
2. 一張洞表：| # | 等級（嚴重/中/小） | 位置（檔名:行號） | 問題（白話一句） | 會造成什麼後果 | 建議修法（一句） |
3. 只列你有把握、能在下面程式碼裡指出行號的問題；猜測的放最後「不確定」段，最多 3 條。
4. 不要評論風格、命名、註解語言。

## 程式碼

### server/server.py（第 2622–2830 行）
```
2622: def _kw_terms(query: str) -> list:
2623:     """問句裡要一字不差比對的詞：英數字串（設備名、IP、VM 編號、網址、代號）。中文交給向量。"""
2624:     out = []
2625:     for t in _KW_RE.findall(query.lower()):
2626:         if len(t) >= 2 and t not in out:
2627:             out.append(t)
2628:     return out[:12]
2629: 
2630: 
2631: def _kw_corpus(uid: str = USER_ID) -> list:
2632:     """某一層的 (記憶, 小寫內文) 快照。原則記憶層、交流層從 _list_all()（有 5 秒快取）取，照記憶的 type 分層
2633:     （_uid_for），不再自己每 KW_TTL 秒整批撈一次；其他區（封存等）照舊直接列。"""
2634:     at, docs = _kw_snap.get(uid, (0.0, []))
2635:     if not docs or time.monotonic() - at > KW_TTL:
2636:         if uid in (USER_ID, OPS_UID):
2637:             rows = [m for m in _list_all() if _uid_for((m.get("metadata") or {}).get("type")) == uid]
2638:         else:
2639:             rows = _list_uid(uid)
2640:         docs = [(m, (m.get("memory") or "").lower()) for m in rows]
2641:         _kw_snap[uid] = (time.monotonic(), docs)
2642:     return docs
2643: 
2644: 
2645: def _kw_scores(terms: list, docs: list) -> dict:
2646:     """每則記憶的關鍵字分（0～1）：問句的英數詞中了幾個，越少見的詞越重（用整區算）；整區都沒有的詞不算。"""
2647:     if not terms or not docs:
2648:         return {}
2649:     pats = [re.compile(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])") for t in terms]
2650:     hit = [[t in text and p.search(text) is not None for t, p in zip(terms, pats)] for _, text in docs]
2651:     n = len(docs)
2652:     df = [sum(h[i] for h in hit) for i in range(len(terms))]
2653:     w = [(math.log((n + 1) / (d + 1)) / math.log(n + 1)) ** KW_POWER if d else 0.0 for d in df]
2654:     used = sum(1 for d in df if d)
2655:     out = {}
2656:     for (m, _), h in zip(docs, hit):
2657:         s = sum(wi for wi, hi in zip(w, h) if hi)
2658:         if s > 0:
2659:             out[m.get("id")] = (s / used, m)
2660:     return out
2661: 
2662: 
2663: # 排序（rerank，2026-10-24，依據千題考試（題庫自備）：bge 排混合排序的前 20 名，
2664: # 第 1 名命中 70.5%→86.2%，見 results/metrics_out.md）：混合排序選好候選後，把前 RERANK_TOPN 則的全文
2665: # 送 llama-server 的 /v1/rerank 重排，沒進前 N 的接在後面照原順序。預設關；逾時、連不上、回傳格式不對
2666: # 都退回混合排序並記一行 log，搜尋本身不能壞。
2667: RERANK_ENABLED = os.environ.get("MEM0_RERANK_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")
2668: RERANK_URL = os.environ.get("MEM0_RERANK_URL", "http://rerank:8300").rstrip("/")
2669: RERANK_MODEL = os.environ.get("MEM0_RERANK_MODEL", "bge-reranker-v2-m3")  # llama-server 只掛一個模型時不看這欄
2670: RERANK_TOPN = int(os.environ.get("MEM0_RERANK_TOPN", "15"))  # 2026-11-30 由 20 改 15：200 題實測第 1 名、前 5 名命中都沒掉，排序耗時 p50 628→470、p95 892→656 ms
2671: RERANK_TIMEOUT = float(os.environ.get("MEM0_RERANK_TIMEOUT", "4"))
2672: RERANK_DOC_CHARS = 1500  # 每則送多少字；模型上限 512 字詞，中文約一字一詞，再長也看不到
2673: 
2674: 
2675: _rerank_http = ClientPool()
2676: _rerank_http_close = _rerank_http.close
2677: 
2678: 
2679: @_diag.timed("rerank_ms")
2680: def _rerank(query: str, order: list, texts: dict) -> list:
2681:     """order 是照混合排序的候選 id，texts 是 id → 全文。回傳重排後的 id 順序；任何失敗都原樣回傳 order。"""
2682:     head = order[:max(0, RERANK_TOPN)]
2683:     if len(head) < 2:
2684:         return order
2685:     try:
2686:         with _rerank_http.client() as _http:
2687:             r = _http.post(RERANK_URL + "/v1/rerank", timeout=RERANK_TIMEOUT,
2688:                            json={"model": RERANK_MODEL, "query": query, "top_n": len(head),
2689:                                  "documents": [(texts.get(i) or "")[:RERANK_DOC_CHARS] for i in head]})
2690:         r.raise_for_status()
2691:         res = r.json()["results"]
2692:         score = {}
2693:         for x in res:
2694:             k, s = x["index"], x["relevance_score"]
2695:             if not isinstance(k, int) or not 0 <= k < len(head) or k in score or not isinstance(s, (int, float)):
2696:                 raise ValueError(f"回傳格式不對：{str(x)[:80]}")
2697:             score[k] = float(s)
2698:         if not score:
2699:             raise ValueError("回傳沒有任何結果")
2700:     except Exception as e:
2701:         _diag.flag("rerank_fallback", _diag.error_code(e))
2702:         print(f"[搜尋排序] 退回混合排序：{_diag.error_code(e)}", flush=True)
2703:         return order
2704:     # 有分數的照分數排（同分維持原順序）；萬一有幾則沒拿到分數，接在有分數的後面照原順序
2705:     ranked = sorted(score, key=lambda k: -score[k]) + [k for k in range(len(head)) if k not in score]
2706:     return [head[k] for k in ranked] + order[len(head):]
2707: 
2708: 
2709: def _in_scope(m: dict, filters: dict) -> bool:
2710:     md = m.get("metadata") or {}
2711:     return all((m.get("agent_id") if k == "agent_id" else md.get(k)) == v
2712:                for k, v in filters.items() if k != "user_id")
2713: 
2714: 
2715: # 精簡版：搜尋、列表預設每則只回開頭一段，
2716: # 要全文用 memory_get。10 則精簡版約是改版前 5 則全文的一半 token。
2717: SNIP_CHARS = 100     # 精簡版每則給幾個字
2718: SNIP_SLACK = 30      # 全文只比這多一點就整段給，不切
2719: LIST_PAGE = 50       # memory_list 一頁預設幾則（最多 200）
2720: 
2721: 
2722: def _snip(text: str, terms: list) -> str:
2723:     """精簡版內文：去掉 [筆記] 這類標籤、空白併成一格，取開頭 SNIP_CHARS 字；
2724:     問句的英數詞在後面才出現時，補上它前後一小段，看得出為什麼搜到這則。"""
2725:     t = re.sub(r"\s+", " ", TAG_RE.sub("", text or "")).strip()
2726:     if len(t) <= SNIP_CHARS + SNIP_SLACK:
2727:         return t
2728:     out = t[:SNIP_CHARS] + "…"
2729:     for w in terms:
2730:         hit = re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", t, re.I)
2731:         if hit and hit.start() >= SNIP_CHARS:
2732:             out += t[max(SNIP_CHARS, hit.start() - 30): hit.end() + 40] + "…"
2733:             break
2734:     return out
2735: 
2736: 
2737: def _brief(m: dict, terms: list) -> dict:
2738:     """精簡版一則：date 是留言的寄出日、其他類型的最後修改日；chars 是全文字數。"""
2739:     md = m.get("metadata") or {}
2740:     ts = m.get("created_at") if md.get("type") == "message" else (m.get("updated_at") or m.get("created_at"))
2741:     return {"id": m.get("id"), "type": md.get("type"), "project": md.get("project"), "agent": m.get("agent_id"),
2742:             "date": str(ts or "")[:10], "text": _snip(m.get("memory"), terms), "chars": len(m.get("memory") or "")}
2743: 
2744: 
2745: @mcp.tool(meta={"anthropic/alwaysLoad": True})
2746: @_diag.direct_search
2747: def memory_search(query: str, project: str = "", type: str = "", agent: str = "", limit: int = 10,
2748:                   full: bool = False, archived: bool = False, messages: bool = False) -> list:
2749:     """搜尋共用記憶（比意思，也比對 IP、VM 編號等英數詞）。預設只搜決策、筆記、進度卡，留言要帶 messages=true；可用 project、type 縮小範圍。"""
2750:     q = _clean(query, "query", 500)
2751:     key = q.strip().lower()
2752:     if re.fullmatch(r"[0-9a-f]{8}(?:[0-9a-f-]{0,28})", key):  # 只打編號：直接回那則全文（還沒拿到 memory_get 的舊連線也能用）
2753:         got = [r for r in memory_get(key) if "error" not in r]
2754:         if got:
2755:             return [{**r, "score": 1.0} for r in got]
2756:     filters = {}
2757:     if project.strip():
2758:         filters["project"] = _proj(project)
2759:     if type.strip():
2760:         filters["type"] = type.strip()
2761:     if agent.strip():
2762:         filters["agent_id"] = agent.strip()
2763:     if archived:
2764:         uids = [MSG_ARCHIVE_UID]
2765:     elif filters.get("type") in OPS_TYPES:
2766:         uids = [OPS_UID]
2767:     else:  # 預設只搜原則記憶層，答案不會被大量留言擠掉
2768:         uids = [USER_ID, OPS_UID] if messages else [USER_ID]
2769:     pool = []
2770:     with _diag.stage("recall_ms"):
2771:         for uid in uids:
2772:             pool += STORE.search(uid, q, filters, SEARCH_POOL)
2773:     cand = {m.get("id"): (m.get("score") or 0.0, m) for m in pool}
2774:     floor = min((s for s, _ in cand.values()), default=0.0)  # 這次撈到最不相關那則的相似度
2775:     kw = {}
2776:     terms = _kw_terms(q)
2777:     if terms:
2778:         try:
2779:             with _diag.stage("keyword_ms"):
2780:                 kw = _kw_scores(terms, [d for uid in uids for d in _kw_corpus(uid)])
2781:         except Exception as e:  # 列整區失敗仍照舊退回向量搜尋，另記不含內文的原因碼
2782:             _diag.flag("keyword_fallback", _diag.error_code(e))
2783:             kw = {}
2784:         extra = sorted(((k, i, m) for i, (k, m) in kw.items()
2785:                         if i not in cand and k >= KW_MIN and _in_scope(m, filters)), key=lambda x: -x[0])
2786:         for _, i, m in extra[:KW_EXTRA]:  # 向量沒撈到、只靠關鍵字補進來的，相似度當成墊底那則
2787:             cand[i] = (floor, m)
2788: 
2789:     def final(i):  # 類型只按「比墊底那則多相關多少」的比例加減，本來就不相關的不會被類型抬上來
2790:         s, m = cand[i]
2791:         adj = TYPE_ADJ.get((m.get("metadata") or {}).get("type"), 0.0)
2792:         return s + (s - floor) * adj + KW_WEIGHT * kw.get(i, (0.0,))[0]
2793: 
2794:     order = sorted(cand, key=final, reverse=True)
2795:     if RERANK_ENABLED:  # score 欄照舊是混合排序的分數，重排後不一定由高到低
2796:         order = _rerank(q, order, {i: cand[i][1].get("memory") for i in order[:max(0, RERANK_TOPN)]})
2797:     out, seen = [], set()
2798:     for i in order:
2799:         m = _unarchived(cand[i][1]) if archived else cand[i][1]
2800:         if m.get("id") in seen:  # 封存搬到一半重來過，同一則可能有兩份副本
2801:             continue
2802:         if _msg_hidden(m):  # 讀不到的留言不列，也不佔名額
2803:             continue
2804:         seen.add(m.get("id"))
2805:         row = _fmt(m) if full else _brief(m, terms)
2806:         row["score"] = round(final(i), 4)
2807:         if archived:
2808:             row["archived"] = str((cand[i][1].get("metadata") or {}).get("archived_at") or "")[:10]
2809:         out.append(row)
2810:         if len(out) >= max(1, min(limit, 20)):
2811:             break
2812:     return out
2813: 
2814: 
2815: @mcp.tool()
2816: def memory_list(project: str = "", type: str = "", limit: int = LIST_PAGE, offset: int = 0, full: bool = False) -> dict:
2817:     """盤點用：依專案、類型列出記憶，最近有動靜的在前，一次最多 50 則（limit 最多 200），用 offset 往後翻頁
2818:     （回傳的 next_offset 是下一頁；沒有下一頁就是 null）。每則只回精簡版；要全文用 memory_get，或帶 full=true。
2819:     找特定的事請用 memory_search，比較省。超過 14 天的留言已自動封存，不會列出。"""
2820:     p = _proj(project) if project.strip() else None
2821:     t = type.strip() or None
2822:     rows = [m for m in _list_all() if _match(m, project=p, type=t) and not _msg_hidden(m)]
2823:     rows.sort(key=lambda m: str(m.get("updated_at") or m.get("created_at") or ""), reverse=True)
2824:     n, o = max(1, min(limit, 200)), max(0, offset)
2825:     page = rows[o:o + n]
2826:     return {"total": len(rows), "offset": o, "next_offset": o + n if o + n < len(rows) else None,
2827:             "items": [_fmt(m) if full else _brief(m, []) for m in page]}
2828: 
2829: 
2830: @mcp.tool()
```
