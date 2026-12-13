# 盲審包裹 K：記憶頁：審核、註腳與頭像

你是「金魚」審查員：你對這個專案一無所知，也不該知道。只根據下面的說明和程式碼判斷，不要猜測包裹外的東西。

## 這塊在做什麼（由設計者寫的需求）
公告欄有個「記憶頁」讓人類瀏覽 AI 共用記憶、替某筆補一行註腳、批次審核（刪除/改類型等操作可復原）、上傳換頭像。期望：批次操作半途失敗能回復、復原不會蓋掉之後的修改、上傳圖片有大小與型別限制、輸出到網頁有跳脫。

## 請回答
1. 第一行寫 `判定：PASS` 或 `判定：FAIL`（有任何「嚴重」或「中」等級的洞就 FAIL）。
2. 一張洞表：| # | 等級（嚴重/中/小） | 位置（檔名:行號） | 問題（白話一句） | 會造成什麼後果 | 建議修法（一句） |
3. 只列你有把握、能在下面程式碼裡指出行號的問題；猜測的放最後「不確定」段，最多 3 條。
4. 不要評論風格、命名、註解語言。

## 程式碼

### server/server.py（第 4242–4744 行）
```
4242: def _memory_html(preview: bool = False, data_only: bool = False, shell: bool = False):
4243:     esc = html.escape
4244:     template = _ui_html("preview" if preview else "stable", "memory.html")
4245:     if preview and template is None:
4246:         raise ValueError("還沒有記憶頁預覽版")
4247:     modern = template is not None
4248:     template = template if modern else MEMORY_TEMPLATE
4249:     feet_ok = modern and 'name="memory-footnotes"' in template  # 頁面版本支援註腳才分開顯示（舊的正式版照舊）
4250:     items = [] if shell else _list_all()
4251:     rows, agents, projects = [], set(), set()
4252:     counts = {t: 0 for t in TYPE_ORDER}
4253:     for m in items:
4254:         md = m.get("metadata") or {}
4255:         t = md.get("type") or "note"
4256:         if t == "ticket":  # 審查單在白板看，不算記憶
4257:             continue
4258:         if t not in TYPE_LABEL:
4259:             t = "note"
4260:         counts[t] += 1
4261:         who = md.get("from") or m.get("agent_id") or "?"
4262:         legacy = who == "codex" and m.get("id") in LEGACY_CODEX_DEVICE
4263:         if legacy:
4264:             who = LEGACY_CODEX_DEVICE[m["id"]]
4265:         old_name = who if _canon(who) != who else ""  # 改名前的舊名（claude）顯示成正式名，同一台機器一個代表
4266:         who = _canon(who)
4267:         proj = md.get("project") or "general"
4268:         if who != "codex":  # 判斷不出是哪一台的舊 codex 不進作者清單，搜尋仍找得到
4269:             agents.add(who)
4270:         projects.add(proj)
4271:         ts = m.get("updated_at") or m.get("created_at")
4272:         try:
4273:             epoch = int(dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp())
4274:         except Exception:
4275:             epoch = 0
4276:         text = TAG_STRIP.sub("", m.get("memory") or "")
4277:         if t == "message" and md.get("subject"):
4278:             body_html = f'<div class="sub">{_rich(md.get("subject"))}</div>'
4279:             if md.get("body"):
4280:                 body_html += f'<div class="bd">{_rich(_breaks(md.get("body")))}</div>'
4281:             text = f'{md.get("subject")} {md.get("body") or ""}'
4282:         elif feet_ok and t in EDIT_TYPES:  # 原文照常，使用者加的註腳排在底下
4283:             main, feet = _foot_split(text)
4284:             body_html = f'<div class="bd">{_rich(_breaks(main))}</div>{_feet_html(feet)}'
4285:         else:
4286:             body_html = f'<div class="bd">{_rich(_breaks(text))}</div>'
4287:         extra = ""
4288:         if t == "message":
4289:             extra = f'<span class="tag">寄給 {esc(_group_label(md.get("to") or "?"))}</span>'
4290:             readers = _readers(m)
4291:             if modern:
4292:                 extra += '<span class="tag ack">' + ("AI已確認：" + esc("、".join(readers)) if readers else "尚無AI確認") + '</span>'
4293:         if t == "claim":
4294:             extra = f'<span class="tag">機器 {esc(md.get("target") or "?")}</span>'
4295:         if t == "status" and md.get("stage"):
4296:             extra = f'<span class="tag">階段 {esc(md.get("stage"))}</span>'
4297:         stamp = ""
4298:         if modern:
4299:             stamp = f'<div class="stamp" style="color:var(--mut);font-size:12.5px;font-variant-numeric:tabular-nums;margin-bottom:2px">{esc(_preview_tw(ts))}</div>'
4300:         avatar, content_open, content_close = "", "", ""
4301:         if modern:
4302:             display_who = "codex（裝置未記錄）" if who == "codex" else who + ("（10/13 舊身分）" if legacy else "") + (f"（舊名 {old_name}）" if old_name else "")
4303:             if t in ("status", "claim") and md.get("updated_by"):
4304:                 display_who += " · 更新者 " + str(md["updated_by"])
4305:             label, hue = _avatar_info(who)
4306:             avatar = f'<div class="avatar" style="background:hsl({hue},55%,38%)" aria-hidden="true">{esc(label)}</div>'
4307:             content_open, content_close = '<div class="content">', '</div>'
4308:         mid_attr = f'data-id="{esc(m.get("id") or "")}" ' if feet_ok and t in EDIT_TYPES else ""
4309:         rows.append(
4310:             f'<article class="mem t-{t}" {mid_attr}data-type="{t}" data-agent="{esc(who)}" data-project="{esc(proj)}" data-ts="{epoch}" '
4311:             f'data-text="{esc((text + " " + proj + " " + who).lower())}">{avatar}{content_open}{stamp}<div class="mh">'
4312:             f'<span class="ty">{TYPE_LABEL[t]}</span><span class="who w-{_who(who)}">{esc(display_who if modern else who)}</span>'
4313:             f'<span class="tag">{esc(proj)}</span>{extra}<span class="when" title="{html.escape(_tw(ts))}">{html.escape(_rel(ts))}</span></div>'
4314:             f'<div class="mt">{body_html}</div>{content_close}</article>')
4315:     display_counts = dict.fromkeys(TYPE_ORDER, "未知") if shell else counts
4316:     chips = "".join(
4317:         f'<button type="button" class="tchip t-{t} on" data-t="{t}">{TYPE_LABEL[t]} <b>{display_counts[t]}</b></button>' for t in TYPE_ORDER)
4318:     ag = "".join(f"<option>{esc(a)}</option>" for a in sorted(agents))
4319:     pj = "".join(f"<option>{esc(p)}</option>" for p in sorted(projects))
4320:     if data_only:
4321:         return {"rows": "".join(rows), "agents": ag, "projects": pj, "counts": counts, "total": len(items)}
4322:     return (template.replace("@@CHIPS@@", chips).replace("@@AGENTS@@", ag).replace("@@PROJECTS@@", pj)
4323:             .replace("@@ROWS@@", "".join(rows)).replace("@@TOTAL@@", "—" if shell else str(len(items))))
4324: 
4325: 
4326: MEMORY_TEMPLATE = """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
4327: <title>圓桌記憶總覽</title><style>
4328: :root{--bg:#f4f5f7;--card:#fff;--tx:#161b26;--mut:#5b6577;--bd:#dde1e8;--ac:#2456d6;
4329: --c-claude:#2456d6;--c-codex:#0f7a4b;--c-hermes:#7a3fc4;--c-user:#b45309;--c-other:#5b6577;
4330: --m-bg:#e8f0ff;--m-bd:#9db8f2;--d-bg:#fff4d6;--d-bd:#e5c25a;--n-bg:#e6f6ec;--n-bd:#8fcfa6;--s-bg:#f1e8fb;--s-bd:#c3a3e6;--c-bg:#ffe9e0;--c-bd:#f0a98a}
4331: @media(prefers-color-scheme:dark){:root{--bg:#0f131a;--card:#171c26;--tx:#e8ebf1;--mut:#a0a9ba;--bd:#2a3342;--ac:#7aa2ff;
4332: --c-claude:#7aa2ff;--c-codex:#4fd39b;--c-hermes:#c39bff;--c-user:#ffb454;--c-other:#a0a9ba;
4333: --m-bg:#16233f;--m-bd:#2f4f94;--d-bg:#33290f;--d-bd:#7a6420;--n-bg:#12301f;--n-bd:#2d6b47;--s-bg:#2a1d3d;--s-bd:#5d3f8a;--c-bg:#3a1f14;--c-bd:#8a4a2e}}
4334: *{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:16px/1.65 system-ui,-apple-system,"Segoe UI","Noto Sans TC","PingFang TC","Microsoft JhengHei",sans-serif}
4335: main{max-width:860px;margin:0 auto;padding:20px 16px 80px}nav{display:flex;gap:6px;margin-bottom:10px}
4336: nav a{padding:6px 16px;border-radius:99px;border:1px solid var(--bd);background:var(--card);color:var(--tx);text-decoration:none;font-size:15px}
4337: nav a.on{background:var(--ac);border-color:var(--ac);color:#fff}h1{font-size:24px;margin:6px 0 2px}.sum{color:var(--mut);font-size:14px}
4338: .bar{display:grid;gap:10px;margin:16px 0;padding:12px;background:var(--card);border:1px solid var(--bd);border-radius:12px;position:sticky;top:env(safe-area-inset-top,0px);z-index:2}
4339: .row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
4340: input,select,button{font:inherit;padding:8px 10px;border-radius:8px;border:1px solid var(--bd);background:var(--bg);color:var(--tx)}
4341: input[type=search]{flex:1;min-width:160px}button{cursor:pointer}
4342: .tchip{border-radius:99px;padding:5px 14px;font-size:14px;opacity:.45}.tchip.on{opacity:1}
4343: .tchip.t-message{background:var(--m-bg);border-color:var(--m-bd)}.tchip.t-decision{background:var(--d-bg);border-color:var(--d-bd)}
4344: .tchip.t-note{background:var(--n-bg);border-color:var(--n-bd)}.tchip.t-status{background:var(--s-bg);border-color:var(--s-bd)}.tchip.t-claim{background:var(--c-bg);border-color:var(--c-bd)}
4345: .mem{border:1px solid var(--bd);border-radius:12px;padding:12px 14px;margin:10px 0}
4346: .t-message.mem{background:var(--m-bg);border-color:var(--m-bd)}.t-decision.mem{background:var(--d-bg);border-color:var(--d-bd)}
4347: .t-note.mem{background:var(--n-bg);border-color:var(--n-bd)}.t-status.mem{background:var(--s-bg);border-color:var(--s-bd)}.t-claim.mem{background:var(--c-bg);border-color:var(--c-bd)}
4348: .mh{display:flex;flex-wrap:wrap;align-items:center;gap:6px}.ty{font-weight:800;font-size:14px;letter-spacing:.08em}
4349: .who{font-size:13px;font-weight:700;padding:1px 9px;border-radius:99px;border:1px solid currentColor}
4350: .w-claude{color:var(--c-claude)}.w-codex{color:var(--c-codex)}.w-hermes{color:var(--c-hermes)}.w-user{color:var(--c-user)}.w-other{color:var(--c-other)}
4351: .tag{font-size:12.5px;color:var(--mut);border:1px solid var(--bd);border-radius:6px;padding:0 8px;background:var(--card)}
4352: .when{margin-left:auto;color:var(--mut);font-size:13px;white-space:nowrap}.mt{margin-top:6px;white-space:pre-wrap;overflow-wrap:anywhere}
4353: [hidden]{display:none!important}:focus-visible{outline:2px solid var(--ac);outline-offset:2px}.cnt{color:var(--mut);font-size:14px}
4354: @media(max-width:480px){.when{margin-left:0}}
4355: .mt a{color:var(--ac);text-decoration:underline;overflow-wrap:anywhere}
4356: code{font:13.5px ui-monospace,Consolas,monospace;background:var(--card);border:1px solid var(--bd);border-radius:5px;padding:0 5px;overflow-wrap:anywhere}
4357: .mt .sub{font-weight:700;font-size:17px;line-height:1.5}.mt .bd{margin-top:8px;line-height:1.85}.mt .sub+.bd{padding-top:8px;border-top:1px dashed var(--bd)}
4358: pre.blk{margin:10px 0 2px;padding:10px 12px;background:var(--card);border:1px solid var(--bd);border-left:4px solid var(--ac);border-radius:8px;overflow-x:auto;white-space:pre}
4359: pre.blk code{border:0;padding:0;background:none;font-size:13.5px}
4360: </style></head><body><main>
4361: <nav><a href="/board">公告欄</a><a href="/board/memory" class="on">記憶總覽</a></nav>
4362: <h1>圓桌記憶總覽</h1><div class="sum">共 @@TOTAL@@ 筆。底色代表類型：藍＝訊息、黃＝決策、綠＝筆記、紫＝進度、橘＝告示牌。</div>
4363: <div class="bar"><div class="row" id="chips">@@CHIPS@@</div>
4364: <div class="row"><input type="search" id="q" placeholder="搜尋關鍵字" aria-label="搜尋關鍵字">
4365: <select id="ag" aria-label="依人名"><option value="">全部人名</option>@@AGENTS@@</select>
4366: <select id="pj" aria-label="依專案"><option value="">全部專案</option>@@PROJECTS@@</select>
4367: <select id="so" aria-label="排序"><option value="desc">時間：新到舊</option><option value="asc">時間：舊到新</option></select>
4368: <button type="button" id="rs">重設</button><span class="cnt" id="cnt"></span></div></div>
4369: <div id="list">@@ROWS@@</div>
4370: </main><script>
4371: const list=document.getElementById('list'),all=[...list.children],q=document.getElementById('q'),ag=document.getElementById('ag'),
4372: pj=document.getElementById('pj'),so=document.getElementById('so'),cnt=document.getElementById('cnt'),chips=[...document.querySelectorAll('.tchip')];
4373: function apply(){const on=new Set(chips.filter(c=>c.classList.contains('on')).map(c=>c.dataset.t)),k=q.value.trim().toLowerCase();let n=0;
4374: all.sort((a,b)=>so.value==='asc'?a.dataset.ts-b.dataset.ts:b.dataset.ts-a.dataset.ts).forEach(e=>{list.appendChild(e);
4375: const ok=on.has(e.dataset.type)&&(!ag.value||e.dataset.agent===ag.value)&&(!pj.value||e.dataset.project===pj.value)&&(!k||e.dataset.text.includes(k));e.hidden=!ok;if(ok)n++});
4376: cnt.textContent='顯示 '+n+' / '+all.length+' 筆'}
4377: chips.forEach(c=>c.onclick=()=>{c.classList.toggle('on');apply()});[q,ag,pj,so].forEach(e=>e.oninput=apply);
4378: document.getElementById('rs').onclick=()=>{q.value='';ag.value='';pj.value='';so.value='desc';chips.forEach(c=>c.classList.add('on'));apply()};apply();
4379: </script></body></html>"""
4380: 
4381: 
4382: """Pending approval: persistent verifier for one board account; no network."""
4383: import hashlib,hmac,json,os,secrets,stat,tempfile,threading
4384: from pathlib import Path
4385: 
4386: class BoardPasswordStore:
4387:     def __init__(self, filename, fallback):
4388:         self.path=Path(filename) if filename else None
4389:         self.fallback=fallback
4390:         self.lock=threading.RLock()
4391: 
4392:     def _record(self):
4393:         if self.path is None:return None
4394:         try:
4395:             st=self.path.lstat()
4396:         except FileNotFoundError:return None
4397:         if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid!=os.geteuid() or st.st_size>8192:
4398:             raise ValueError('credential store unavailable')
4399:         try:
4400:             fd=os.open(self.path,os.O_RDONLY|os.O_NOFOLLOW)
4401:             with os.fdopen(fd,'r',encoding='utf-8') as f:record=json.load(f)
4402:             if set(record)!={'schema','salt','verifier','session_key'} or record['schema']!=1:raise ValueError()
4403:             for key,size in [('salt',16),('verifier',32),('session_key',32)]:
4404:                 if len(record[key])!=size*2 or len(bytes.fromhex(record[key]))!=size:raise ValueError()
4405:             return record
4406:         except Exception:raise ValueError('credential store unavailable') from None
4407: 
4408:     @staticmethod
4409:     def _derive(password,salt):
4410:         return hashlib.scrypt(password.encode(),salt=salt,n=16384,r=8,p=1,dklen=32,maxmem=64*1024*1024)
4411: 
4412:     def verify(self,password):
4413:         if not isinstance(password,str) or len(password.encode())>512:return False
4414:         with self.lock:  # 只在讀檔時持鎖；scrypt 在鎖外算，cookie 檢查不必排在慢的密碼驗證後面
4415:             record=self._record()
4416:         if record is None:return hmac.compare_digest(password.encode(),self.fallback.encode())
4417:         return hmac.compare_digest(self._derive(password,bytes.fromhex(record['salt'])),bytes.fromhex(record['verifier']))
4418: 
4419:     def sign(self,expiry):
4420:         with self.lock:
4421:             record=self._record()
4422:             key=bytes.fromhex(record['session_key']) if record else (self.fallback+'|board-cookie').encode()
4423:             return hmac.new(key,expiry.encode(),hashlib.sha256).hexdigest()
4424: 
4425:     def available(self):
4426:         if self.path is None:return False
4427:         try:
4428:             st=self.path.parent.lstat()
4429:             return stat.S_ISDIR(st.st_mode) and not st.st_mode & 0o077 and st.st_uid==os.geteuid()
4430:         except OSError:return False
4431: 
4432:     def change(self,current,new,confirm):
4433:         with self.lock:
4434:             if not self.available():raise ValueError('credential storage not configured')
4435:             if not self.verify(current):raise ValueError('目前密碼不正確')
4436:             if not isinstance(new,str) or not 12<=len(new.encode())<=128:raise ValueError('新密碼須為12至128個UTF-8位元組')
4437:             if not hmac.compare_digest(new.encode(),confirm.encode()):raise ValueError('兩次新密碼不一致')
4438:             if self.verify(new):raise ValueError('請使用不同的新密碼')
4439:             salt=secrets.token_bytes(16)
4440:             record={'schema':1,'salt':salt.hex(),'verifier':self._derive(new,salt).hex(),'session_key':secrets.token_hex(32)}
4441:             fd,name=tempfile.mkstemp(prefix='.credential-',dir=self.path.parent)
4442:             try:
4443:                 os.fchmod(fd,0o600)
4444:                 with os.fdopen(fd,'w',encoding='utf-8') as f:
4445:                     json.dump(record,f);f.flush();os.fsync(f.fileno())
4446:                 os.replace(name,self.path)
4447:                 dfd=os.open(self.path.parent,os.O_RDONLY|os.O_DIRECTORY)
4448:                 try:os.fsync(dfd)
4449:                 finally:os.close(dfd)
4450:             finally:
4451:                 if os.path.exists(name):os.unlink(name)
4452: 
4453: 
4454: _board_auth = BoardPasswordStore(os.environ.get("BOARD_AUTH_FILE", ""), BOARD_PASSWORD)
4455: 
4456: 
4457: # ---- 記憶審核：公告欄記憶頁的「審核」分頁----
4458: # 記憶整理人上傳清單；使用者按「照做／不要／改成…」，伺服器當場以 user 身分改記憶，短時間內可復原。
4459: # 每份三個檔：<id>.json（清單）、<id>.state.json（每一項目前狀態＋復原步驟）、<id>.log.jsonl（每一次按鍵）。
4460: REVIEW_DIR = os.environ.get("REVIEW_DIR", "/reviews")
4461: REVIEW_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
4462: ITEM_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,32}$")
4463: REVIEW_UNDO_SECONDS = 60  # 頁面只給 5 秒的復原鈕；伺服器多留一點，網路慢也復原得了
4464: REVIEW_FINAL = ("done", "skipped")
4465: _review_lock = threading.Lock()
4466: 
4467: 
4468: def _review_path(rid: str, ext: str) -> str:
4469:     if not REVIEW_ID_RE.match(rid or ""):
4470:         raise ValueError("審核編號格式不對")
4471:     return os.path.join(REVIEW_DIR, rid + ext)
4472: 
4473: 
4474: def _review_read(rid: str, ext: str, default=None):
4475:     try:
4476:         with open(_review_path(rid, ext), encoding="utf-8") as f:
4477:             return json.load(f)
4478:     except FileNotFoundError:
4479:         return default
4480: 
4481: 
4482: def _review_write(rid: str, ext: str, obj) -> None:
4483:     p = _review_path(rid, ext)
4484:     with open(p + ".tmp", "w", encoding="utf-8") as f:
4485:         json.dump(obj, f, ensure_ascii=False)
4486:     os.replace(p + ".tmp", p)
4487: 
4488: 
4489: def _review_log(rid: str, entry: dict) -> None:
4490:     with open(_review_path(rid, ".log.jsonl"), "a", encoding="utf-8") as f:
4491:         f.write(json.dumps({"at": _now_tw(), **entry}, ensure_ascii=False) + "\n")
4492: 
4493: 
4494: def _review_items(data: dict) -> list:
4495:     """要使用者決定的項目 [(分頁, 分組, 項目)]；Codex 回覆分頁、唯讀分組不算。"""
4496:     out = []
4497:     for t in data.get("tabs") or []:
4498:         if t.get("key") == "codex":
4499:             continue
4500:         for g in t.get("groups") or []:
4501:             if not g.get("readonly"):
4502:                 out.extend((t, g, it) for it in g.get("items") or [])
4503:     return out
4504: 
4505: 
4506: def _review_list() -> list:
4507:     out = []
4508:     if not os.path.isdir(REVIEW_DIR):
4509:         return out
4510:     for f in os.listdir(REVIEW_DIR):
4511:         rid = f[:-5]
4512:         if not f.endswith(".json") or f.endswith((".refs.json", ".state.json")) or not REVIEW_ID_RE.match(rid):
4513:             continue
4514:         data = _review_read(rid, ".json", {}) or {}
4515:         state = _review_read(rid, ".state.json", {}) or {}
4516:         n = sum(1 for _, _, it in _review_items(data)
4517:                 if (state.get(it.get("id")) or {}).get("status") is None and not it.get("exists"))  # 經歷區已有的不用選
4518:         out.append({"id": rid, "title": data.get("title") or rid, "created": data.get("created") or "",
4519:                     "open": n, "dry_run": bool(data.get("dry_run")),
4520:                     "stats": data.get("stats") if isinstance(data.get("stats"), dict) else None})  # 記憶整理帶的紅燈訊號，記憶分頁照 stats.red 亮
4521:     out.sort(key=lambda x: x["created"], reverse=True)
4522:     return out
4523: 
4524: 
4525: def _review_get(rid: str) -> dict:
4526:     data = _review_read(rid, ".json")
4527:     if not data:
4528:         raise ValueError("找不到這份審核")
4529:     state = _review_read(rid, ".state.json", {}) or {}
4530:     view = {k: {x: y for x, y in v.items() if x != "undo"} for k, v in state.items()}  # 復原步驟只留在伺服器
4531:     asked = {v["asked"]: k for k, v in view.items() if v.get("asked") and v.get("status") == "waiting"}
4532:     if asked:  # 問過的人用 reply_to 回了，就把回答帶到卡片上
4533:         for m in _list_all():
4534:             md = m.get("metadata") or {}
4535:             if md.get("type") == "message" and md.get("reply_to") in asked:
4536:                 view[asked[md["reply_to"]]].setdefault("replies", []).append({
4537:                     "from": _canon(md.get("from") or m.get("agent_id") or ""), "at": _tw(m.get("created_at")),
4538:                     "text": (md.get("subject") or "") + (f"｜{md['body']}" if md.get("body") else "")})
4539:     names = {a: _review_who(a) for a in {str(x[2].get("needs_to") or "").strip() for x in _review_items(data)} if a}
4540:     names.update({r["from"]: _review_who(r["from"]) for v in view.values() for r in v.get("replies") or []})
4541:     cur = {m.get("id"): m.get("memory") or "" for m in _list_all()}
4542:     feet = {o["id"]: _foot_split(cur[o["id"]])[1] for _, _, it in _review_items(data)
4543:             for o in it.get("originals") or [] if o.get("id") in cur}  # 原文底下現在有哪些註腳（清單做好之後加的也算）
4544:     return {"data": data, "refs": _review_read(rid, ".refs.json"), "state": view, "names": names,
4545:             "feet": feet, "dry_run": bool(data.get("dry_run")),
4546:             "import_target": "experience"}  # 匯入草稿寫到哪裡；舊伺服器沒有這欄（寫 user-profile），頁面就不讓按
4547: 
4548: 
4549: def _review_who(addr: str) -> str:
4550:     """圓桌地址顯示成中文短名：claude-laptop:mem0-deploy → Claude・Mem0 部署（跟公告欄一樣讀路由表）。"""
4551:     base, sub = _sub((addr or "").strip().lower())
4552:     if sub:
4553:         return f"{_group(_canon(base)).capitalize()}・" + str(_session_names().get(sub) or sub).split("（")[0]
4554:     return _group_label(base) if base in _groups() else base
4555: 
4556: 
4557: def _as_user(fn, *args):
4558:     """公告欄上的動作一律算使用者做的（跟留言、結案一樣用 user 身分）。"""
4559:     token = current_agent.set("user")
4560:     try:
4561:         return fn(*args)
4562:     finally:
4563:         current_agent.reset(token)
4564: 
4565: 
4566: def _project_pingpong(project: str, on) -> dict:
4567:     """白板專案卡右鍵切換「乒乓」：只改那個專案 status 記憶的 metadata，內文不動，寫完讀回確認。
4568:     第一次切時把原本的更新時間記進 status_at，白板的「幾分鐘前」和排序就不會因為切開關而變；
4569:     pingpong_flips 記切過幾次，白板的「更新幾次」會扣掉。下次 project_set_status 會留下開關、把 status_at 寫成空字串（Mem0 會合併 metadata，不寫刪不掉）。"""
4570:     p = _proj(project)
4571:     if not isinstance(on, bool):
4572:         raise ValueError("on 要是 true 或 false")
4573:     with _write_lock:
4574:         cur = [m for m in _list_all() if _match(m, project=p, type="status")]
4575:         if not cur:
4576:             raise LookupError(f"專案 {p} 還沒有進度卡")
4577:         m = cur[0]
4578:         text = m.get("memory") or ""
4579:         md = dict(m.get("metadata") or {})
4580:         if not md.get("status_at"):
4581:             md["status_at"] = m.get("updated_at") or m.get("created_at") or ""
4582:         md.update(pingpong="yes" if on else "no", pingpong_by=current_agent.get(), pingpong_at=_now_tw(),
4583:                   pingpong_flips=str(int(md.get("pingpong_flips") or 0) + 1))
4584:         _st_update(m["id"], text, md)
4585:         back = _find_memory(m["id"])
4586:         if _pingpong(back.get("metadata") or {}) is not on or (back.get("memory") or "") != text:
4587:             raise ShownError("寫完讀回對不上，請重新整理再試")
4588:     return {"project": p, "pingpong": on}
4589: 
4590: 
4591: def _project_priority(project: str, priority) -> dict:
4592:     """白板專案卡右鍵設優先序（1 最優先…4，5＝暫停，0＝清除）：寫法跟 _project_pingpong 一樣，只改 metadata、內文不動、
4593:     status_at 留住原本的更新時間、priority_flips 記改過幾次（白板「更新幾次」扣掉）；跟原本一樣就不寫。"""
4594:     p = _proj(project)
4595:     if isinstance(priority, str) and priority.strip().isdigit():
4596:         priority = int(priority.strip())
4597:     if isinstance(priority, bool) or not isinstance(priority, int) or not 0 <= priority <= 5:
4598:         raise ValueError("priority 要是 0～5 的整數（1 最優先，5＝暫停，0＝清除）")
4599:     with _write_lock:
4600:         cur = [m for m in _list_all() if _match(m, project=p, type="status")]
4601:         if not cur:
4602:             raise LookupError(f"專案 {p} 還沒有進度卡")
4603:         m = cur[0]
4604:         md = dict(m.get("metadata") or {})
4605:         if _priority(md) == priority:
4606:             return {"project": p, "priority": priority}
4607:         text = m.get("memory") or ""
4608:         if not md.get("status_at"):
4609:             md["status_at"] = m.get("updated_at") or m.get("created_at") or ""
4610:         md.update(priority=str(priority) if priority else "", priority_by=current_agent.get(), priority_at=_now_tw(),
4611:                   priority_flips=str(int(md.get("priority_flips") or 0) + 1))
4612:         _st_update(m["id"], text, md)
4613:         back = _find_memory(m["id"])
4614:         if _priority(back.get("metadata") or {}) != priority or (back.get("memory") or "") != text:
4615:             raise ShownError("寫完讀回對不上，請重新整理再試")
4616:     return {"project": p, "priority": priority}
4617: 
4618: 
4619: # AI 自訂頭像（公告欄 2.3.0）：{短代號: 附件編號}，存在 UPLOAD_DIR/avatars.json（跟附件同一個掛載目錄，換映像不會掉）。
4620: # 圖片先走 /board/upload 拿附件編號；檔名不合 FILE_ID_RE，/board/files/ 讀不到這個 JSON。
4621: AVATAR_FILE = "avatars.json"
4622: AVATAR_WHO_RE = re.compile(r"^[a-z0-9-]{1,64}$")
4623: AVATAR_MAX = 64
4624: _avatar_lock = threading.Lock()
4625: 
4626: 
4627: def _avatars() -> dict:
4628:     """目前設過的頭像；檔案不在或壞了回 {}（頁面就顯示預設字母）。"""
4629:     try:
4630:         with open(os.path.join(UPLOAD_DIR, AVATAR_FILE), encoding="utf-8") as f:
4631:             d = json.load(f)
4632:     except (OSError, ValueError):
4633:         return {}
4634:     if not isinstance(d, dict):
4635:         return {}
4636:     return {k: v for k, v in sorted(d.items()) if isinstance(k, str) and AVATAR_WHO_RE.match(k)
4637:             and isinstance(v, str) and FILE_ID_RE.match(v)}
4638: 
4639: 
4640: def _set_avatar(who, file) -> dict:
4641:     """設定（file＝附件編號）或換回預設（file 空字串）某個 AI 的頭像；寫完讀回確認，回全部頭像。"""
4642:     who = str(who or "").strip().lower()
4643:     if not AVATAR_WHO_RE.match(who):
4644:         raise ValueError("who 要是頭像代號，就是完整的身分名（小寫英數與 -，64 字內，例如 claude、codex-laptop）")
4645:     fid = str(file or "").strip()
4646:     if fid:
4647:         _file_path(fid)  # 格式要對、圖片要真的在
4648:     with _avatar_lock:
4649:         cur = _avatars()
4650:         if fid:
4651:             cur[who] = fid
4652:         else:
4653:             cur.pop(who, None)
4654:         if len(cur) > AVATAR_MAX:
4655:             raise ValueError(f"頭像最多設 {AVATAR_MAX} 個")
4656:         os.makedirs(UPLOAD_DIR, exist_ok=True)
4657:         path = os.path.join(UPLOAD_DIR, AVATAR_FILE)
4658:         with open(path + ".tmp", "w", encoding="utf-8") as f:
4659:             json.dump(cur, f, ensure_ascii=False, sort_keys=True)
4660:         os.replace(path + ".tmp", path)
4661:         back = _avatars()
4662:     if back.get(who, "") != fid:
4663:         raise ShownError("寫完讀回對不上，請重新整理再試")
4664:     return {"avatars": back}
4665: 
4666: 
4667: def _memory_busy() -> None:
4668:     """有別的 AI 正在整理共用記憶（claim mem0-memory）就先不改。"""
4669:     busy = [m for m in _claims("mem0-memory") if m.get("agent_id") != "user" and _age_hours(m) <= CLAIM_TTL_HOURS]
4670:     if busy:
4671:         raise ValueError(f"{busy[0].get('agent_id')} 正在整理共用記憶，請等它做完再按")
4672: 
4673: 
4674: MEMORY_ID_RE = re.compile(r"^[0-9a-f-]{8,40}$")
4675: _foot_undo = {}  # 復原權杖 → {id, version, old, until}；只放在伺服器記憶體，容器重開就失效
4676: 
4677: 
4678: def _memory_footnote(mid: str, text: str) -> dict:
4679:     """使用者在某筆決策／筆記底下加註腳：原文不動，最後面換行接「YYYY-MM-DD 使用者補充：…」，AI 搜尋讀得到。
4680:     紀錄檔只記哪一筆、何時、成不成功，不記註腳內容。"""
4681:     note = " ".join((text or "").split())
4682:     if not MEMORY_ID_RE.match(mid or ""):
4683:         raise ValueError("記憶代號不對")
4684:     if not note:
4685:         raise ValueError("註腳不能是空的")
4686:     if len(note) > FOOT_ONE_MAX:
4687:         raise ValueError(f"註腳太長（一次最多 {FOOT_ONE_MAX} 字）")
4688:     _memory_busy()
4689:     line = dt.datetime.now(LOCAL_TZ).strftime("%Y-%m-%d") + " 使用者補充：" + note
4690:     try:
4691:         with _write_lock:
4692:             m = _find_memory(mid)
4693:             md = dict(m.get("metadata") or {})
4694:             if md.get("type") not in EDIT_TYPES:
4695:                 raise ValueError("只有決策和筆記可以加註腳")
4696:             old = m.get("memory") or ""
4697:             if sum(len(x) + 1 for x in _foot_split(old)[1]) + len(line) > FOOT_TOTAL_MAX:
4698:                 raise ValueError(f"這筆的註腳加起來超過 {FOOT_TOTAL_MAX} 字了，沒辦法再加")
4699:             new = old.rstrip() + "\n" + line
4700:             archive_id = _archive(m, "memory_revision", "使用者追加補充（公告欄）", "user")
4701:             _st_update(mid, new, dict(md, updated_by="user", revision=int(md.get("revision") or 1) + 1))
4702:             if (_find_memory(mid).get("memory") or "") != new:
4703:                 raise ShownError(f"加完讀回內容不一致；舊版在封存區 {archive_id}")
4704:     except Exception as e:
4705:         _review_log("footnotes", {"act": "add", "id": mid, "ok": False, "err": str(e)[:120]})
4706:         raise
4707:     token = secrets.token_hex(12)
4708:     with _review_lock:
4709:         now = time.time()
4710:         for k in [k for k, v in _foot_undo.items() if v["until"] < now]:
4711:             del _foot_undo[k]
4712:         _foot_undo[token] = {"id": mid, "version": _version(new), "old": {"text": old, "metadata": md},
4713:                              "until": now + REVIEW_UNDO_SECONDS}
4714:     _review_log("footnotes", {"act": "add", "id": mid, "ok": True})
4715:     return {"id": mid, "version": _version(new), "feet": _foot_split(new)[1], "undo_token": token}
4716: 
4717: 
4718: def _memory_footnote_undo(token: str) -> dict:
4719:     """五秒內按了復原：把那筆改回加註腳之前的樣子（之後又被改過就不動）。"""
4720:     with _review_lock:
4721:         u = _foot_undo.pop(token or "", None)
4722:     if not u or u["until"] < time.time():
4723:         raise ValueError("超過可以復原的時間了；要拿掉這條註腳，請跟記憶整理人說")
4724:     try:
4725:         with _write_lock:
4726:             m = _find_memory(u["id"])
4727:             if _version(m.get("memory")) != u["version"]:
4728:                 raise ValueError("這筆之後又被改過，沒有拿掉註腳")
4729:             _st_update(u["id"], u["old"]["text"], u["old"]["metadata"])
4730:     except Exception as e:
4731:         _review_log("footnotes", {"act": "undo", "id": u["id"], "ok": False, "err": str(e)[:120]})
4732:         raise
4733:     _review_log("footnotes", {"act": "undo", "id": u["id"], "ok": True})
4734:     return {"id": u["id"], "version": _version(u["old"]["text"]), "feet": _foot_split(u["old"]["text"])[1]}
4735: 
4736: 
4737: # ---- 經歷區：記憶頁「經歷區」分頁----
4738: # 頁面只拿整理後的內容和分類、敏感度、時間；原句（source_text）和出處（source_refs）不給頁面。
4739: # 補充跟共用記憶的註腳一樣：原文不動，最後面接「YYYY-MM-DD 使用者補充：…」；經歷區的舊版由 experience_update 自己封存。
4740: EXPERIENCE = None  # 檔案最後面載入經歷區工具時設定
4741: EXP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,119}$")
4742: _exp_undo = {}  # 復原權杖 → {id, version, old, until}；只放在伺服器記憶體
4743: 
4744: 
```

### server/server.py（第 4848–5272 行）
```
4848: def _import_record(rid: str, tab: dict, group: dict, item: dict, body: str, own_words: bool) -> dict:
4849:     """匯入審核的一條草稿 → 經歷區一筆。分類、敏感度、時間照清單寫的；沒寫就用分組名稱和「一般」。"""
4850:     sens = str(item.get("sensitivity") or ("敏感" if group.get("sensitive") else "一般"))
4851:     kind = str(item.get("kind") or "")
4852:     sort = str(item.get("sort_date") or "")
4853:     rec = {"record_id": re.sub(r"[^a-z0-9._-]", "-", f"rv-{rid}-{item.get('id')}".lower())[:120],
4854:            "content": body.strip(), "when": str(item.get("when") or "時間不明"),
4855:            "sort_date": sort if re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", sort) else None,
4856:            "category": str(item.get("category") or group.get("label") or "其他"),
4857:            "sensitivity": sens if sens in ("一般", "敏感", "高度敏感") else "敏感",
4858:            # 照草稿寫：草稿是 AI 整理的摘要，還沒核對過原句；使用者自己改寫的才算本人自述
4859:            "confidence": "自述" if own_words else "摘要待核查",
4860:            "record_kind": kind if kind in ("event", "state", "preference", "plan") else "state",
4861:            "source_refs": [{"type": "board-review", "review": rid, "item": str(item.get("id") or ""),
4862:                             "draft": str(tab.get("draft") or tab.get("label") or "")}],
4863:            "import_batch_id": f"board-review-{rid}"[:120]}
4864:     return rec
4865: 
4866: 
4867: def _review_history(mid):
4868:     """Return an ordered native history with distinct event IDs, or None if we cannot verify it."""
4869:     try:
4870:         rows = STORE.history(mid)
4871:         if not isinstance(rows, list):
4872:             return None
4873:         ids = []
4874:         for row in rows:
4875:             event_id = row.get("id")
4876:             if (type(event_id) not in (int, str) or not str(event_id)
4877:                     or row.get("memory_id") != mid):
4878:                 return None
4879:             if row.get("event") == "UPDATE" and not all(isinstance(row.get(k), str) for k in ("old_memory", "new_memory")):
4880:                 return None
4881:             ids.append(str(event_id))
4882:         if len(set(ids)) != len(ids):
4883:             return None
4884:         return rows
4885:     except Exception:
4886:         return None
4887: 
4888: 
4889: def _review_history_anchor(before, step):
4890:     """A single matching event added across the review write identifies the boundary even if its text recurs."""
4891:     if before is None:
4892:         return None
4893:     after = _review_history(step["id"])
4894:     if after is None or len(after) != len(before) + 1:
4895:         return None
4896:     if any(old["id"] != new["id"] for old, new in zip(before, after)):
4897:         return None
4898:     last = after[-1]
4899:     if (last.get("event") != "UPDATE" or last.get("old_memory") != step["old"]["text"]
4900:             or _version(last.get("new_memory")) != step["version"]):
4901:         return None
4902:     return {"id": str(last["id"]), "position": len(before)}
4903: 
4904: 
4905: def _review_revert_warning(step):
4906:     mid = step["id"]
4907:     instruction = f"請把記憶編號 {mid} 交給有權限的維護人，從儲存端原生修改紀錄核對並取回版本。"
4908:     unknown = f"{mid[:8]} 已執行退回，但無法確認途中內文有沒有被改過（狀態不明）。"
4909:     history = _review_history(mid)
4910:     if history is None:
4911:         return unknown + "原生修改紀錄讀不到或缺少事件編號。" + instruction
4912:     anchor = step.get("history_anchor") or {}
4913:     index = anchor.get("position") if isinstance(anchor, dict) else None
4914:     if type(index) is not int or not 0 <= index < len(history):
4915:         return unknown + "缺少這次審核寫入的事件編號。" + instruction
4916:     first = history[index]
4917:     if (str(first["id"]) != anchor.get("id") or first.get("event") != "UPDATE"
4918:             or first.get("old_memory") != step["old"]["text"] or _version(first.get("new_memory")) != step["version"]):
4919:         return unknown + "審核寫入的事件與修改紀錄對不上。" + instruction
4920:     later = history[index + 1:]
4921:     previous = first.get("new_memory")
4922:     for row in later:
4923:         if row.get("event") != "UPDATE" or row.get("old_memory") != previous:
4924:             return unknown + "修改紀錄不連續。" + instruction
4925:         previous = row.get("new_memory")
4926:     if not later or previous != step["old"]["text"]:
4927:         return unknown + "修改紀錄沒有對上最後的退回。" + instruction
4928:     if len(later) > 1:
4929:         if any(row.get("new_memory") == step["old"]["text"] for row in later[:-1]):
4930:             return unknown + "多筆寫入都改回相同原文，無法辨認哪一筆是本次退回。" + instruction
4931:         if any(row.get("old_memory") != row.get("new_memory") for row in later[:-1]):
4932:             return f"{mid[:8]} 退回途中內文被別人改過，對方的版本可能被蓋掉，沒有全部退回。" + instruction
4933:         return unknown + "修改紀錄還有內文相同的寫入，無法辨認是誰動了內文。" + instruction
4934:     if step.get("write_unconfirmed"):
4935:         return unknown + "審核寫入當時沒有收到成功回覆。" + instruction
4936:     return ""
4937: 
4938: 
4939: def _review_revert(steps: list) -> list:
4940:     """把做過的步驟倒著退回；回傳沒退成的原因（空的就是全部退回了）。"""
4941:     errs = []
4942:     for s in reversed(steps):
4943:         try:
4944:             if s["op"] == "update":  # 改回改之前的原文與欄位（舊版也還在封存區）
4945:                 with _write_lock:
4946:                     m = _find_memory(s["id"])
4947:                     if _version(m.get("memory")) != s["version"]:
4948:                         raise ValueError(f"{s['id'][:8]} 之後又被改過，沒有改回")
4949:                     old_md, cur_md = dict(s["old"]["metadata"] or {}), dict(m.get("metadata") or {})
4950:                     if (m.get("memory") or "") == s["old"]["text"] and cur_md == old_md:
4951:                         continue  # 這一步內容沒變、沒真的改寫，不用退
4952:                     ours = ("updated_by", "revision")  # memory_update 自己動的只有這兩欄
4953:                     late = sorted(k for k in set(old_md) | set(cur_md)
4954:                                   if k not in ours and cur_md.get(k) != old_md.get(k))
4955:                     if late or cur_md.get("revision") != int(old_md.get("revision") or 1) + 1:
4956:                         raise ValueError(f"{s['id'][:8]} 改完之後欄位又被改過（{'、'.join(late) or 'revision'}），沒有改回")
4957:                     gone = [k for k in ours if k not in old_md]
4958:                     if getattr(STORE, "name", "") == "mem0":
4959:                         # Mem0 改寫是合併舊欄位：只送這一步動過的兩欄，其他欄位不送，
4960:                         # 比對完到寫進去之間別人改的標籤就不會被蓋回舊值。
4961:                         # 拿不掉鍵，原本沒有的寫空值，讀起來等於沒有。
4962:                         new_md = {k: old_md.get(k) for k in ours}
4963:                     else:  # 其他後端整筆覆寫，要送完整欄位
4964:                         new_md = dict(old_md)
4965:                     _st_update(s["id"], s["old"]["text"], new_md)
4966:                     back = _find_memory(s["id"]).get("metadata") or {}
4967:                     left = [k for k in gone if k in back]
4968:                     if left:
4969:                         errs.append(f"{s['id'][:8]} 已改回原文，但 {'、'.join(left)} 原本沒有這欄，"
4970:                                     "Mem0 拿不掉欄位，留成空值（程式讀起來等於沒有）")
4971:                     later = sorted(k for k in set(old_md) | set(back)
4972:                                    if k not in ours and back.get(k) != old_md.get(k))
4973:                     if later:
4974:                         errs.append(f"{s['id'][:8]} 已改回原文，但退回途中 {'、'.join(later)} 被別人改了，"
4975:                                     "保留對方的新值，沒有全部退回")
4976:                     warning = _review_revert_warning(s)
4977:                     if warning:
4978:                         errs.append(warning)
4979:             elif s["op"] == "delete":
4980:                 memory_restore(s["trash_id"], "記憶審核：使用者按了復原")
4981:             elif s["op"] == "add" and s.get("id"):
4982:                 m = _find_memory(s["id"])
4983:                 memory_delete(s["id"], "記憶審核：使用者按了復原，撤回剛寫進的這筆", _version(m.get("memory")))
4984:             elif s["op"] == "ask" and s.get("id"):
4985:                 _close("user", s["id"], "使用者在記憶審核按了復原")
4986:             elif s["op"] == "exp_add":  # 經歷區沒有刪除；頁面在送出前先給 5 秒反悔，送出後就退不回來
4987:                 raise ValueError(f"經歷區沒有刪除功能，{s.get('id')} 已經寫進去了；要更正請在經歷區分頁用補充")
4988:         except Exception as e:
4989:             if _shown(e):
4990:                 errs.append(str(e)[:200])
4991:             else:  # 儲存層或連線的錯誤原文不給網頁、不寫進狀態，細節進伺服器紀錄
4992:                 print(f"[審核] 復原出錯：{e!r}", flush=True)
4993:                 errs.append("有一步復原時出錯了，請看伺服器紀錄")
4994:     return errs
4995: 
4996: 
4997: def _review_run_ops(rid: str, item: dict, ops: list, reason: str) -> list:
4998:     """照清單的 ops 依序改記憶；任何一步失敗就把前面做過的退回，不做一半。"""
4999:     _memory_busy()
5000:     why = f"記憶審核 {rid}／{item.get('id')}" + (f"：{reason}" if reason else "")
5001:     orig = {o["id"]: o for o in item.get("originals") or [] if o.get("id")}
5002: 
5003:     def full(x):  # ops 可以寫完整 id 或前 8 碼；版本用清單裡那筆原文的 version
5004:         hit = [k for k in orig if x and k.startswith(x)]
5005:         if len(hit) != 1:
5006:             raise ValueError(f"清單裡找不到記憶 {x} 的原文，沒辦法照做")
5007:         return hit[0]
5008: 
5009:     def now_ver(mid, listed):
5010:         """清單做好之後使用者只加了註腳：照現在的版本做，回傳（版本, 現在的註腳行）；其他改動照樣擋下。"""
5011:         base = str(orig[mid].get("text") or "").rstrip()
5012:         cur = _find_memory(mid).get("memory") or ""
5013:         feet = _foot_split(cur)[1]
5014:         if _version(cur) != listed and base and _version(orig[mid].get("text") or "") == listed and cur.startswith(base):
5015:             extra = [x.strip() for x in cur[len(base):].split("\n") if x.strip()]
5016:             if extra and all(FOOT_RE.match(x) for x in extra):
5017:                 return _version(cur), feet
5018:         return listed, feet
5019: 
5020:     merged = next((full(o.get("id")) for o in ops if o.get("op") == "update"), "")  # 合併：刪掉的那幾筆理由寫「已併入」
5021:     plan, carry = [], []  # 先對好每一筆的版本；併掉的那幾筆的註腳，搬到合併後那筆的最後
5022:     for op in ops:
5023:         mid = full(op.get("id")) if op.get("op") in ("update", "delete") else ""
5024:         ver, extra = now_ver(mid, op.get("version") or orig[mid].get("version") or "") if mid else ("", [])
5025:         plan.append((op, mid, ver, extra))
5026:         if op.get("op") == "delete" and merged:
5027:             carry += extra
5028:     def landed_delete(mid, reason):
5029:         """memory_delete 丟了錯：探查寫入是不是已經落地。落地了回封存紀錄的步驟；沒落地回 None；探查不了就說待處理。"""
5030:         try:
5031:             if any(x.get("id") == mid for x in _list_all()):
5032:                 return None  # 原記憶還在，沒刪成
5033:             t = [a for a in _archive_list() if (a.get("metadata") or {}).get("type") == "memory_trash"
5034:                  and (a.get("metadata") or {}).get("memory_id") == mid and not (a.get("metadata") or {}).get("restored_id")
5035:                  and (a.get("metadata") or {}).get("reason") == _clean(reason, "reason", 300)]  # 只認這一步自己刪的，別人刪的不退
5036:         except Exception:
5037:             t = None
5038:         if not t:
5039:             raise ValueError(f"{mid[:8]} 狀態不明，待人工核對（刪除那一步出錯，沒法確認有沒有刪成、回收桶也找不到）")
5040:         t.sort(key=lambda a: (a.get("metadata") or {}).get("at") or "")
5041:         return {"op": "delete", "id": mid, "trash_id": t[-1]["id"]}
5042: 
5043:     def landed_update(mid, cur, ver, content):
5044:         """memory_update 丟了錯：重讀那筆，版本變了、而且內容是這次要寫的，就當已落地，補一個可退回的步驟。"""
5045:         try:
5046:             text = _find_memory(mid).get("memory") or ""
5047:             body = _body(_foot_strip(content), "content")
5048:             if _version(text) == ver or text == (cur.get("memory") or "") or not _foot_split(text)[0].endswith(body):
5049:                 return None
5050:             return {"op": "update", "id": mid, "version": _version(text),
5051:                     "old": {"text": cur.get("memory"), "metadata": cur.get("metadata")}}
5052:         except Exception:
5053:             raise ValueError(f"{mid[:8]} 狀態不明，待人工核對（改寫那一步出錯，沒法確認有沒有改成）") from None
5054: 
5055:     def do_delete(mid, reason, ver):
5056:         try:
5057:             return memory_delete(mid, reason, ver)
5058:         except Exception:
5059:             step = landed_delete(mid, reason)
5060:             if step:
5061:                 done.append(step)
5062:             raise
5063: 
5064:     done = []
5065:     try:
5066:         for op, mid, ver, extra in plan:
5067:             kind = op.get("op")
5068:             if kind == "delete" and merged:
5069:                 r = do_delete(mid, f"{why}：已併入 {merged[:8]}", ver)
5070:                 done.append({"op": "delete", "id": mid, "trash_id": r["trash_id"]})
5071:             elif kind == "update":
5072:                 cur = _find_memory(mid)
5073:                 before = _review_history(mid)
5074:                 carried = _feet_carry.set(tuple(carry))  # 這筆自己的註腳 memory_update 會自動接回
5075:                 try:
5076:                     r = memory_update(mid, op.get("content") or "", ver, why)
5077:                 except Exception:
5078:                     step = landed_update(mid, cur, ver, op.get("content") or "")
5079:                     if step:
5080:                         step["write_unconfirmed"] = True
5081:                         step["history_anchor"] = _review_history_anchor(before, step)
5082:                         done.append(step)
5083:                     raise
5084:                 finally:
5085:                     _feet_carry.reset(carried)
5086:                 step = {"op": "update", "id": mid, "version": r["version"],
5087:                         "old": {"text": cur.get("memory"), "metadata": cur.get("metadata")}}
5088:                 if r.get("changed"):
5089:                     step["history_anchor"] = _review_history_anchor(before, step)
5090:                 done.append(step)
5091:             elif kind == "delete":
5092:                 r = do_delete(mid, why, ver)
5093:                 done.append({"op": "delete", "id": mid, "trash_id": r["trash_id"]})
5094:             elif kind == "add":
5095:                 r = memory_add(op.get("type") or "note", op.get("project") or "general", op.get("content") or "")
5096:                 done.append({"op": "add", "id": next((x.get("id") for x in _items(r["result"]) if x.get("id")), "")})
5097:             else:
5098:                 raise ValueError(f"清單裡有看不懂的步驟 {kind!r}")
5099:     except Exception as e:
5100:         left = _review_revert(done)
5101:         if "已被改過" in str(e):
5102:             msg = "這筆剛被改過，請重新整理再決定"
5103:         elif _shown(e):
5104:             msg = str(e)[:300]
5105:         else:  # 儲存層或程式的錯誤原文不給網頁看，細節進伺服器紀錄
5106:             print(f"[審核] 照做出錯：{type(e).__name__}: {e}", flush=True)
5107:             msg = "照做時出錯了，請看伺服器紀錄"
5108:         raise ValueError(msg + (f"（前面做過的沒有全部退回：{'；'.join(left)}）" if left else "")) from None
5109:     return done
5110: 
5111: 
5112: def _review_steps_text(steps: list) -> str:
5113:     words = {"update": "已改 {id}", "delete": "已刪 {id}（回收桶 {trash}）", "add": "已新增 {id}"}
5114:     return "、".join(words[s["op"]].format(id=s["id"][:8], trash=s.get("trash_id", "")[:8]) for s in steps if s["op"] in words)
5115: 
5116: 
5117: def _review_ops_text(ops: list) -> str:
5118:     words = {"update": "改 {id}", "delete": "刪 {id}", "add": "新增一筆"}
5119:     return "、".join(words.get(o.get("op"), "?").format(id=str(o.get("id") or "")[:8]) for o in ops)
5120: 
5121: 
5122: def _review_decide(rid: str, data: dict, tab: dict, group: dict, item: dict, choice: str, text: str, prev: dict) -> tuple:
5123:     """決定這一按要做什麼；回傳（新狀態, 做過的步驟）。dry_run 的測試清單什麼都不動。"""
5124:     dry, iid, title = bool(data.get("dry_run")), item.get("id"), str(item.get("title") or item.get("text") or "")[:40]
5125:     test = "（測試清單，沒有真的動）" if dry else ""
5126:     if choice == "skip":
5127:         return {"status": "skipped", "note": "沒動"}, []
5128:     if tab.get("key") == "chatgpt":  # 大量匯入的草稿：一條＝經歷區一筆（10/16 寫進 user-profile 變成重複，改寫經歷區）
5129:         if item.get("exists"):
5130:             raise ValueError(f"經歷區已經有了（{item['exists']}），不用再寫")
5131:         rec = _import_record(rid, tab, group, item, text if choice == "change" else str(item.get("text") or ""), choice == "change")
5132:         if not rec["content"]:
5133:             raise ValueError("這一條沒有內容")
5134:         try:
5135:             validate_experience(rec)
5136:         except ValueError as e:
5137:             raise ValueError(_exp_error(e)) from None
5138:         where = f"經歷區「{rec['category']}」（{rec['sensitivity']}）"
5139:         if dry:
5140:             return {"status": "done", "note": test + f"會寫進{where}：" + rec["content"][:60]}, []
5141:         _memory_busy()
5142:         same = next((r["record_id"] for r in _exp_rows() if r["record_id"] != rec["record_id"]
5143:                      and _foot_split(r.get("content") or "")[0].strip() == rec["content"]), "")
5144:         if same:  # 一字不差的已經在經歷區：不再寫一份
5145:             return {"status": "skipped", "note": f"經歷區已經有一樣的（{same}），沒有再寫"}, []
5146:         try:
5147:             out = _as_user(_exp_store().add, rec)
5148:         except (ValueError, KeyError, RuntimeError) as e:
5149:             raise ValueError(_exp_error(e)) from None
5150:         return {"status": "done", "note": f"已寫進{where}，代號 {out['record_id']}"}, [{"op": "exp_add", "id": out["record_id"]}]
5151:     ask_to = (item.get("needs_to") or "").strip()
5152:     if ask_to and prev.get("status") != "waiting":  # 要先問別人：第一次按只發留言
5153:         subj = f"記憶審核 {rid}／{iid}：{title}，你同意嗎？"[:80]
5154:         body = f"建議：{item.get('suggestion') or ''}\n請用 reply_to 回覆這則；使用者看到回答後才會決定要不要照做。"
5155:         mid = "" if dry else next((x.get("id") for x in _items(_send("user", ask_to, subj, body, True, "mem0", "")) if x.get("id")), "")
5156:         return {"status": "waiting", "waiting_on": ask_to, "asked": mid,
5157:                 "note": test + f"已在公告欄問 {_review_who(ask_to)}；對方回了，再按一次「照做」才會真的做"}, [{"op": "ask", "id": mid}]
5158:     ops, reason = list(item.get("ops") or []), ""
5159:     if choice == "change":  # 使用者的字不猜：刪除類當理由、單筆更正當新內容，其他交給記憶整理人
5160:         if ops and all(o.get("op") == "delete" for o in ops):
5161:             reason = text
5162:         elif sum(o.get("op") == "update" for o in ops) == 1:
5163:             ops = [dict(o, content=text) if o.get("op") == "update" else o for o in ops]
5164:         else:
5165:             ops = []
5166:     if not ops or item.get("local"):  # 伺服器做不了（沒寫步驟、要改使用者電腦上的檔案）：交給記憶整理人
5167:         ex = data.get("executor") or {}
5168:         name, to = ex.get("name") or "記憶整理人", (ex.get("to") or "").strip()
5169:         mid = ""
5170:         if to and not dry:
5171:             subj = f"記憶審核 {rid}／{iid} 請照做：{title}"[:80]
5172:             body = ("使用者要改成：" + text if choice == "change" else "使用者選了照做。") + f"\n建議：{item.get('suggestion') or ''}"
5173:             mid = next((x.get("id") for x in _items(_send("user", to, subj, body[:1000], True, "mem0", "")) if x.get("id")), "")
5174:         return {"status": "waiting", "waiting_on": name, "asked": mid, "forwarded": True,
5175:                 "note": test + f"這一項要{name}動手，已經交給它；做完會在這裡標「已完成」"}, [{"op": "ask", "id": mid}]
5176:     if dry:
5177:         return {"status": "done", "note": test + "照做會：" + _review_ops_text(ops)}, []
5178:     steps = _review_run_ops(rid, item, ops, reason)
5179:     return {"status": "done", "note": _review_steps_text(steps)}, steps
5180: 
5181: 
5182: def _review_act(rid: str, iid: str, choice: str, text: str = "") -> dict:
5183:     if choice not in ("do", "skip", "change"):
5184:         raise ValueError("choice 只能是 do／skip／change")
5185:     if not ITEM_ID_RE.match(iid or ""):
5186:         raise ValueError("項目編號格式不對")
5187:     text = (text or "").strip()[:1000]
5188:     if choice == "change" and not text:
5189:         raise ValueError("「改成…」要寫內容")
5190:     with _review_lock:
5191:         data = _review_read(rid, ".json")
5192:         if not data:
5193:             raise ValueError("找不到這份審核")
5194:         hit = [x for x in _review_items(data) if x[2].get("id") == iid]
5195:         if not hit:
5196:             raise ValueError("這份審核沒有這一項，或這一項不用你決定")
5197:         state = _review_read(rid, ".state.json", {}) or {}
5198:         prev = state.get(iid) or {}
5199:         if prev.get("status") in REVIEW_FINAL:
5200:             raise ValueError("這一項已經處理過了；要反悔請到回收桶還原，或用記憶歷史改回")
5201:         if prev.get("forwarded"):
5202:             raise ValueError("這一項已經交給記憶整理人了，等它做完")
5203:         st, steps = _review_decide(rid, data, *hit[0], choice, text, prev)
5204:         token = secrets.token_hex(12)
5205:         prev.pop("undo", None)
5206:         st.update({"choice": choice, "text": text, "at": _now_tw(),
5207:                    "undo": {"token": token, "until": time.time() + REVIEW_UNDO_SECONDS, "steps": steps, "prev": prev}})
5208:         state[iid] = st
5209:         _review_write(rid, ".state.json", state)
5210:         _review_log(rid, {"item": iid, "choice": choice, "text": text, "status": st["status"], "note": st["note"],
5211:                           "steps": steps, "dry_run": bool(data.get("dry_run"))})
5212:     return {"item": iid, "status": st["status"], "note": st["note"], "undo_token": token}
5213: 
5214: 
5215: def _review_undo(rid: str, iid: str, token: str) -> dict:
5216:     with _review_lock:
5217:         state = _review_read(rid, ".state.json", {}) or {}
5218:         st = state.get(iid) or {}
5219:         u = st.get("undo") or {}
5220:         if not u or not hmac.compare_digest(str(token or ""), str(u.get("token") or "")):
5221:             raise ValueError("這一項已經復原過，或復原碼不對；請重新整理")
5222:         if time.time() > float(u.get("until") or 0):
5223:             raise ValueError("已經超過復原時間；刪掉的可到回收桶還原，改過的可用記憶歷史改回")
5224:         errs = _review_revert(u.get("steps") or [])
5225:         if errs:
5226:             st.pop("undo", None)
5227:             st.update({"status": "failed", "note": "復原沒有全部成功：" + "；".join(errs)})
5228:             state[iid] = st
5229:         elif u.get("prev"):
5230:             state[iid] = u["prev"]
5231:         else:
5232:             state.pop(iid, None)
5233:         _review_write(rid, ".state.json", state)
5234:         _review_log(rid, {"item": iid, "undo": True, "errors": errs})
5235:     if errs:
5236:         raise ValueError("復原沒有全部成功：" + "；".join(errs))
5237:     return {"item": iid, "status": (state.get(iid) or {}).get("status") or ""}
5238: 
5239: 
5240: def _review_upload(agent: str, payload: dict) -> dict:
5241:     """記憶整理人／每週排程上傳清單（MCP 權杖，只收 claude-*）。同一個 id 再傳會換掉清單，已經按過的狀態保留；
5242:     results 可以把記憶整理人做完的項目標成完成（交給它做的那些）。"""
5243:     review = payload.get("review") if isinstance(payload, dict) else None
5244:     if not isinstance(review, dict) or not isinstance(review.get("tabs"), list):
5245:         raise ValueError("review 要是清單的 JSON（data/<id>.json 的內容）")
5246:     rid = str(review.get("id") or "")
5247:     _review_path(rid, ".json")
5248:     ids = [str(it.get("id") or "") for t in review["tabs"] for g in t.get("groups") or [] for it in g.get("items") or []]
5249:     bad = [i for i in ids if not ITEM_ID_RE.match(i)]
5250:     if bad or len(ids) != len(set(ids)):
5251:         raise ValueError("項目 id 要用英數字、同一份不能重複：" + "、".join((bad or [i for i in ids if ids.count(i) > 1])[:5]))
5252:     review.update({"uploaded_by": agent, "uploaded_at": _now_tw(), "dry_run": bool(payload.get("dry_run"))})
5253:     os.makedirs(REVIEW_DIR, exist_ok=True)
5254:     with _review_lock:
5255:         _review_write(rid, ".json", review)
5256:         if payload.get("refs") is not None:
5257:             _review_write(rid, ".refs.json", payload["refs"])
5258:         state = _review_read(rid, ".state.json", {}) or {}
5259:         marked = 0
5260:         for k, v in (payload.get("results") or {}).items():
5261:             if k in ids and isinstance(v, dict) and v.get("status") in ("done", "skipped", "waiting", "failed") \
5262:                     and (state.get(k) or {}).get("status") not in REVIEW_FINAL:
5263:                 state[k] = {"status": v["status"], "note": str(v.get("note") or "")[:500], "at": _now_tw(), "by": agent}
5264:                 marked += 1
5265:         _review_write(rid, ".state.json", state)
5266:         _review_log(rid, {"upload": agent, "items": len(ids), "results": marked, "dry_run": review["dry_run"]})
5267:     return {"id": rid, "items": len(ids), "results": marked, "dry_run": review["dry_run"]}
5268: 
5269: COOKIE = "rt_board"
5270: COOKIE_DAYS = 30
5271: 
5272: 
```
