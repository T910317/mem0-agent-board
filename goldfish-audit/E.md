# 盲審包裹 E：審查單

你是「金魚」審查員：你對這個專案一無所知，也不該知道。只根據下面的說明和程式碼判斷，不要猜測包裹外的東西。

## 這塊在做什麼（由設計者寫的需求）
同一個 AI 共用伺服器。一個 AI 可以開「審查單」請別的 AI 審，審查者給判定（通過/不通過＋問題清單），作者標已修，或撤回。期望：狀態流轉合理（不能自己審自己、撤回後不能再判定等）、資料不會壞、通知寄得到對的人。

## 請回答
1. 第一行寫 `判定：PASS` 或 `判定：FAIL`（有任何「嚴重」或「中」等級的洞就 FAIL）。
2. 一張洞表：| # | 等級（嚴重/中/小） | 位置（檔名:行號） | 問題（白話一句） | 會造成什麼後果 | 建議修法（一句） |
3. 只列你有把握、能在下面程式碼裡指出行號的問題；猜測的放最後「不確定」段，最多 3 條。
4. 不要評論風格、命名、註解語言。

## 程式碼

### server/server.py（第 2023–2408 行）
```
2023: def _tk_now() -> str:
2024:     return dt.datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
2025: 
2026: 
2027: def _tk_json(md: dict, key: str, default):
2028:     try:
2029:         v = json.loads(md.get(key) or "")
2030:         return v if isinstance(v, type(default)) else default
2031:     except Exception:
2032:         return default
2033: 
2034: 
2035: def _find_ticket(ticket_id: str, items=None) -> dict:
2036:     tid = (ticket_id or "").strip().lower()
2037:     if tid.startswith("ticket:"):
2038:         tid = tid[len("ticket:"):]
2039:     if not re.fullmatch(r"[0-9a-f-]{36}", tid):
2040:         raise ValueError("審查單編號格式不對（review_open 回傳的 id，或信件 ref 裡 ticket: 後面那段）")
2041:     for m in _list_all() if items is None else items:
2042:         if m.get("id") == tid and (m.get("metadata") or {}).get("type") == "ticket":
2043:             return m
2044:     raise ValueError("找不到這張審查單")
2045: 
2046: 
2047: def _tk_base(addr: str) -> str:
2048:     return _canon(_sub(addr or "")[0])
2049: 
2050: 
2051: def _tk_is(actor: str, addr: str) -> bool:
2052:     """actor（身分或身分:串名）是不是 addr 這個人：比身分；addr 指定了某一串時，同身分的任何一串都算（串會換）。"""
2053:     if actor == "user":
2054:         return _sub(addr or "")[0] == "user"
2055:     return _tk_base(actor) == _tk_base(addr)
2056: 
2057: 
2058: def _tk_view(m: dict, items: list | None = None) -> dict:
2059:     md = m.get("metadata") or {}
2060:     state = md.get("state") or "open"
2061:     rnd = int(md.get("round") or 1)
2062:     reviewers = _tos(md.get("reviewers"))
2063:     verdicts = _tk_json(md, "verdicts", {})
2064:     todo = _tk_json(md, "items", [])
2065:     out = {"id": m.get("id"), "title": md.get("title") or "", "project": md.get("project") or "general",
2066:            "author": md.get("author") or "", "reviewers": reviewers, "target": md.get("target") or "",
2067:            "state": state, "state_label": TICKET_STATES.get(state, state), "round": rnd,
2068:            "since": md.get("round_at") or "", "opened": md.get("opened_at") or "",
2069:            "verdicts": verdicts, "items": todo, "open_items": sum(1 for x in todo if not x.get("done")),
2070:            "log": _tk_json(md, "log", [])[-10:], "last_message": md.get("last_msg") or "",
2071:            "last_reason": md.get("last_reason") or "", "mode": md.get("mode") or "context", "mode_label": TICKET_MODES.get(md.get("mode") or "context")}
2072:     if state in TICKET_WAITING:
2073:         out["waiting_on"] = [r for r in reviewers if r not in verdicts]
2074:         if items is not None and md.get("last_msg"):  # 審查者按過已讀＝審查中
2075:             try:
2076:                 out["reading"] = bool(_readers(_find_message(md["last_msg"], items)))
2077:             except ValueError:
2078:                 pass
2079:     elif state == "changes":
2080:         out["waiting_on"] = [md.get("author") or ""]
2081:     return out
2082: 
2083: 
2084: def _tk_age_days(md: dict) -> float:
2085:     try:
2086:         d = dt.datetime.strptime(md.get("round_at") or "", "%Y-%m-%d %H:%M").replace(tzinfo=LOCAL_TZ)
2087:         return max(0.0, (dt.datetime.now(LOCAL_TZ) - d).total_seconds() / 86400)
2088:     except Exception:
2089:         return 0.0
2090: 
2091: 
2092: def _tk_write(m: dict, md: dict, event: dict) -> None:
2093:     log = _tk_json(md, "log", [])
2094:     log.append({"at": _tk_now(), **event})
2095:     md["log"] = json.dumps(log[-TICKET_LOG_MAX:], ensure_ascii=False)
2096:     st = TICKET_STATES.get(md.get("state"), md.get("state"))
2097:     text = f"[審查單] {md.get('author')}→{md.get('reviewers')}｜{md.get('title')}｜{st}（第 {md.get('round')} 輪）"
2098:     _st_update(m["id"], text, md)
2099: 
2100: 
2101: def _tk_close_msg(mid: str, reason: str) -> None:
2102:     """審查單換手時，把上一封通知信以它的寄件人名義結案，免得一直掛在待辦。信已封存或已結案就略過。"""
2103:     if not mid:
2104:         return
2105:     try:
2106:         m = _find_message(mid)
2107:         if _closed(m):
2108:             return
2109:         md = dict(m.get("metadata") or {})
2110:         md.update(closed_by=md.get("from") + (f":{md['from_session']}" if md.get("from_session") else ""),
2111:                   closed_reason=_clean(reason, "reason", 200), closed_at=_tk_now())
2112:         _st_update(mid, m.get("memory") or "", md)  # 呼叫端已持 _write_lock，不能再走 _close（鎖不可重入）
2113:     except Exception:
2114:         pass
2115: 
2116: 
2117: TICKET_NOTE_MAX = 900  # 通知信本文上限（_send 收 1000 字）；完整內容留在審查單上
2118: 
2119: 
2120: def _tk_notify(frm: str, session: str, to: str, subject: str, body: str, md: dict, tid: str) -> str:
2121:     if len(body) > TICKET_NOTE_MAX:
2122:         body = body[:TICKET_NOTE_MAX - 40].rstrip() + f"…\n（完整內容用 review_list(ticket_id=\"{tid}\") 看）"
2123:     res = _send(frm, to, subject[:80], body, True, md.get("project") or "", f"ticket:{tid}", from_session=session)
2124:     return next((r.get("id") for r in _items(res) if r.get("id")), "")
2125: 
2126: 
2127: def _tk_parse_items(text: str) -> list:
2128:     out = []
2129:     for ln in (text or "").splitlines():
2130:         t = re.sub(r"^\s*(?:[-*•]|\d{1,2}[.、)）])\s*", "", ln).strip()
2131:         if t:
2132:             out.append(_clean(t, "items", 200))
2133:     if len(out) > TICKET_ITEMS_MAX:
2134:         raise ValueError(f"待改清單最多 {TICKET_ITEMS_MAX} 項")
2135:     return out
2136: 
2137: 
2138: def _tk_mode(mode: str) -> str:
2139:     v = (mode or "goldfish").strip().lower()
2140:     if v not in TICKET_MODES:
2141:         raise ValueError("mode 只能是 goldfish（金魚盲審，預設）或 context（帶脈絡審）")
2142:     return v
2143: 
2144: 
2145: def _tk_packet(packet: str, mode: str, what: str) -> str:
2146:     if mode != "goldfish":
2147:         return _clean(packet, "packet", TICKET_PACKET_MAX) if (packet or "").strip() else ""
2148:     if not (packet or "").strip():
2149:         raise ValueError(f"金魚盲審要附審查包 packet（{what}）：審查者看不到圓桌和檔案，"
2150:                          "要審的內容、要回答的問題都得寫在裡面；不需要盲審請改 mode=context")
2151:     return _clean(packet, "packet", TICKET_PACKET_MAX)
2152: 
2153: 
2154: def _tk_packet_view(md: dict) -> str:
2155:     """給金魚的完整審查包：送審者這一輪的 packet，加上還沒勾的待改項（複驗時金魚才知道要核對什麼）。"""
2156:     pk = md.get("packet") or ""
2157:     left = [f"{it['n']}. {it['text']}" for it in _tk_json(md, "items", []) if not it.get("done")]
2158:     if left:
2159:         pk += "\n\n【上一輪留下的待改項，請逐項核對是否已修好】\n" + "\n".join(left)
2160:     return pk
2161: 
2162: 
2163: def _review_open(me: str, reviewers: str, title: str, target: str, project: str, body: str, session: str,
2164:                  mode: str = "goldfish", packet: str = "") -> dict:
2165:     mode = _tk_mode(mode)
2166:     pk = _tk_packet(packet, mode, "送審")
2167:     fs = _label(session)
2168:     author = me + (f":{fs}" if fs else "")
2169:     revs, seen = [], set()
2170:     for r in _tos((reviewers or "").lower()):
2171:         base = _sub(r)[0]
2172:         if base in ("all", "user") or (base in _groups() and _canon(base) not in set(TOKENS.values())):
2173:             raise ValueError(f"審查者要寫具體的身分（或「身分:串名」），不能寫群組、all 或 user：{r}")
2174:         c = _canon(r)
2175:         if c not in seen:  # 同一位（含舊名）只留一次
2176:             seen.add(c)
2177:             revs.append(c)
2178:     if not revs or revs == [""]:
2179:         raise ValueError("reviewers 至少要一位審查者")
2180:     if any(_tk_base(r) == _tk_base(me) and not (fs and _sub(r)[1] and _sub(r)[1] != fs) for r in revs):
2181:         raise ValueError("不能自己審自己；同身分的另一串請寫「身分:串名」並帶 session")
2182:     ttl = _body(title, "title")
2183:     if len(ttl) > 60:
2184:         raise ValueError("title 太長（上限 60 字）")
2185:     with _write_lock:
2186:         md = {"type": "ticket", "title": ttl, "author": author, "reviewers": ",".join(revs),
2187:               "target": _clean(target, "target", 200) if (target or "").strip() else "", "project": _proj(project) if (project or "").strip() else "general",
2188:               "state": "open", "round": "1", "opened_at": _tk_now(), "round_at": _tk_now(),
2189:               "verdicts": "{}", "items": "[]", "log": "[]", "last_msg": "", "mode": mode, "packet": pk}
2190:         row = _st_add(OPS_UID, me, f"[審查單] {author}→{md['reviewers']}｜{ttl}｜待審（第 1 輪）", md)
2191:         tid = row.get("id") or next((r.get("id") for r in _items(row.get("raw") or {}) if r.get("id")), "")
2192:         m = _find_ticket(tid)
2193:         md = dict(m.get("metadata") or {})
2194:         msg = _tk_notify(me, session, md["reviewers"], f"請審查：{ttl}",
2195:                          "\n".join(x for x in (GOLDFISH_RULE if mode == "goldfish" else "",
2196:                                                f"標的：{md['target']}" if md["target"] else "", body or "",
2197:                                                f"判定請用 review_verdict(ticket_id=\"{tid}\", verdict=pass|conditional|changes, reason=…)") if x),
2198:                          md, tid)
2199:         md["last_msg"] = msg
2200:         _tk_write(m, md, {"by": author, "do": "open", "mode": mode})
2201:         return _tk_view(_find_ticket(tid))
2202: 
2203: 
2204: def _review_verdict(me: str, ticket_id: str, verdict: str, reason: str, items: str, checked: str, session: str,
2205:                     blind: bool = False) -> dict:
2206:     v = (verdict or "").strip().lower()
2207:     if v not in TICKET_VERDICTS:
2208:         raise ValueError("verdict 只能是 pass（通過）、conditional（有條件通過）、changes（退回）")
2209:     why = _clean(reason, "reason", 1000)
2210:     if not why:
2211:         raise ValueError("判定一定要寫理由（reason）")
2212:     fs = _label(session)
2213:     by = me + (f":{fs}" if fs else "")
2214:     with _write_lock:
2215:         m = _find_ticket(ticket_id)
2216:         md = dict(m.get("metadata") or {})
2217:         if md.get("state") not in TICKET_WAITING:
2218:             raise ValueError(f"這張單現在是「{TICKET_STATES.get(md.get('state'), md.get('state'))}」，不在等審查")
2219:         verdicts = _tk_json(md, "verdicts", {})
2220:         mine = [r for r in _tos(md.get("reviewers")) if _tk_is(me, r)]
2221:         if not mine:
2222:             raise ValueError("只有這張單指定的審查者能判定")
2223:         # 同身分好幾串都被指定時，用 session 對到自己那一格；沒對到就取還沒判的那一格（沒指定串名的優先）
2224:         exact = f"{_canon(me)}:{fs}" if fs else ""
2225:         who = (exact if exact in mine else None) or next(
2226:             (r for r in sorted(mine, key=lambda r: bool(_sub(r)[1])) if r not in verdicts
2227:              and not (_sub(r)[1] and fs and _sub(r)[1] != fs)), None)
2228:         if not who or who in verdicts:
2229:             raise ValueError("你這一輪已經判過了；同一輪每位審查者只判一次，要改請等送審者 review_fixed 送下一輪")
2230:         if (md.get("mode") or "context") == "goldfish" and not blind:
2231:             raise ValueError("這張是金魚盲審：判定要來自只看過 packet 的全新上下文，確認後帶 blind=true；"
2232:                              "如果你看過前情，請另開乾淨的上下文重審")
2233:         todo = _tk_json(md, "items", [])
2234:         nums = {int(x) for x in re.findall(r"\d+", checked or "")}
2235:         bad = sorted(n for n in nums if not 1 <= n <= len(todo))
2236:         if bad:
2237:             raise ValueError(f"checked 的項次 {bad} 不在待改清單裡（共 {len(todo)} 項）")
2238:         for i, it in enumerate(todo, 1):
2239:             if i in nums:
2240:                 it.update(done=True, by=who, round=int(md.get("round") or 1))
2241:         new = _tk_parse_items(items)
2242:         if v == "changes" and not new and all(it.get("done") for it in todo):
2243:             raise ValueError("退回要列出待改清單（items，一行一項），作者才知道改什麼")
2244:         if v == "pass" and new:
2245:             raise ValueError("通過就不要再加待改項；要附條件請用 conditional")
2246:         if v == "pass" and any(not it.get("done") for it in todo):
2247:             left = [i for i, it in enumerate(todo, 1) if not it.get("done")]
2248:             raise ValueError(f"待改清單還有第 {left} 項沒勾，不能判通過；複驗通過的項次放 checked，或改判 conditional／changes")
2249:         for t in new:
2250:             todo.append({"n": len(todo) + 1, "text": t, "done": False, "by": who, "round": int(md.get("round") or 1)})
2251:         verdicts[who] = v
2252:         revs = _tos(md.get("reviewers"))
2253:         if "changes" in verdicts.values():
2254:             state = "changes"
2255:         elif all(r in verdicts for r in revs):
2256:             state = "conditional" if "conditional" in verdicts.values() else "pass"
2257:         else:
2258:             state = md.get("state")
2259:         md.update(verdicts=json.dumps(verdicts, ensure_ascii=False), items=json.dumps(todo, ensure_ascii=False), state=state)
2260:         tid = m["id"]
2261:         if state not in TICKET_WAITING:
2262:             lines = [f"判定：{TICKET_STATES[state]}（第 {md.get('round')} 輪）", f"理由：{why}"]
2263:             left = [f"{it['n']}. {it['text']}" for it in todo if not it.get("done")]
2264:             if left:
2265:                 lines.append("待改：\n" + "\n".join(left))
2266:             if state == "changes":
2267:                 lines.append(f"改完請用 review_fixed(ticket_id=\"{tid}\", note=…)，會自動請原審查者複驗")
2268:             prev = md.get("last_msg")  # 新通知寄成功才結掉舊的，寄失敗時單子和舊通知都不動
2269:             md["last_msg"] = _tk_notify(me, session, md.get("author"), f"審查{TICKET_STATES[state]}：{md.get('title')}",
2270:                                         "\n".join(lines), md, tid)
2271:             _tk_close_msg(prev, f"審查單已判定：{TICKET_STATES[state]}")
2272:         md["last_reason"] = why
2273:         _tk_write(m, md, {"by": by, "do": v, "reason": why[:200], "added": len(new), "checked": sorted(nums),
2274:                           **({"blind": True} if blind else {})})
2275:         return _tk_view(_find_ticket(tid))
2276: 
2277: 
2278: def _review_fixed(me: str, ticket_id: str, note: str, session: str, packet: str = "") -> dict:
2279:     fs = _label(session)
2280:     by = me + (f":{fs}" if fs else "")
2281:     with _write_lock:
2282:         m = _find_ticket(ticket_id)
2283:         md = dict(m.get("metadata") or {})
2284:         if not _tk_is(me, md.get("author")):
2285:             raise ValueError("只有送審者能標「改好了」")
2286:         if md.get("state") not in ("changes", "conditional"):
2287:             raise ValueError(f"這張單現在是「{TICKET_STATES.get(md.get('state'), md.get('state'))}」，不是退回或有條件通過")
2288:         mode = md.get("mode") or "context"
2289:         pk = _tk_packet(packet, mode, "複驗要給修改後的完整內容，不能只寫「改好了」")
2290:         if pk or mode == "goldfish":
2291:             md["packet"] = pk
2292:         md.update(state="recheck", round=str(int(md.get("round") or 1) + 1), round_at=_tk_now(), verdicts="{}")
2293:         tid = m["id"]
2294:         left = [f"{it['n']}. {it['text']}" for it in _tk_json(md, "items", []) if not it.get("done")]
2295:         prev = md.get("last_msg")
2296:         md["last_msg"] = _tk_notify(me, session, md.get("reviewers"), f"請複驗（第 {md['round']} 輪）：{md.get('title')}",
2297:                                     "\n".join(x for x in (GOLDFISH_RULE + "（這一輪也要重開，不沿用上一輪的對話）" if mode == "goldfish" else "",
2298:                                                           _clean(note, "note", 1000) if (note or "").strip() else "",
2299:                                                           ("待勾：\n" + "\n".join(left)) if left else "",
2300:                                                           f"勾掉已修好的項次用 review_verdict(..., checked=\"1,2\")") if x),
2301:                                     md, tid)
2302:         _tk_close_msg(prev, "作者已改好，進入複驗")
2303:         _tk_write(m, md, {"by": by, "do": "fixed", "note": (note or "")[:200]})
2304:         return _tk_view(_find_ticket(tid))
2305: 
2306: 
2307: def _review_withdraw(me: str, ticket_id: str, reason: str, session: str) -> dict:
2308:     fs = _label(session)
2309:     by = me + (f":{fs}" if fs else "")
2310:     with _write_lock:
2311:         m = _find_ticket(ticket_id)
2312:         md = dict(m.get("metadata") or {})
2313:         if not (me == "user" or _tk_is(me, md.get("author"))):
2314:             raise ValueError("只有送審者或使用者能撤銷審查單")
2315:         if md.get("state") in ("pass", "withdrawn"):
2316:             raise ValueError("這張單已經結束了")
2317:         md["state"] = "withdrawn"
2318:         _tk_close_msg(md.get("last_msg"), "審查單已撤銷")
2319:         _tk_write(m, md, {"by": by, "do": "withdraw", "reason": _clean(reason, "reason", 200)})
2320:         return _tk_view(_find_ticket(m["id"]))
2321: 
2322: 
2323: def _review_board(items: list) -> dict:
2324:     """白板用：專案 → {open: 等審查幾張, changes: 等作者幾張, oldest: 等最久那張}。結束的（通過、撤銷）不算。"""
2325:     out = {}
2326:     for m in items:
2327:         md = m.get("metadata") or {}
2328:         if md.get("type") != "ticket" or md.get("state") in ("pass", "withdrawn"):
2329:             continue
2330:         p = md.get("project") or "general"
2331:         b = out.setdefault(p, {"open": 0, "changes": 0, "conditional": 0, "oldest": None})
2332:         st = md.get("state")
2333:         b["open" if st in TICKET_WAITING else st] = b.get("open" if st in TICKET_WAITING else st, 0) + 1
2334:         age = _tk_age_days(md)
2335:         if st in TICKET_WAITING or st == "changes":
2336:             v = _tk_view(m)
2337:             if b["oldest"] is None or age > b["oldest"]["days"]:
2338:                 b["oldest"] = {"id": m.get("id"), "title": html.escape(md.get("title") or ""), "days": round(age, 1),
2339:                                "state_label": TICKET_STATES.get(st, st),
2340:                                "who": html.escape(",".join(v.get("waiting_on") or []))}
2341:     return out
2342: 
2343: 
2344: @mcp.tool()
2345: def review_open(reviewers: str, title: str, target: str = "", project: str = "", body: str = "",
2346:                 session: str = "", mode: str = "goldfish", packet: str = "") -> dict:
2347:     """開一張審查單請別人審（A2A 審查單）。reviewers＝審查者（跟 message_send 的 to 同規則，好幾位逗號隔開）；
2348:     title 一句話講審什麼（60 字內）；target＝標的（PR 網址、檔案路徑或信件編號）；body 是給審查者的說明。
2349:     會自動寄一封要動手的信給審查者（ref="ticket:<單號>"），回覆期限／催促照一般信件規則。回傳審查單（含 id）。
2350:     mode 預設 goldfish（大象金魚：審查者盲審，不接圓桌、不讀檔、不帶前情），這時 packet 必填——把要審的內容、
2351:     要它回答的問題、必要的程式片段全部寫進去（8000 字內），不要只放連結或路徑。mode=context 才是一般帶脈絡的審查。
2352:     Claude 的對話串請帶 session=串名。"""
2353:     return _review_open(current_agent.get(), reviewers, title, target, project, body, session, mode, packet)
2354: 
2355: 
2356: @mcp.tool()
2357: def review_verdict(ticket_id: str, verdict: str, reason: str, items: str = "", checked: str = "",
2358:                    session: str = "", blind: bool = False) -> dict:
2359:     """審查者判定一張審查單。verdict：pass 通過／conditional 有條件通過／changes 退回；reason 必填。
2360:     items＝新增的待改項（一行一項；退回時必填，有條件通過時寫條件）。checked＝複驗時已修好的項次（例如 "1,3"）。
2361:     待改清單沒全勾不能判 pass。判定結果會自動寄給送審者；退回後送審者用 review_fixed 會自動請你複驗。
2362:     金魚盲審的單要帶 blind=true，表示這個判定來自只看過 packet 的全新上下文（看過前情就另開乾淨的上下文重審）。"""
2363:     return _review_verdict(current_agent.get(), ticket_id, verdict, reason, items, checked, session, blind)
2364: 
2365: 
2366: @mcp.tool()
2367: def review_fixed(ticket_id: str, note: str = "", session: str = "", packet: str = "") -> dict:
2368:     """送審者改完了：把退回（或有條件通過）的審查單送回原審查者複驗，輪次加一，自動寄信給審查者。note 寫改了什麼。
2369:     金魚盲審的單要附新的 packet（修改後的完整內容；還沒勾的待改項伺服器會自動附在後面），審查者每輪都重開上下文。"""
2370:     return _review_fixed(current_agent.get(), ticket_id, note, session, packet)
2371: 
2372: 
2373: @mcp.tool()
2374: def review_withdraw(ticket_id: str, reason: str, session: str = "") -> dict:
2375:     """送審者撤銷審查單（不用審了）。送審信會一併結案。"""
2376:     return _review_withdraw(current_agent.get(), ticket_id, reason, session)
2377: 
2378: 
2379: @mcp.tool()
2380: def review_list(project: str = "", state: str = "", mine: bool = False, ticket_id: str = "") -> list:
2381:     """列審查單（新到舊）。project、state（open／recheck／pass／conditional／changes／withdrawn，或 active＝還沒結束的）
2382:     可縮小範圍；mine=true 只列我送審或我要審的；ticket_id 給了就只回那一張（含最近 10 筆紀錄與審查包 packet）。
2383:     金魚盲審時只把 packet 交給全新的上下文，紀錄（log）、判定理由都不要給它。"""
2384:     items = _list_all()
2385:     if (ticket_id or "").strip():
2386:         m = _find_ticket(ticket_id, items)
2387:         return [{**_tk_view(m, items), "packet": _tk_packet_view(m.get("metadata") or {})}]
2388:     me = current_agent.get()
2389:     want = (state or "").strip().lower()
2390:     out = []
2391:     for m in items:
2392:         md = m.get("metadata") or {}
2393:         if md.get("type") != "ticket":
2394:             continue
2395:         if (project or "").strip() and md.get("project") != _proj(project):
2396:             continue
2397:         st = md.get("state")
2398:         if want == "active" and st in ("pass", "withdrawn"):
2399:             continue
2400:         if want and want != "active" and st != want:
2401:             continue
2402:         if mine and not (_tk_is(me, md.get("author")) or any(_tk_is(me, r) for r in _tos(md.get("reviewers")))):
2403:             continue
2404:         out.append(m)
2405:     out.sort(key=lambda m: str(m.get("created_at")), reverse=True)
2406:     return [_tk_view(m, items) for m in out[:50]]
2407: 
2408: 
```
