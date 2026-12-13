# 盲審包裹 I：公告欄後端：白板與動態

你是「金魚」審查員：你對這個專案一無所知，也不該知道。只根據下面的說明和程式碼判斷，不要猜測包裹外的東西。

## 這塊在做什麼（由設計者寫的需求）
同一個 AI 共用伺服器有一個給人類看的網頁「公告欄」。這一塊產生網頁要的資料：留言動態、每專案白板卡、哪些卡在等使用者、從路由表猜串名、寫入紀錄摘要。期望：時間/時區正確、沒有把 HTML 未跳脫的內容塞進網頁（XSS）、讀不到路由表不會炸。

## 請回答
1. 第一行寫 `判定：PASS` 或 `判定：FAIL`（有任何「嚴重」或「中」等級的洞就 FAIL）。
2. 一張洞表：| # | 等級（嚴重/中/小） | 位置（檔名:行號） | 問題（白話一句） | 會造成什麼後果 | 建議修法（一句） |
3. 只列你有把握、能在下面程式碼裡指出行號的問題；猜測的放最後「不確定」段，最多 3 條。
4. 不要評論風格、命名、註解語言。

## 程式碼

### server/server.py（第 3277–3748 行）
```
3277: def _rich(s: str) -> str:
3278:     """跳脫 HTML 後：網址變可點連結（只認 http/https）；路徑、`反引號`、函式或變數名變等寬字；```圍欄```變程式碼框。"""
3279:     esc, out, pos = html.escape, [], 0
3280:     s = s or ""
3281:     for m in RICH_RE.finditer(s):
3282:         out.append(esc(s[pos:m.start()]))
3283:         pos, g, v = m.end(), m.lastgroup, m.group()
3284:         if g == "fence":
3285:             out.append(f'<pre class="blk"><code>{esc(v[3:-3].strip(chr(10)))}</code></pre>')
3286:         elif g == "tick":
3287:             out.append(f"<code>{esc(v[1:-1])}</code>")
3288:         elif g == "url":
3289:             url = v.rstrip(".,;:!?")
3290:             u = esc(url, quote=True)
3291:             out.append(f'<a href="{u}" target="_blank" rel="noopener noreferrer">{u}</a>{esc(v[len(url):])}')
3292:         else:
3293:             out.append(f"<code>{esc(v)}</code>")
3294:     out.append(esc(s[pos:]))
3295:     return "".join(out)
3296: 
3297: 
3298: def _breaks(s: str) -> str:
3299:     """讓長段落好讀：編號項目(1)(2)各自換行，長文在句號後換行。"""
3300:     s = re.sub(r"\s*([（(]\d{1,2}[)）])", r"\n\1", s or "").strip()
3301:     if len(s) > 80:
3302:         s = re.sub(r"。(?=[^\n」』）)])", "。\n", s)
3303:     return s
3304: 
3305: 
3306: def _tw(ts) -> str:
3307:     try:
3308:         d = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
3309:         if d.tzinfo is None:
3310:             d = d.replace(tzinfo=dt.timezone.utc)
3311:         return d.astimezone(LOCAL_TZ).strftime("%m-%d %H:%M")
3312:     except Exception:
3313:         return str(ts)[:16]
3314: 
3315: 
3316: def _rel(ts) -> str:
3317:     try:
3318:         d = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
3319:         if d.tzinfo is None:
3320:             d = d.replace(tzinfo=dt.timezone.utc)
3321:         s = (dt.datetime.now(dt.timezone.utc) - d).total_seconds()
3322:         if s < 90:
3323:             return "剛剛"
3324:         if s < 3600:
3325:             return f"{int(s // 60)} 分鐘前"
3326:         if s < 86400:
3327:             return f"{int(s // 3600)} 小時前"
3328:     except Exception:
3329:         pass
3330:     return _tw(ts)
3331: 
3332: 
3333: def _day(ts) -> str:
3334:     try:
3335:         d = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
3336:         if d.tzinfo is None:
3337:             d = d.replace(tzinfo=dt.timezone.utc)
3338:         d = d.astimezone(LOCAL_TZ)
3339:         today = dt.datetime.now(LOCAL_TZ).date()
3340:         if d.date() == today:
3341:             return "今天"
3342:         if d.date() == today - dt.timedelta(days=1):
3343:             return "昨天"
3344:         return d.strftime("%m 月 %d 日")
3345:     except Exception:
3346:         return ""
3347: 
3348: 
3349: def _who(name: str) -> str:
3350:     n = (name or "?").lower()
3351:     for key in ("claude", "codex", "hermes", "user"):
3352:         if n.startswith(key):
3353:             return key
3354:     return "other"
3355: 
3356: 
3357: CLAIM_PREFIX = re.compile(r"^\[進行中\]\s*")
3358: 
3359: 
3360: def _board_html() -> str:
3361:     esc = html.escape
3362:     items = _list_all()
3363:     msgs = sorted([m for m in items if (m.get("metadata") or {}).get("type") == "message" and not _is_test(m)],
3364:                   key=lambda m: str(m.get("created_at")), reverse=True)[:80]
3365:     claims = [m for m in items if (m.get("metadata") or {}).get("type") == "claim"]
3366:     todo = [m for m in msgs if _is_todo(m)]
3367:     agents = sorted({(m.get("metadata") or {}).get("from", "?") for m in msgs})
3368: 
3369:     def badge(name):
3370:         return f'<span class="who w-{_who(name)}">{esc(str(name))}</span>'
3371: 
3372:     cl = []
3373:     for m in claims:
3374:         md = m.get("metadata") or {}
3375:         old = _age_hours(m) > CLAIM_TTL_HOURS
3376:         ts = m.get("updated_at") or m.get("created_at")
3377:         text = CLAIM_PREFIX.sub("", m.get("memory") or "")
3378:         cl.append(f'<li class="claim{" old" if old else ""}"><div class="ct"><b class="tg">{esc(md.get("target") or "?")}</b>'
3379:                   f'{badge(m.get("agent_id") or "?")}<span class="when" title="{html.escape(_tw(ts))}">'
3380:                   f'{html.escape(_rel(ts))}{"．已過期" if old else ""}</span></div><div class="cs">{_rich(text)}</div></li>')
3381:     rows, last_day = [], None
3382:     for m in msgs:
3383:         md = m.get("metadata") or {}
3384:         d = _day(m.get("created_at"))
3385:         if d != last_day:
3386:             rows.append(f'<div class="day">{d}</div>')
3387:             last_day = d
3388:         urgent = md.get("needs_action") == "yes"
3389:         readers = _readers(m)
3390:         sender = md.get("from", "?")
3391:         tags = ""
3392:         if urgent:
3393:             tags += '<span class="tag">已處理</span>' if readers else '<span class="tag hot">需處理</span>'
3394:         tags += '<span class="tag">已讀：' + esc("、".join(readers)) + "</span>" if readers else '<span class="tag">尚無人讀</span>'
3395:         if md.get("project") and md.get("project") != "general":
3396:             tags += f'<span class="tag">{esc(md.get("project"))}</span>'
3397:         body = f'<div class="b">{_rich(md.get("body") or "")}</div>' if md.get("body") else ""
3398:         ref = f'<div class="ref">檔案　{esc(md.get("ref"))}</div>' if md.get("ref") else ""
3399:         cls = "msg urgent" if urgent and not readers else "msg"
3400:         rows.append(f'<article class="{cls}" data-from="{esc(sender)}" data-to="{esc(md.get("to", ""))}">'
3401:                     f'<div class="av w-{_who(sender)}">{esc(sender[:1].upper())}</div><div class="mc">'
3402:                     f'<div class="line">{badge(sender)}<span class="arrow">→</span>{badge(md.get("to", "?"))}'
3403:                     f'<span class="when" title="{html.escape(_tw(m.get("created_at")))}">{html.escape(_rel(m.get("created_at")))}</span></div>'
3404:                     f'<h3>{_rich(md.get("subject") or "")}</h3>{body}{ref}<div class="tags">{tags}</div></div></article>')
3405:     chips = '<button class="chip on" data-f="">全部</button>' + "".join(
3406:         f'<button class="chip" data-f="{esc(a)}">{esc(a)}</button>' for a in agents)
3407:     opts = "".join(f"<option>{esc(a)}</option>" for a in sorted(_recipients() - {"user", "all"}))
3408:     claims_html = "".join(cl) or '<li class="none">目前沒有人認領任何機器</li>'
3409:     rows_html = "".join(rows) or '<div class="panel none">還沒有留言</div>'
3410:     return BOARD_TEMPLATE.format(n_claims=len(claims), n_todo=len(todo), n_msgs=len(msgs), claims=claims_html,
3411:                                  chips=chips, rows=rows_html, opts=opts)
3412: 
3413: 
3414: UUID_RE = re.compile(r"[0-9a-fA-F-]{36}")
3415: _reply_cache: dict = {}  # 原編號 →（查的時間, 封存副本或 None）；找到的一直記著，找不到的 10 分鐘後再查
3416: 
3417: 
3418: def _archived_reply(oid: str) -> dict:
3419:     """回覆的原留言不在共用區：多半是 14 天封存搬走了（公告欄串 10/19 回報，寫「不存在」使用者會以為資料丟了）。
3420:     從封存區拿原主旨，帶 archived＝封存日；封存區也沒有才寫「原留言已不存在」。公告欄每次刷新都會跑，所以記住結果。"""
3421:     if not UUID_RE.fullmatch(oid or ""):
3422:         return {"id": oid, "from": "?", "subject": "原留言已不存在"}
3423:     hit = _reply_cache.get(oid)
3424:     if hit is None or (hit[1] is None and time.time() - hit[0] > 600):
3425:         try:
3426:             hit = (time.time(), _archived_copy(oid))
3427:         except Exception:  # 封存區查不到（連線、編號不對）不能讓整個公告欄壞掉；不記，下次再查
3428:             hit = (0.0, None)
3429:         else:
3430:             if len(_reply_cache) > 2000:
3431:                 _reply_cache.clear()
3432:             _reply_cache[oid] = hit
3433:     if hit[1] is None:
3434:         return {"id": oid, "from": "?", "subject": "原留言已不存在"}
3435:     amd = hit[1].get("metadata") or {}
3436:     return {"id": oid, "from": amd.get("from", "?"), "from_session": amd.get("from_session") or "",
3437:             "subject": _rich(amd.get("subject") or ""), "archived": str(amd.get("archived_at") or "")[:10]}
3438: 
3439: 
3440: def _message_feed(m: dict, items: list, active: set | None = None) -> dict:
3441:     md = m.get("metadata") or {}
3442:     reply = None
3443:     if md.get("reply_to"):
3444:         try:
3445:             parent = _find_message(md["reply_to"], items)
3446:             pmd = parent.get("metadata") or {}
3447:             reply = {"id": parent["id"], "from": pmd.get("from", "?"), "from_session": pmd.get("from_session") or "",
3448:                      "subject": _rich(pmd.get("subject") or "")}
3449:         except ValueError:
3450:             reply = _archived_reply(md["reply_to"])
3451:     return {"id": m.get("id"), "from": md.get("from", "?"), "from_session": md.get("from_session") or "",
3452:             "to": md.get("to", "?"), "who": _who(md.get("from")),
3453:             "created": m.get("created_at"), "tw": _tw(m.get("created_at")), "day": _day(m.get("created_at")),
3454:             "subject": _rich(md.get("subject") or ""), "body": _rich(md.get("body") or ""),
3455:             "ref": md.get("ref") or "", "project": md.get("project") or "general",
3456:             "needs_action": md.get("needs_action") == "yes", "readers": _readers(m), "attachments": _atts(m),
3457:             "reply": reply, "votes": _votes(m), "opinion": _opinions(m, items, active),
3458:             "closed": _closed(m), "todo": _is_todo(m), "waiting_on": _waits(m)[0],
3459:             **({"waiting_all": _waits(m)} if len(_tos(md.get("to"))) > 1 else {})}
3460: 
3461: 
3462: _session_names_cache = {"mtime": None, "names": {}}
3463: 
3464: 
3465: def _session_names() -> dict:
3466:     """公告欄把 claude:串名 顯示成中文名稱用。路由表放在 UI_DIR/session-routes.json（格式見 docs/sessions.md）；檔案不在就回空的，頁面會直接顯示串名。
3467:     只給 label→title，不給 local_ 編號；inbox-test 開頭的測試串不給。"""
3468:     path = os.path.join(UI_DIR, "session-routes.json")
3469:     try:
3470:         mtime = os.path.getmtime(path)
3471:     except OSError:
3472:         return {}
3473:     if mtime != _session_names_cache["mtime"]:
3474:         names = {}
3475:         try:
3476:             with open(path, encoding="utf-8") as f:
3477:                 routes = json.load(f)
3478:             for v in routes.values():
3479:                 label = v.get("label", "") if isinstance(v, dict) else ""
3480:                 if LABEL_RE.match(label) and not label.startswith("inbox-test"):
3481:                     names[label] = str(v.get("title") or label)[:80]
3482:         except (OSError, ValueError, AttributeError):
3483:             names = {}
3484:         _session_names_cache.update(mtime=mtime, names=names)
3485:     return dict(_session_names_cache["names"])
3486: 
3487: 
3488: # ── U11 誰寫了多少／U05 找收件人──
3489: _routes_cache = {"mtime": None, "routes": {}}
3490: 
3491: 
3492: def _routes() -> dict:
3493:     """路由表全文（UI_DIR/session-routes.json，跟 _session_names 讀同一份）；讀不到回空的。"""
3494:     path = os.path.join(UI_DIR, "session-routes.json")
3495:     try:
3496:         mtime = os.path.getmtime(path)
3497:     except OSError:
3498:         return {}
3499:     if mtime != _routes_cache["mtime"]:
3500:         try:
3501:             with open(path, encoding="utf-8") as f:
3502:                 data = json.load(f)
3503:             routes = {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}
3504:         except (OSError, ValueError):
3505:             routes = {}
3506:         _routes_cache.update(mtime=mtime, routes=routes)
3507:     return _routes_cache["routes"]
3508: 
3509: 
3510: def _first_id(res) -> str:
3511:     return next((str(r.get("id")) for r in _items(res) if isinstance(r, dict) and r.get("id")), "")
3512: 
3513: 
3514: def _guess_session(agent: str, project: str) -> str:
3515:     """寫的人沒帶串名時猜是哪一串：Claude 寫的、而且這個專案在路由表只有一串訂閱，就算那一串。猜不到回空字串。"""
3516:     if _group(agent) != "claude" or not project:
3517:         return ""
3518:     subs = [str(v.get("label")) for v in _routes().values()
3519:             if project in (v.get("projects") or []) and LABEL_RE.match(str(v.get("label") or ""))]
3520:     return subs[0] if len(subs) == 1 else ""
3521: 
3522: 
3523: def _wlog(action: str, type_: str, project: str, memory_id: str, chars: int, session: str = ""):
3524:     """寫成功後記一筆寫入紀錄，回這個身分本週第幾筆；紀錄停用或寫不進去回 None（不擋寫入）。"""
3525:     if WRITES is None:
3526:         return None
3527:     me = current_agent.get() or "unknown"
3528:     try:
3529:         guess = "" if session else _guess_session(me, project or "")
3530:     except Exception:
3531:         guess = ""
3532:     return WRITES.record(me, action, type_ or "", project or "", memory_id or "", chars, session=session, guess=guess)
3533: 
3534: 
3535: def _writes_summary(days) -> dict:
3536:     """記憶頁「誰寫了多少」：GET /board/api/memory-writes?days=7。"""
3537:     if WRITES is None:
3538:         return {"enabled": False, "error": "寫入紀錄沒有啟用"}
3539:     titles = {k: re.split(r"[（(]", v, 1)[0].strip() or k for k, v in _session_names().items()}
3540:     data = WRITES.summary(days, titles=titles)
3541:     data["enabled"] = True
3542:     data["known"] = sorted({_write_log.person(a) for a in TOKENS.values()})  # 有權杖的每個代表（本週沒寫的頁面顯示 0）
3543:     return data
3544: 
3545: 
3546: def _claude_base() -> str:
3547:     """寄給 Claude 某一串時地址前面那段（claude-laptop；舊名 claude 已停用時自動換成正式名）。"""
3548:     return _canon("claude")
3549: 
3550: 
3551: def _lookup_matches(query: str, exclude: set | None = None) -> list:
3552:     if _lookup is None:
3553:         return []
3554:     cards = [{"project": (m.get("metadata") or {}).get("project"), "text": m.get("memory") or ""}
3555:              for m in _list_all() if _match(m, type="status")]
3556:     return _lookup.rank(query, _routes(), cards, sorted(set(TOKENS.values())), _claude_base(), exclude=exclude)
3557: 
3558: 
3559: def _lookup_fallback() -> str:
3560:     nav = _lookup.navigator(_routes()) if _lookup is not None else ""
3561:     return f"{_claude_base()}:{nav}" if nav else "claude"
3562: 
3563: 
3564: @mcp.tool()
3565: def session_lookup(query: str) -> dict:
3566:     """不知道某件事該寄給誰時先查：用專案代號、主題或關鍵字（例如「voice-lab」「公告欄 額度頁」「PVE 巡檢」）
3567:     比對收件匣路由表（每一串的名稱、負責專案、主題）和公告欄白板專案卡的「做事」欄，
3568:     回最像的 1～3 個收件地址（to，例如 claude-laptop:board-ui、codex-laptop）、負責的專案、一句說明。
3569:     查完用 message_send(to=matches[0].to, ...) 寄；或直接 message_send(to="auto", project=..., subject=...)
3570:     讓伺服器用同一套比對自己挑，挑不到就寄給預設收件人。都沒對上時 matches 是空的，fallback 是預設收件人的地址。"""
3571:     q = _clean(query, "query", 200)
3572:     if _lookup is None:
3573:         return {"query": q, "matches": [], "fallback": "claude", "note": "找收件人的模組沒有載入，請寄 claude"}
3574:     found = _lookup_matches(q)
3575:     fb = _lookup_fallback()
3576:     note = (f"最像的是 {found[0]['to']}" if found else f"沒有對上的串或專案，請寄預設收件人 {fb}，由它轉")
3577:     return {"query": q, "matches": found, "fallback": fb, "note": note}
3578: 
3579: 
3580: def _feed(limit: int, multi: bool = False) -> dict:
3581:     """新版公告欄的資料：最近 limit 則留言（舊到新）與目前的 claim。文字已在伺服器端跳脫並轉好格式。
3582:     multi＝頁面自己說看得懂逗號收件人（feed 帶 ?multi_to=1）才回 multi_to=true：2.2.0 正式版一看到就會寄逗號 to，
3583:     但顯示還不會拆（公告欄串 10/19），所以要等拆得開的版本自己來要。"""
3584:     items = _list_all()
3585:     msgs = sorted([m for m in items if (m.get("metadata") or {}).get("type") == "message" and not _is_test(m)],
3586:                   key=lambda m: str(m.get("created_at")))
3587:     todo_by, todo = {}, 0  # 待辦依「等誰」分：user／claude／codex／hermes／all；寄給好幾位的每位各算一次，總數只算一則
3588:     for m in msgs:
3589:         if _is_todo(m):
3590:             todo += 1
3591:             for w in _waits(m):
3592:                 todo_by[w] = todo_by.get(w, 0) + 1
3593:     active = _active(items)
3594:     out = []
3595:     n = max(10, min(limit, 500))
3596:     # 已讀不是結案：比最近 n 則更舊、但還沒結案的待辦也一起送，排在最前面（照時間舊到新），
3597:     # 不然「還沒完成」只篩得到最近 n 則，更舊的待辦會被說成「沒有待辦」。
3598:     for m in [m for m in msgs[:-n] if _is_todo(m)] + msgs[-n:]:
3599:         out.append(_message_feed(m, items, active))
3600:     claims = []
3601:     for m in items:
3602:         md = m.get("metadata") or {}
3603:         if md.get("type") == "claim":
3604:             ts = m.get("updated_at") or m.get("created_at")
3605:             claims.append({"target": md.get("target") or "?", "agent": m.get("agent_id") or "?",
3606:                            "who": _who(m.get("agent_id")), "when": _rel(ts), "old": _age_hours(m) > CLAIM_TTL_HOURS,
3607:                            "text": _rich(CLAIM_PREFIX.sub("", m.get("memory") or ""))})
3608:     statuses, research = _whiteboard(items)
3609:     return {"messages": out, "total": len(msgs), "todo": todo, "todo_by": todo_by, "claims": claims,
3610:             "recipients": sorted(_recipients() - {"user"}), "statuses": statuses, "research": research,
3611:             "sessions": _session_names(),
3612:             "aliases": {n: _canon(n) for s in ALIAS_SETS for n in s if _canon(n) != n},
3613:             **({"multi_to": True} if multi else {}), "avatars": _avatars()}
3614: 
3615: 
3616: STAGE_LABEL = {"planning": "規劃", "implementing": "進行中", "verifying": "驗證", "done": "完成"}
3617: RESEARCH_ITEM = re.compile(r"^\s*(\d{1,3})[.、．)）]\s*(.+)$")
3618: # 白板專案卡；格式寫在 project_set_status 說明
3619: WB_FIELD = re.compile(r"^\s*(名稱|主管|做事|現在)\s*[:：]\s*(.+?)\s*$")
3620: WB_STEP = re.compile(r"^\s*(?:[-*•]\s*)?(\[[ xXvV✓]\]|[✓✔☑✗✘☐])\s*(.+?)\s*$")
3621: WB_NOT_DONE = ("[ ]", "✗", "✘", "☐")
3622: # 專案卡卡在等使用者：「現在」那行的某一句，或第一個還沒勾的小目標，寫著在等使用者／本人。
3623: # 只看第一個沒勾的：後面幾步寫「（要使用者批准）」是之後的關卡，眼前還有事可做，不算卡住。
3624: WB_WAIT = re.compile(r"等(?:待)?\s*(?:使用者|本人|你)"
3625:                      r"|(?:要|需要?|請|待)\s*(?:使用者|本人)\s*(?:決定|批准|核准|批|回答|回覆|確認|拍板|同意|選|看|按|動手)"
3626:                      r"|(?:使用者|本人)\s*(?:決定|回答|批准|核准)(?![的了過後])")
3627: WB_USER_STEP = re.compile(r"^\s*(?:使用者|本人)")  # 小目標的主詞就是使用者，例：「使用者回答 6 個問題」
3628: 
3629: 
3630: def _blocked(text: str) -> tuple:
3631:     """（卡在使用者？, 那一句）。那一句是純文字：去掉「現在：」和勾選框，80 字內。"""
3632:     now, first = "", None
3633:     for ln in text.splitlines():
3634:         f, s = WB_FIELD.match(ln), WB_STEP.match(ln)
3635:         if f:
3636:             if f.group(1) == "現在" and not now:
3637:                 now = f.group(2)
3638:         elif s and first is None and s.group(1) in WB_NOT_DONE:
3639:             first = s.group(2)
3640:     hits = [x.strip() for x in re.split(r"[；;。]", now) if WB_WAIT.search(x)]
3641:     if not hits and first and (WB_WAIT.search(first) or WB_USER_STEP.match(first)):
3642:         hits = [first.strip()]
3643:     if not hits:
3644:         return False, ""
3645:     return True, hits[0] if len(hits[0]) <= 80 else hits[0][:79] + "…"
3646: 
3647: 
3648: TPE = LOCAL_TZ
3649: _status_hist = {}  # status 記憶 id → (updated_at, 更新次數)；白板每次輪詢都會用，內容沒變就不重查
3650: 
3651: 
3652: def _tpe_date(ts):
3653:     try:
3654:         d = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
3655:         if d.tzinfo is None:
3656:             d = d.replace(tzinfo=dt.timezone.utc)
3657:         return d.astimezone(TPE).date()
3658:     except Exception:
3659:         return None
3660: 
3661: 
3662: def _status_updates(m: dict):
3663:     """這筆 status 建立後被 project_set_status 改過幾次（數 Mem0 歷史裡的 UPDATE）；查不到回 None，頁面就不顯示。"""
3664:     mid, ts = m.get("id"), m.get("updated_at") or m.get("created_at")
3665:     hit = _status_hist.get(mid)
3666:     if hit and hit[0] == ts:
3667:         return hit[1]
3668:     try:
3669:         n = sum(1 for e in STORE.history(mid) if str(e.get("event")).upper() == "UPDATE")
3670:         md = m.get("metadata") or {}
3671:         n = max(0, n - int(md.get("pingpong_flips") or 0) - int(md.get("priority_flips") or 0))  # 白板切乒乓開關、改優先序也是一次 UPDATE，不算進度更新
3672:     except Exception:
3673:         return hit[1] if hit else None
3674:     _status_hist[mid] = (ts, n)
3675:     return n
3676: 
3677: 
3678: def _whiteboard(items: list) -> tuple:
3679:     """白板：各專案 status（完成的排後面），以及 research 專案狀態裡「1. …」開頭的每一行當成一個研究主題。"""
3680:     statuses, research = [], {"intro": "", "items": [], "when": "", "who": ""}
3681:     reviews = _review_board(items)  # 審查單：每張專案卡多一欄「審查」
3682:     for m in items:
3683:         md = m.get("metadata") or {}
3684:         if md.get("type") != "status":
3685:             continue
3686:         ts = _status_when(m)  # 切乒乓開關、優先序不算進度更新
3687:         text = TAG_STRIP.sub("", m.get("memory") or "")
3688:         who = md.get("updated_by") or m.get("agent_id") or "?"
3689:         if md.get("project") == "research":
3690:             lines = text.splitlines()
3691:             research.update(when=_rel(ts), who=who)
3692:             intro = []
3693:             for ln in lines:
3694:                 hit = RESEARCH_ITEM.match(ln)
3695:                 if not hit:
3696:                     if not research["items"]:
3697:                         intro.append(ln)
3698:                     elif ln.strip():  # 項目底下的續行併進上一項
3699:                         research["items"][-1]["raw"] += "\n" + ln.strip()
3700:                     continue
3701:                 research["items"].append({"n": int(hit.group(1)), "raw": hit.group(2).strip()})
3702:             for it in research["items"]:
3703:                 raw = it.pop("raw")
3704:                 title = re.split(r"[（(—]|\s-\s", raw, 1)[0].strip() or raw[:40]
3705:                 it.update(title=html.escape(title[:80]), detail=_rich(raw),
3706:                           done=bool(re.search(r"狀態[:：]\s*(已)?完成|［完成］|\[完成\]", raw)))
3707:             research["intro"] = _rich(" ".join(x.strip() for x in intro if x.strip()))
3708:             continue
3709:         stage = md.get("stage") or "implementing"
3710:         try:
3711:             epoch = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
3712:         except Exception:
3713:             epoch = 0
3714:         card, rest = {"名稱": "", "主管": "", "做事": "", "現在": ""}, []
3715:         steps = []
3716:         for ln in text.splitlines():
3717:             f, s = WB_FIELD.match(ln), WB_STEP.match(ln)
3718:             if f and not card[f.group(1)]:
3719:                 card[f.group(1)] = f.group(2)[:120]
3720:             elif s:
3721:                 steps.append({"t": _rich(s.group(2)[:120]), "done": s.group(1) not in WB_NOT_DONE})
3722:             else:
3723:                 rest.append(ln)
3724:         detail = "\n".join(rest).strip()
3725:         first = detail.splitlines()[0] if detail else ""
3726:         blocked, why = _blocked(text)
3727:         start = _tpe_date(m.get("created_at") or ts)
3728:         end = _tpe_date(ts) if stage == "done" else dt.datetime.now(TPE).date()
3729:         statuses.append({"project": md.get("project") or "?", "stage": stage, "stage_label": STAGE_LABEL.get(stage, stage),
3730:                          "who": who, "whoc": _who(who), "when": _rel(ts), "tw": _tw(ts), "epoch": epoch,
3731:                          "summary": _rich(first[:140] + ("…" if len(first) > 140 else "")), "text": _rich(_breaks(text)),
3732:                          "name": html.escape(card["名稱"]), "lead": html.escape(card["主管"]), "doers": html.escape(card["做事"]),
3733:                          "now": _rich(card["現在"]), "steps": steps[:30], "detail": _rich(_breaks(detail)),
3734:                          "day": (end - start).days + 1 if start and end else 0,
3735:                          "since": start.strftime("%m-%d") if start else "", "updates": _status_updates(m),
3736:                          "pingpong": _pingpong(md), "blocked_on_user": blocked, "blocked_why": html.escape(why),
3737:                          "priority": _priority(md), "reviews": reviews.get(md.get("project") or "?")})
3738:     statuses.sort(key=lambda s: (s["stage"] == "done", -s["epoch"]))
3739:     return statuses, research
3740: 
3741: 
3742: UI_DIR = os.environ.get("UI_DIR", "/ui")
3743: _ui_lock = threading.RLock()
3744: _UI_FILES = ("board.html", "memory.html", "versions.html", "monitor.html", "usage.html")  # ── 監控 ──／── 額度 ── 跟公告欄一起採用／回滾
3745: _UI_OPTIONAL = ("monitor.html", "usage.html")  # ── 監控 ──／── 額度 ── 舊備份沒有這兩頁，照樣可以讀、可以回滾（回滾回去就沒有那一頁）
3746: _last_rollback = {}
3747: 
3748: 
```
