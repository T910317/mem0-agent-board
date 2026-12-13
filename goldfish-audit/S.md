# 盲審包裹 S：額度追蹤

你是「金魚」審查員：你對這個專案一無所知，也不該知道。只根據下面的說明和程式碼判斷，不要猜測包裹外的東西。

## 這塊在做什麼（由設計者寫的需求）
各家 AI 的使用額度（用了幾成、何時重置）由外部收集程式定時回報，伺服器存起來並預測會不會在重置前用完，給額度網頁看。期望：回報欄位驗證、預測不會除以零或時區錯、資料庫不會無限長。

## 請回答
1. 第一行寫 `判定：PASS` 或 `判定：FAIL`（有任何「嚴重」或「中」等級的洞就 FAIL）。
2. 一張洞表：| # | 等級（嚴重/中/小） | 位置（檔名:行號） | 問題（白話一句） | 會造成什麼後果 | 建議修法（一句） |
3. 只列你有把握、能在下面程式碼裡指出行號的問題；猜測的放最後「不確定」段，最多 3 條。
4. 不要評論風格、命名、註解語言。

## 程式碼

### server/usage.py（第 1–998 行）
```
1: """額度頁（/board/usage）的資料來源。
2: 
3: 電腦上的收集程式（公開版不附；自己寫一支定時用 usage_report 工具送快照即可）和讀到 get_usage 的 Claude 串，用 MCP 工具 usage_report
4: 送快照進來，存 sqlite（MONITOR_DIR/usage.db，跟監控的 metrics.db 分開，互不影響）。
5: view() 產出額度頁要的 JSON：每家最新額度、消費速度（近 6／24 小時、本期平均）、照速度會不會在重置前用完、近 14 天每日 token、從快照反推的重置紀錄。
6: 2026-10-28 加：各家 hook 的連線健康（hook：最後一次 ping 的時間與名字）、近 15 分鐘用掉的 token（tok15，含近 24 小時歷史）。
7: 只帶 hook／tok15、沒帶 windows 和 daily 的回報算「輕量回報」：不改 meta.ts（頁面「多久前更新」）和 source，舊額度照留。
8: 2026-10-28 加：收集程式送的 model_totals（各模型每月、累計、每天 token），存在 meta 表 provider="__models__" 那一列的 info，
9: 不改資料庫結構；view() 原樣（整理過）輸出成頂層 model_totals。
10: 2026-10-28 加「請立刻收」旗標：公告欄額度頁按「更新」→ refresh_request() 設旗標（60 秒限一次、每小時最多 30 次）；
11: 電腦上的收集程式每分鐘用 MCP 工具 usage_refresh_poll → refresh_poll() 讀旗標、讀到就清掉，再整包收一次，
12: 送來的報告帶 "refresh": {"requested_at": ...}，put() 記完成時間。狀態存在另一張 flags 表（不放 meta，
13: 回滾到舊版程式時舊的 view() 不會把它當成一家提供商列出來）；view() 輸出成頂層 refresh。
14: 2026-10-28 加「Codex 用量門檻」設定：額度頁滑桿 → POST /board/api/usage/settings → settings_set()；
15: 存在 flags 表 name="settings"（重開容器還在；不放 meta，理由同上）。view() 和 put() 的回傳都多一個 settings，
16: 收集程式把 put() 回傳的 settings 寫進本機快取，給 usage_brief_hook.py 照著提醒。沒設定過就回預設值（60／30／15）。
17: 2026-10-28 加「每小時 token」：收集程式在每家的報告上多帶 hourly（[[小時起點, token 數], ...] 或 [{"hour":..., "total":...}]），
18: 存在新的 hourly 表（PRIMARY KEY (provider, hour)，同一小時重送就覆蓋）；表用 CREATE TABLE IF NOT EXISTS 在舊資料庫上自動補，不動既有的表。
19: put() 順手刪 60 天前的；view() 每家多一欄 hourly，只輸出最近 14 天、由舊到新。沒帶 hourly 的報告不動舊的每小時資料。
20: 報告格式見 monitor-page/額度頁-設計草稿-20261025.md。
21: """
22: import datetime as dt
23: import json
24: import os
25: import re
26: import sqlite3
27: import threading
28: import time
29: 
30: DIR = os.environ.get("MONITOR_DIR", "/metrics")
31: KEEP_DAYS = 60          # 額度快照留多久
32: DAILY_DAYS = 14         # 頁面畫幾天的每日 token
33: HOURLY_KEEP_DAYS = 60   # 每小時 token 留多久（put() 時順手刪更舊的）
34: HOURLY_VIEW_DAYS = 14   # view() 輸出最近幾天的每小時 token
35: HOURLY_MAX_PUT = 60 * 24  # 單次報告每家最多收幾筆每小時資料（多的截掉）
36: STALE_HOURS = 3         # 額度多久沒更新就標「舊資料」
37: RESETS_SHOWN = 40       # 頁面列幾筆重置紀錄（快照留 KEEP_DAYS 天，最多反推到那麼久以前）；每週和 5 小時各自最多這麼多筆
38: RESET_SAME = 600        # 兩次推算出的重置時間差不到這麼多秒，算同一次重置
39: PROBE_FRESH = 1800      # Codex：VM819 探針這麼多秒內回報成功過，就只信探針的額度 %，電腦端送的不收
40: PSU_DETAIL = frozenset(("in", "out", "eff", "temp", "fan", "v12", "a12", "v5", "a5", "v33", "a33")
41:                         + tuple(f"{c}12_{n}" for c in "va" for n in range(1, 6)))  # 電源細節認得的欄位
42: TOK15_KEEP = 24 * 3600  # 近 15 分 token 的歷史留多久（存在 meta.info 的 tok15_hist，不另開表）
43: TOK15_STEP = 300        # 歷史最多每 5 分鐘一筆
44: ORDER = ("claude", "codex", "agy", "lmstudio")
45: 
46: _SCHEMA = (
47:     "CREATE TABLE IF NOT EXISTS quota (ts REAL, provider TEXT, wkey TEXT, used REAL, resets_at REAL, minutes INTEGER)",
48:     "CREATE INDEX IF NOT EXISTS quota_pk ON quota (provider, wkey, ts)",
49:     "CREATE TABLE IF NOT EXISTS daily (day TEXT, provider TEXT, input INTEGER, output INTEGER, cache_read INTEGER,"
50:     " total INTEGER, requests INTEGER, PRIMARY KEY (day, provider))",
51:     "CREATE TABLE IF NOT EXISTS meta (provider TEXT PRIMARY KEY, info TEXT, ts REAL, source TEXT)",
52:     "CREATE TABLE IF NOT EXISTS flags (name TEXT PRIMARY KEY, info TEXT, ts REAL)",
53:     "CREATE TABLE IF NOT EXISTS hourly (provider TEXT, hour INTEGER, total REAL, PRIMARY KEY (provider, hour))",
54: )
55: _ID = re.compile(r"^[a-z0-9_-]{1,24}$")
56: MT_ROW = "__models__"   # meta 表裡存 model_totals 的那一列（不是提供商，view 不列成卡片）
57: MT_MODELS = 80          # 最多幾個模型
58: MT_DAYS = 800           # 每天的資料最多留幾天（從新的往回）
59: MT_MONTHS = 120
60: MT_PROVS = ("claude", "codex", "agy", "local", "other")
61: RR_ROW = "_radar"       # meta 表裡存 reset_radar（各站預測的 24 小時重置機率）的那一列，view 不列成卡片
62: RR_PROVS = 8            # 最多幾家
63: RR_SOURCES = 6          # 每家最多幾個站
64: _RRKEY = re.compile(r"^[a-z0-9]{1,24}$")
65: RF_NAME = "refresh"     # flags 表裡「請立刻收」那一列
66: RF_GAP = 60             # 兩次請求至少隔幾秒
67: RF_HOUR_MAX = 30        # 每小時最多幾次
68: RF_TTL = 3600           # 請求放多久沒人來收就作廢（電腦關機時按的，不要隔天才收）
69: ST_NAME = "settings"    # flags 表裡「用量門檻」那一列（Codex 門檻＋Antigravity 兩池保底，整組一份）
70: ST_DEFAULT = {"radar_avg_threshold": 60, "normal_floor": 30, "radar_floor": 15,
71:               "agy_gemini_floor": 0, "agy_claude_gpt_floor": 0,
72:               "claude_burn_hours": 6, "claude_burn_ceiling": 97}  # 舊資料庫沒有 agy 兩鍵 → 用這裡的 0（等於加滑桿前的行為）；11/11 加 Claude 兩鍵：重置前 6 小時開始燒、燒到 97% 停
73: ST_RANGE = {"radar_avg_threshold": (0, 100, "提早重置機率門檻"), "normal_floor": (0, 100, "Codex 平常保底"),
74:             "radar_floor": (0, 100, "提早重置時放寬的保底"),
75:             "agy_gemini_floor": (0, 100, "Antigravity Gemini 池保底"),
76:             "agy_claude_gpt_floor": (0, 100, "Antigravity Claude 和 GPT 池保底"),
77:             "claude_burn_hours": (0, 48, "Claude 重置前幾小時開始燒（0＝不自動燒）"),
78:             "claude_burn_ceiling": (50, 100, "Claude 每週燒到幾 % 停")}  # 頁面可改的鍵（白名單）；radar_floor 10/28 起開放（使用者要自訂放寬的額度）
79: ST_UNIT = {"claude_burn_hours": " 小時"}  # 沒列的鍵都是 %
80: ST_STEP = 1             # 一格 1%
81: ST_MIN_MAX = 20         # 每分鐘最多改幾次
82: _MONTH = re.compile(r"^\d{4}-\d{2}$")
83: _DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
84: _lock = threading.Lock()
85: _db = None
86: 
87: 
88: def _conn(path=None):
89:     global _db
90:     if path:  # 測試用：換一個檔
91:         _db = None
92:     if _db is None:
93:         p = path or os.path.join(DIR, "usage.db")
94:         os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
95:         c = sqlite3.connect(p, timeout=10, check_same_thread=False)
96:         c.execute("PRAGMA journal_mode=WAL")
97:         for s in _SCHEMA:
98:             c.execute(s)
99:         c.commit()
100:         _db = c
101:     return _db
102: 
103: 
104: def _txt(v, n=60) -> str:
105:     return str(v if v is not None else "").strip()[:n]
106: 
107: 
108: def _num(v, lo=0.0, hi=None):
109:     try:
110:         x = float(v)
111:     except (TypeError, ValueError):
112:         return None
113:     if x != x:  # NaN
114:         return None
115:     x = max(lo, x)
116:     return min(hi, x) if hi is not None else x
117: 
118: 
119: def _ts(v):
120:     """resets_at 收 ISO 字串或 epoch 秒。"""
121:     if isinstance(v, (int, float)) and not isinstance(v, bool):
122:         x = float(v)
123:         # 只收合理的 epoch 秒（約 2001～2286 年）；毫秒時間戳、inf、nan 一律當沒帶，免得存進庫後 _iso 每次出錯
124:         return x if 1e9 <= x <= 1e10 else None
125:     s = _txt(v, 40)
126:     if not s:
127:         return None
128:     try:
129:         t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
130:     except ValueError:
131:         return None
132:     if t.tzinfo is None:
133:         t = t.replace(tzinfo=dt.timezone.utc)
134:     x = t.timestamp()
135:     # ISO 也一樣只收合理範圍：Antigravity 池子閒置時送 1970-01-01（＝沒有重置時間）
136:     return x if 1e9 <= x <= 1e10 else None
137: 
138: 
139: def _iso(ts):
140:     if ts is None:
141:         return None
142:     try:
143:         return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
144:     except (OverflowError, OSError, ValueError, TypeError):  # 庫裡已有壞時間戳也不讓頁面出錯
145:         return None
146: 
147: 
148: def _when(v, now):
149:     """回報裡的時間（epoch 秒或 ISO）；沒帶、讀不懂或比伺服器時間晚 5 分鐘以上，就用伺服器時間。"""
150:     t = _ts(v) if v is not None else None
151:     return now if t is None or t != t or t > now + 300 or t <= 0 else t
152: 
153: 
154: def _hook(info: dict, h, now: float) -> None:
155:     """hook ping：{"name": "Claude Code Stop hook", "ts": 秒}；也收只寫名字的字串。存最後一次的時間與名字。"""
156:     if h is None:
157:         return
158:     if isinstance(h, str):
159:         h = {"name": h}
160:     if not isinstance(h, dict):
161:         return
162:     t = _when(h.get("ts"), now)
163:     if t >= (info.get("hook_ts") or 0):  # 晚到的舊 ping 不蓋掉新的
164:         info["hook_ts"] = t
165:         info["hook_name"] = _txt(h.get("name"), 60) or info.get("hook_name") or "hook"
166: 
167: 
168: M5_KEEP = 2 * 86400      # 每 5 分鐘 token（m5）只收這麼久以內的格子（收集程式本來就只送 24 小時）
169: M5_MAX = 600             # 單次報告每家最多收幾格
170: CRED_CHANGES = 20        # credits.changes 最多留幾筆
171: MACHINES_MAX = 8         # 每家最多記幾台機器的 Codex 版本
172: HOOK_MS_KEEP = 30        # 每台掛勾最近幾次的耗時（毫秒）
173: 
174: 
175: def _m5_rows(items, now: float):
176:     """m5：[[UTC 時間, token], ...]（也收 {"t"/"hour": 時間, "total"/"tokens": n}）。時間 floor 到 5 分鐘、回 [[ISO, 整數 token]] 由舊到新；
177:     時間讀不懂、比現在晚 5 分鐘以上、早過 M5_KEEP，或數字不是 ≥0 的有限數字的格子跳過；同一格後面的蓋前面的。不是陣列回 None（當沒說，沿用上次）。"""
178:     if not isinstance(items, (list, tuple)):
179:         return None
180:     out = {}
181:     for it in items[:M5_MAX]:
182:         if isinstance(it, dict):
183:             t, n = it.get("t", it.get("hour")), it.get("total", it.get("tokens"))
184:         elif isinstance(it, (list, tuple)) and len(it) >= 2:
185:             t, n = it[0], it[1]
186:         else:
187:             continue
188:         if isinstance(n, bool) or n is None or isinstance(n, (list, dict)) or isinstance(t, bool) or t is None:
189:             continue
190:         n = _num(n, -1.0, 1e15)
191:         ts = _ts(t)
192:         if n is None or n < 0 or ts is None or ts != ts or ts <= 0 or ts > now + 300 or ts < now - M5_KEEP:
193:             continue
194:         out[int(ts // 300 * 300)] = int(n)
195:     return [[_iso(k), out[k]] for k in sorted(out)]
196: 
197: 
198: def _bool_or_none(v):
199:     return v if isinstance(v, bool) else None
200: 
201: 
202: def _credits(c):
203:     """credits：{balance, has_credits, unlimited, seen_at, changes:[{at, from, to}]}。數字夾範圍、字串截長度、changes 留最後 CRED_CHANGES 筆。
204:     不是物件回 None（當沒說，沿用上次）。"""
205:     if not isinstance(c, dict):
206:         return None
207:     ch = []
208:     for x in (c.get("changes") if isinstance(c.get("changes"), list) else [])[-CRED_CHANGES:]:
209:         if isinstance(x, dict):
210:             ch.append({"at": _txt(x.get("at"), 40) or None, "from": _num(x.get("from"), -1e12, 1e12), "to": _num(x.get("to"), -1e12, 1e12)})
211:     return {"balance": _num(c.get("balance"), -1e12, 1e12), "has_credits": _bool_or_none(c.get("has_credits")),
212:             "unlimited": _bool_or_none(c.get("unlimited")), "seen_at": _txt(c.get("seen_at"), 40) or None, "changes": ch}
213: 
214: 
215: def _machine_key(pid: str, agent: str):
216:     """Codex 是哪一台：誰送的（codex-laptop／codex-max／codex-mini，帶 :串名 的去掉串名）優先，其次提供商 id 本身以 codex 開頭；都不是回 None。"""
217:     a = _txt(agent, 40).split(":")[0].lower()
218:     for k in (a, pid):
219:         if k.startswith("codex") and re.match(r"^[a-z0-9_-]{1,24}$", k):
220:             return k
221:     return None
222: 
223: 
224: def _hook_extra(info: dict, p: dict, pid: str, agent: str, now: float) -> None:
225:     """hook 回報的新欄位：error → hook_error＋hook_error_ts；普通心跳不清除中斷紀錄。
226:     version → 這台 Codex 的 codex_version，掛勾最後回報時間 hook_last_seen 用伺服器時間（Codex 的 hook ping 都算，沒帶 version 就沿用舊版本）。"""
227:     h = p.get("hook")
228:     if not isinstance(h, dict):
229:         return
230:     err = _txt(h.get("error"), 60)
231:     event_ts = _when(h.get("ts"), now)
232:     if err and event_ts >= (info.get("hook_error_ts") or 0):
233:         info["hook_error"] = err
234:         info["hook_error_ts"] = event_ts
235:         sid = h.get("session_id")
236:         info["hook_error_session"] = sid if isinstance(sid, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", sid) else ""
237:     key = _machine_key(pid, agent)
238:     if key:
239:         ms = info.get("machines") if isinstance(info.get("machines"), dict) else {}
240:         if key in ms or len(ms) < MACHINES_MAX:
241:             old = ms.get(key) if isinstance(ms.get(key), dict) else {}
242:             runs = [x for x in (old.get("ms") or []) if isinstance(x, int) and not isinstance(x, bool)][-HOOK_MS_KEEP:]
243:             v = h.get("ms")  # 掛勾這次自己跑了幾毫秒（0.2.3 起帶）；不是 0～1 小時內的數字就當沒說
244:             if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and 0 <= v <= 3_600_000:
245:                 runs = (runs + [int(round(v))])[-HOOK_MS_KEEP:]
246:             ms[key] = {"version": _txt(h.get("version"), 40) or old.get("version"), "seen_ts": now, "ms": runs}
247:         info["machines"] = ms
248: 
249: 
250: def _tok15(info: dict, t15, now: float) -> None:
251:     """近 15 分 token：{"tokens": 1490000, "ts": 秒, "minutes": 15}。存最新一筆，歷史留 24 小時、最多每 5 分鐘一筆。"""
252:     if not isinstance(t15, dict):
253:         return
254:     tok = _num(t15.get("tokens"), 0.0, 1e12)
255:     if tok is None:
256:         return
257:     t = _when(t15.get("ts"), now)
258:     mins = int(_num(t15.get("minutes"), 1.0, 1440.0) or 15)
259:     old = info.get("tok15") or {}
260:     if t >= (old.get("ts") or 0):
261:         info["tok15"] = {"tokens": int(tok), "ts": t, "minutes": mins}
262:     hist = [x for x in (info.get("tok15_hist") or []) if isinstance(x, list) and len(x) == 2 and x[0] >= now - TOK15_KEEP]
263:     if t >= now - TOK15_KEEP and all(abs(t - x[0]) >= TOK15_STEP for x in hist):
264:         hist.append([t, int(tok)])
265:         hist.sort(key=lambda x: x[0])
266:     info["tok15_hist"] = hist[-(TOK15_KEEP // TOK15_STEP + 12):]
267: 
268: 
269: def _hourly_rows(items, now: float) -> dict:
270:     """整理一家的每小時 token：每項 [時間, total] 或 {"hour": 時間, "total": n}；時間（ISO 字串或 epoch 秒）floor 到整點 UTC，
271:     回 {整點 epoch 秒: token 數}。時間讀不懂、比現在晚 1 小時以上、早過保留期限，或數字不是 ≥0 的有限數字，那一筆跳過；
272:     只看前 HOURLY_MAX_PUT 項；同一小時重複出現以後面的為準。"""
273:     out = {}
274:     if not isinstance(items, (list, tuple)):
275:         return out
276:     for it in items[:HOURLY_MAX_PUT]:
277:         if isinstance(it, dict):
278:             t, n = it.get("hour"), it.get("total")
279:         elif isinstance(it, (list, tuple)) and len(it) >= 2:
280:             t, n = it[0], it[1]
281:         else:
282:             continue
283:         if isinstance(n, bool) or isinstance(n, (list, dict)) or n is None:
284:             continue
285:         try:
286:             n = float(n)
287:         except (TypeError, ValueError):
288:             continue
289:         if n != n or n < 0 or n > 1e15:  # NaN、負數、不合理的大數
290:             continue
291:         ts = _ts(t) if t is not None and not isinstance(t, bool) else None
292:         if ts is None or ts != ts or ts <= 0 or ts > now + 3600 or ts < now - HOURLY_KEEP_DAYS * 86400:
293:             continue
294:         out[int(ts // 3600 * 3600)] = n
295:     return out
296: 
297: 
298: def _mname(v) -> str:
299:     """模型名稱照原文，只去掉控制字元、限 80 字。"""
300:     s = "".join(ch for ch in str(v if v is not None else "") if ch >= " " and ch != "\x7f").strip()[:80]
301:     return s
302: 
303: 
304: def _mtvals(v) -> dict:
305:     if not isinstance(v, dict):
306:         return None
307:     out = {k: int(_num(v.get(k), 0.0, 1e15) or 0) for k in ("in", "out", "cache", "requests")}
308:     out["total"] = out["in"] + out["out"] + out["cache"]
309:     return out
310: 
311: 
312: def _model_totals(mt) -> dict:
313:     """整理收集程式的 model_totals：名稱、日期格式不對的丟掉，數字限範圍；合計一律重算（輸入＋輸出＋快取讀取）。"""
314:     if not isinstance(mt, dict):
315:         raise ValueError("model_totals 要是物件")
316:     def models(d):
317:         out = {}
318:         if isinstance(d, dict):
319:             for k, v in list(d.items())[:MT_MODELS]:
320:                 n, x = _mname(k), _mtvals(v)
321:                 if n and x is not None:
322:                     out[n] = x
323:         return out
324:     months = {}
325:     for k, v in sorted((mt.get("months") or {}).items() if isinstance(mt.get("months"), dict) else [])[-MT_MONTHS:]:
326:         if _MONTH.match(_txt(k, 7)) and len(str(k)) == 7:
327:             months[k] = models(v)
328:     days = {}
329:     for k, v in sorted((mt.get("days") or {}).items() if isinstance(mt.get("days"), dict) else [])[-MT_DAYS:]:
330:         if _DAY.match(str(k)) and isinstance(v, dict):
331:             row = {}
332:             for m, n in list(v.items())[:MT_MODELS]:
333:                 m, n = _mname(m), _num(n, 0.0, 1e15)
334:                 if m and n is not None:
335:                     row[m] = int(n)
336:             days[k] = row
337:     provs = {}
338:     if isinstance(mt.get("providers"), dict):
339:         for k, v in list(mt["providers"].items())[:MT_MODELS * 2]:
340:             n, pv = _mname(k), _txt(v, 12)
341:             if n:
342:                 provs[n] = pv if pv in MT_PROVS else "other"
343:     ls = mt.get("longest_session")
344:     longest = None
345:     if isinstance(ls, dict) and _num(ls.get("seconds"), 0.0, 1e10) is not None:
346:         longest = {"seconds": int(_num(ls.get("seconds"), 0.0, 1e10)), "provider": _txt(ls.get("provider"), 12),
347:                    "model": _mname(ls.get("model")), "start": _iso(_ts(ls.get("start"))), "end": _iso(_ts(ls.get("end")))}
348:     since = _txt(mt.get("since"), 10)
349:     return {"as_of": _iso(_ts(mt.get("as_of"))), "complete": mt.get("complete") is not False,
350:             "since": since if _DAY.match(since) else None, "providers": provs, "months": months,
351:             "all_time": models(mt.get("all_time")), "days": days, "longest_session": longest}
352: 
353: 
354: def _prob(v):
355:     x = _num(v, 0.0, 100.0)
356:     return None if x is None else round(x, 1)
357: 
358: 
359: def _url(v):
360:     s = _txt(v, 300)
361:     return s if re.match(r"^https?://[^\s\"'<>]+$", s, re.I) else None
362: 
363: 
364: def _reset_radar(rr) -> dict:
365:     """整理 reset_radar：{"codex": {"prob24": 0–100, "sources": [{name, url, prob24, detail, as_of}], "as_of": ...}}。
366:     鍵只收英數（轉小寫）、機率夾在 0–100、每家最多 6 站、字串截長度、網址只收 http/https；壞掉的那家丟掉。"""
367:     if not isinstance(rr, dict):
368:         raise ValueError("reset_radar 要是物件")
369:     out = {}
370:     for k, v in list(rr.items())[:RR_PROVS]:
371:         key = _txt(k, 24).lower()
372:         if not _RRKEY.match(key) or not isinstance(v, dict):
373:             continue
374:         srcs = []
375:         for s in (v.get("sources") if isinstance(v.get("sources"), list) else [])[:RR_SOURCES]:
376:             if not isinstance(s, dict):
377:                 continue
378:             name = _txt(s.get("name"), 60)
379:             if not name:
380:                 continue
381:             srcs.append({"name": name, "url": _url(s.get("url")), "prob24": _prob(s.get("prob24")),
382:                          "detail": _txt(s.get("detail"), 160), "as_of": _iso(_ts(s.get("as_of")))})
383:         prob = _prob(v.get("prob24"))
384:         if prob is None and not srcs:
385:             continue
386:         out[key] = {"prob24": prob, "sources": srcs, "as_of": _iso(_ts(v.get("as_of")))}
387:     return out
388: 
389: 
390: # ---------------------------------------------------------------- 撞限（備援監控 0.1.0，2026-10-30）
391: _LIMIT_KIND = ("five_hour", "seven_day", "model_weekly", "unknown", "none")
392: 
393: 
394: def _limit(x, now: float):
395:     """收集電腦撞限偵測（limit_probe.py）送的 limit：只收固定幾個欄位，字串截長度、時間轉 epoch；
396:     ts 沒帶、讀不懂或比伺服器時間晚 5 分鐘以上就用伺服器時間。不是物件回 None。"""
397:     if not isinstance(x, dict):
398:         return None
399:     kind = _txt(x.get("kind"), 20)
400:     scope = re.sub(r"[^a-z0-9_]", "", _txt(x.get("scope"), 24).lower())
401:     return {"ts": _when(x.get("ts"), now), "kind": kind if kind in _LIMIT_KIND else "unknown", "scope": scope or None,
402:             "resets_at": _ts(x.get("resets_at")), "status": _txt(x.get("status"), 20),
403:             "overage_status": _txt(x.get("overage_status"), 20), "overage_in_use": x.get("overage_in_use") is True,
404:             "error": _txt(x.get("error"), 40), "source": _txt(x.get("source"), 20)}
405: 
406: 
407: def _limit_out(x):
408:     if not isinstance(x, dict):
409:         return None
410:     return dict(x, ts=_iso(x.get("ts")), resets_at=_iso(x.get("resets_at")))
411: 
412: 
413: def _probe_out(x):
414:     if not isinstance(x, dict):
415:         return None
416:     return dict(x, ts=_iso(x.get("ts")))
417: 
418: 
419: def _claude_status(res: dict, now: float) -> dict:
420:     """額度頁頂端要顯示的 Claude 狀態（正常／撞限／超額／收集電腦離線…），判斷寫在 claude_status.py。
421:     PC_HOST 是收集電腦的名字或位址（預設 off＝不 ping）；名字向 PC_DNS 查（沒設就用系統的 DNS，
422:     DHCP 會登記名字），所以收集電腦換 IP 也找得到；PC_PING_FILE 是主機 cron 寫的 ping 結果檔（可不設）。
423:     判斷程式不在或出錯，只回「判斷不出來」，不影響額度頁其他資料。"""
424:     try:
425:         import claude_status as cs
426:         ping = cs.cached_ping(os.environ.get("PC_HOST", "off"),
427:                               ping_file=os.environ.get("PC_PING_FILE") or os.path.join(DIR, "pc_ping.json"), now=now,
428:                               dns_server=os.environ.get("PC_DNS", "") or None)
429:         st = cs.judge(cs.from_view(res, now, ping))
430:         if hasattr(cs, "last_ping_target") and isinstance(st.get("evidence"), dict):
431:             st["evidence"]["pc_target"] = cs.last_ping_target()
432:         return st
433:     except Exception as e:  # noqa: BLE001
434:         return {"state": "unknown", "label": "判斷不出來", "level": "off", "detail": "狀態判斷程式出錯：" + type(e).__name__,
435:                 "secondary": [], "version": None}
436: 
437: 
438: def put(report: dict, agent: str = "", now: float = None) -> dict:
439:     """收一份報告。格式不對的欄位丟掉、其他照收；回傳收了幾家、幾個額度、幾天。
440:     處理到一半出錯就 rollback，不讓半套寫入被下一次別的操作一起 commit。"""
441:     try:
442:         return _put(report, agent, now)
443:     except BaseException:
444:         with _lock:
445:             try:
446:                 _conn().rollback()
447:             except Exception:  # noqa: BLE001
448:                 pass
449:         raise
450: 
451: 
452: def _put(report: dict, agent: str = "", now: float = None) -> dict:
453:     if not isinstance(report, dict):
454:         raise ValueError("report 要是物件")
455:     provs = report.get("providers")
456:     has_mt = "model_totals" in report
457:     has_rr = "reset_radar" in report
458:     if (has_mt or has_rr) and provs is None:
459:         provs = []
460:     if not isinstance(provs, list) or (not provs and not has_mt and not has_rr):
461:         raise ValueError("report.providers 要是非空陣列")
462:     if len(provs) > 12:
463:         raise ValueError("一次最多 12 家")
464:     now = time.time() if now is None else now
465:     source = _txt(report.get("source"), 24) or "?"
466:     probe = source.startswith("vm819-probe")
467:     got = {"providers": 0, "windows": 0, "days": 0, "skipped": []}
468:     mt = _model_totals(report["model_totals"]) if has_mt else None
469:     rr = _reset_radar(report["reset_radar"]) if has_rr else None
470:     with _lock:
471:         c = _conn()
472:         if mt is not None:
473:             c.execute("INSERT OR REPLACE INTO meta VALUES (?, ?, ?, ?)",
474:                       (MT_ROW, json.dumps(mt, ensure_ascii=False), now, f"{source}／{_txt(agent, 40)}"))
475:             got["models"] = len(mt["all_time"])
476:         if rr:  # 逐家合併：這次有帶的那家整筆換新，沒帶的那家沿用上次
477:             row = c.execute("SELECT info FROM meta WHERE provider = ?", (RR_ROW,)).fetchone()
478:             try:
479:                 old = json.loads(row[0]) if row else {}
480:             except ValueError:
481:                 old = {}
482:             old = old if isinstance(old, dict) else {}
483:             for k, v in rr.items():
484:                 old[k] = dict(v, received=_iso(now))
485:             c.execute("INSERT OR REPLACE INTO meta VALUES (?, ?, ?, ?)",
486:                       (RR_ROW, json.dumps(old, ensure_ascii=False), now, f"{source}／{_txt(agent, 40)}"))
487:         if has_rr:
488:             got["reset_radar"] = sorted(rr)
489:         for p in provs:
490:             pid = _txt((p or {}).get("id"), 24) if isinstance(p, dict) else ""
491:             if not _ID.match(pid) or pid in (MT_ROW, RR_ROW):
492:                 got["skipped"].append(pid or "?")
493:                 continue
494:             row = c.execute("SELECT info, ts, source FROM meta WHERE provider = ?", (pid,)).fetchone()
495:             info = json.loads(row[0]) if row else {}
496:             # 輕量回報（只有 hook ping／近 15 分 token）：不動「多久前更新」的時間和來源
497:             light = ("hook" in p or "tok15" in p) and not p.get("windows") and not p.get("daily")
498:             if probe:  # 伺服器端的額度探針（2026-10-30）：額度照收，但不算收集電腦的心跳，也不改「多久前更新」
499:                 light = True
500:                 pr = p.get("probe") if isinstance(p.get("probe"), dict) else {}
501:                 info["probe"] = {"ts": now, "ok": pr.get("ok") is True or (pr.get("ok") is None and bool(p.get("windows"))),
502:                                  "error": _txt(pr.get("error"), 40), "version": _txt(pr.get("version"), 12)}
503:             elif p.get("windows"):
504:                 info["quota_pc_ts"] = now  # 收集電腦這邊（statusline、get_usage、收集排程）最後一次送額度百分比
505:             if pid in ("claude", "codex"):  # 只有這兩家有自己的 hook；其他家帶 hook 不收（10/29 Antigravity 被誤判久未回報）
506:                 _hook(info, p.get("hook"), now)
507:             _tok15(info, p.get("tok15"), now)
508:             _hook_extra(info, p, pid, agent, now)
509:             if pid == "claude" and "limit" in p:  # 撞限偵測：最後一次撞限（哪個窗、幾點恢復、有沒有在用超額）
510:                 lim = _limit(p.get("limit"), now)
511:                 if lim and lim["ts"] >= ((info.get("limit") or {}).get("ts") or 0):
512:                     info["limit"] = lim
513:             if "m5" in p:  # 沒帶或格式不對就沿用上次
514:                 m5 = _m5_rows(p.get("m5"), now)
515:                 if m5 is not None:
516:                     info["m5"] = m5
517:                     got["m5"] = got.get("m5", 0) + len(m5)
518:             if "credits" in p:
519:                 cr = _credits(p.get("credits"))
520:                 if cr is not None:
521:                     info["credits"] = cr
522:                     got["credits"] = got.get("credits", 0) + 1
523:             for k, n in (("name", 40), ("plan", 24), ("billing", 60), ("note", 120)):
524:                 if k in p and p[k] is not None:  # 沒帶的欄位沿用上次（Claude 串只送額度，不蓋掉收集程式寫的名稱）
525:                     info[k] = _txt(p[k], n)
526:             if "online" in p:
527:                 info["online"] = p["online"] if isinstance(p["online"], bool) else None
528:                 if "power_state" not in p:  # 沒帶開關機狀態的來源回報連線時，清掉舊的，不留過期的「關機」
529:                     info.pop("power_state", None)
530:             if "power_state" in p:  # 本地機器開關機（電源收集程式看本機與 BMC 判斷）：on／off／offline，其他值當沒說
531:                 ps = p["power_state"]
532:                 info["power_state"] = ps if ps in ("on", "off", "offline") else None
533:             if isinstance(p.get("power"), dict):  # 本地模型的電費（估算）：度數、元
534:                 pw = {k: _num(p["power"].get(k), 0.0, 1e6) for k in ("kwh_today", "kwh_7d", "ntd_today", "ntd_7d")}
535:                 pw["estimated"] = p["power"].get("estimated") is not False
536:                 # 有實測電源（PSU）的機器多帶即時瓦數、效率、溫度、量測時間；沒帶就不存（Max/Mini 不受影響）
537:                 src = p["power"]
538:                 # 11/18：主機本機每秒讀時多帶近 1 分鐘最高、最低瓦數與讀取次數（watts_in 這時是 1 分鐘平均）
539:                 for k, lo, hi in (("watts_in", 0.0, 1e5), ("watts_out", 0.0, 1e5), ("temp_c", -50.0, 200.0),
540:                                   ("max_in", 0.0, 1e5), ("min_in", 0.0, 1e5), ("samples", 0.0, 1e4)):
541:                     if k in src:
542:                         pw[k] = _num(src.get(k), lo, hi)
543:                 if "efficiency" in src:
544:                     e = _num(src.get("efficiency"), 0.0, 100.0)
545:                     pw["efficiency"] = None if e is None else (round(e * 100, 1) if e <= 1 else e)
546:                 if "at" in src:
547:                     pw["at"] = _iso(_ts(src.get("at")))
548:                 # 11/18：主機本機每秒讀時多帶近 1 分鐘各路讀數 {欄位: [平均, 最低, 最高]}；只收認得的欄位名
549:                 det = src.get("detail")
550:                 if isinstance(det, dict):
551:                     d = {}
552:                     for k, v in det.items():
553:                         if k in PSU_DETAIL and isinstance(v, (list, tuple)) and len(v) == 3:
554:                             t = [_num(x, -1e5, 1e5) for x in v]
555:                             if None not in t:
556:                                 d[k] = t
557:                     if d:
558:                         pw["detail"] = d
559:                 info["power"] = pw
560:             labels = info.get("labels") or {}
561:             pv = info.get("probe") or {}
562:             if pid == "codex" and not probe and p.get("windows") and pv.get("ok") and now - (pv.get("ts") or 0) < PROBE_FRESH:
563:                 # 2026-11-11：電腦端的 status.json 常是舊一期的數字，跟探針輪流寫會讓 % 來回跳、重置被重複判；
564:                 # 探針 30 分鐘內好好的就只信探針，電腦端這次的額度 % 不收（其他欄位照收）
565:                 got["skipped"].append("codex.windows:probe_fresh")
566:                 p = dict(p, windows=[])
567:             for w in (p.get("windows") or [])[:6]:
568:                 if not isinstance(w, dict):
569:                     continue
570:                 key, used = _txt(w.get("key"), 24), _num(w.get("used"), 0.0, 100.0)
571:                 if not _ID.match(key) or used is None:
572:                     continue
573:                 labels[key] = _txt(w.get("label"), 40) or labels.get(key) or key
574:                 c.execute("INSERT INTO quota VALUES (?, ?, ?, ?, ?, ?)",
575:                           (now, pid, key, used, _ts(w.get("resets_at")), int(_num(w.get("minutes")) or 0)))
576:                 got["windows"] += 1
577:             info["labels"] = labels
578:             for d in (p.get("daily") or [])[:31]:
579:                 if not isinstance(d, dict) or not _DAY.match(_txt(d.get("day"), 10)):
580:                     continue
581:                 vals = [int(_num(d.get(k)) or 0) for k in ("input", "output", "cache_read", "total", "requests")]
582:                 c.execute("INSERT OR REPLACE INTO daily VALUES (?, ?, ?, ?, ?, ?, ?)", (d["day"][:10], pid, *vals))
583:                 got["days"] += 1
584:             if "hourly" in p:  # 每小時 token：同一小時重送就覆蓋；沒帶 hourly 的報告完全不碰這張表
585:                 hrs = _hourly_rows(p.get("hourly"), now)
586:                 for h, n in hrs.items():
587:                     c.execute("INSERT OR REPLACE INTO hourly VALUES (?, ?, ?)", (pid, h, n))
588:                 got["hourly"] = got.get("hourly", 0) + len(hrs)
589:             if light:  # 沿用上次的時間與來源；第一次就只收到 ping 時時間留空（頁面當「還沒有資料」）
590:                 mts, msrc = (row[1], row[2]) if row else (None, f"{source}／{_txt(agent, 40)}")
591:             else:
592:                 mts, msrc = now, f"{source}／{_txt(agent, 40)}"
593:             c.execute("INSERT OR REPLACE INTO meta VALUES (?, ?, ?, ?)",
594:                       (pid, json.dumps(info, ensure_ascii=False), mts, msrc))
595:             got["providers"] += 1
596:             if "hook" in p:
597:                 got["hooks"] = got.get("hooks", 0) + 1
598:             if "tok15" in p:
599:                 got["tok15"] = got.get("tok15", 0) + 1
600:         if isinstance(report.get("refresh"), dict):  # 收集程式是被「請立刻收」叫起來的：記完成時間
601:             rf = _rf_get(c)
602:             rf["done_ts"] = now
603:             rf["done_req"] = _ts(report["refresh"].get("requested_at"))
604:             _rf_put(c, rf, now)
605:             got["refresh"] = True
606:         c.execute("DELETE FROM quota WHERE ts < ?", (now - KEEP_DAYS * 86400,))
607:         c.execute("DELETE FROM hourly WHERE hour < ?", (now - HOURLY_KEEP_DAYS * 86400,))
608:         c.commit()
609:         got["settings"] = _st_view(_st_get(c))  # 收集程式把它存進本機快取，給額度摘要提醒照著用
610:         try:  # 2026-11-17：順手回 Claude 各窗最新讀數，電腦端寫進本機快取給「額度過線先寫斷點」提醒用；出錯不影響收資料
611:             got["claude_windows"] = _claude_brief(c)
612:         except Exception:  # noqa: BLE001
613:             pass
614:     return got
615: 
616: 
617: def _claude_brief(c) -> list:
618:     """Claude 每個窗最後一筆讀數的精簡版：key、label、used、resets_at（ISO）、minutes、as_of（epoch 秒，這筆是幾時讀到的）。
619:     不管多舊都回，新不新由電腦端照 as_of 判斷。"""
620:     row = c.execute("SELECT info FROM meta WHERE provider = 'claude'").fetchone()
621:     labels = (json.loads(row[0]).get("labels") or {}) if row else {}
622:     out = []
623:     for key, label in list(labels.items())[:8]:
624:         r = c.execute("SELECT ts, used, resets_at, minutes FROM quota WHERE provider = 'claude' AND wkey = ? "
625:                       "ORDER BY ts DESC LIMIT 1", (key,)).fetchone()
626:         if r:
627:             out.append({"key": key, "label": label, "used": r[1], "resets_at": _iso(r[2]), "minutes": r[3],
628:                         "as_of": round(r[0])})
629:     return out
630: 
631: 
632: # ---------------------------------------------------------------- 「請立刻收」旗標
633: def _rf_get(c) -> dict:
634:     row = c.execute("SELECT info FROM flags WHERE name = ?", (RF_NAME,)).fetchone()
635:     try:
636:         info = json.loads(row[0]) if row else {}
637:     except ValueError:
638:         info = {}
639:     return info if isinstance(info, dict) else {}
640: 
641: 
642: def _rf_put(c, info: dict, now: float) -> None:
643:     c.execute("INSERT OR REPLACE INTO flags VALUES (?, ?, ?)", (RF_NAME, json.dumps(info, ensure_ascii=False), now))
644: 
645: 
646: def _rf_hist(info: dict, now: float) -> list:
647:     return sorted(t for t in (info.get("hist") or []) if isinstance(t, (int, float)) and now - 3600 < t <= now + 300)
648: 
649: 
650: def _rf_next(hist: list, now: float) -> float:
651:     """下次可以按的時間：上一次＋60 秒；一小時內已滿 30 次就等最舊那次滿一小時。"""
652:     nxt = now
653:     if hist:
654:         nxt = max(nxt, hist[-1] + RF_GAP)
655:     if len(hist) >= RF_HOUR_MAX:
656:         nxt = max(nxt, hist[-RF_HOUR_MAX] + 3600)
657:     return nxt
658: 
659: 
660: def _rf_pending(info: dict, now: float) -> bool:
661:     t = info.get("req_ts")
662:     return isinstance(t, (int, float)) and now - t <= RF_TTL
663: 
664: 
665: def refresh_request(who: str = "user", now: float = None) -> dict:
666:     """額度頁按「更新」：設旗標。被限次時 ok=false，附下次可以按的時間（next_allowed_at、retry_after 秒）。"""
667:     now = time.time() if now is None else now
668:     with _lock:
669:         c = _conn()
670:         info = _rf_get(c)
671:         hist = _rf_hist(info, now)
672:         nxt = _rf_next(hist, now)
673:         if nxt > now:
674:             wait = max(1, int(-(-(nxt - now) // 1)))
675:             why = (f"一小時內最多按 {RF_HOUR_MAX} 次" if len(hist) >= RF_HOUR_MAX and nxt > hist[-1] + RF_GAP
676:                    else f"兩次之間要隔 {RF_GAP} 秒")
677:             pend = _rf_pending(info, now)
678:             return {"ok": False, "error": f"{why}，{wait} 秒後可以再按", "retry_after": wait,
679:                     "next_allowed_at": _iso(nxt), "pending": pend,
680:                     "requested_at": _iso(info.get("req_ts")) if pend else None}
681:         hist.append(now)
682:         info["hist"] = hist[-RF_HOUR_MAX:]
683:         if not _rf_pending(info, now):  # 已經在等的就沿用原本的請求時間（合併成一次）
684:             info["req_ts"] = now
685:         info["req_by"] = _txt(who, 40) or "user"
686:         _rf_put(c, info, now)
687:         c.commit()
688:         return {"ok": True, "requested_at": _iso(info["req_ts"]), "next_allowed_at": _iso(_rf_next(info["hist"], now)),
689:                 "pending": True}
690: 
691: 
692: def refresh_poll(agent: str = "", now: float = None) -> dict:
693:     """電腦端查旗標：有請求就回 pending=true 和請求時間，並清掉旗標（讀一次就沒了）；超過 RF_TTL 的請求當作廢。"""
694:     now = time.time() if now is None else now
695:     with _lock:
696:         c = _conn()
697:         info = _rf_get(c)
698:         req = info.get("req_ts")
699:         info["poll_ts"] = now
700:         info["poll_by"] = _txt(agent, 40)
701:         out = {"pending": False}
702:         if isinstance(req, (int, float)):
703:             info["req_ts"] = None
704:             if now - req <= RF_TTL:
705:                 info["taken_ts"] = now
706:                 info["taken_req"] = req
707:                 out = {"pending": True, "requested_at": _iso(req)}
708:             else:
709:                 out = {"pending": False, "expired": _iso(req)}
710:         _rf_put(c, info, now)
711:         c.commit()
712:         return out
713: 
714: 
715: def _rf_view(c, now: float) -> dict:
716:     """給頁面：有沒有在等、下次可以按的時間、電腦端最後一次來查、拿走、收完的時間。"""
717:     info = _rf_get(c)
718:     pend = _rf_pending(info, now)
719:     return {"pending": pend, "requested_at": _iso(info.get("req_ts")) if pend else None,
720:             "next_allowed_at": _iso(_rf_next(_rf_hist(info, now), now)),
721:             "last_poll_at": _iso(info.get("poll_ts")), "taken_at": _iso(info.get("taken_ts")),
722:             "done_at": _iso(info.get("done_ts")), "gap_seconds": RF_GAP, "hour_max": RF_HOUR_MAX}
723: 
724: 
725: # ---------------------------------------------------------------- 用量門檻（額度頁滑桿：Codex 兩個、Antigravity 兩池各一個）
726: def _st_get(c) -> dict:
727:     row = c.execute("SELECT info FROM flags WHERE name = ?", (ST_NAME,)).fetchone()
728:     try:
729:         info = json.loads(row[0]) if row else {}
730:     except ValueError:
731:         info = {}
732:     return info if isinstance(info, dict) else {}
733: 
734: 
735: def _st_put(c, info: dict, now: float) -> None:
736:     c.execute("INSERT OR REPLACE INTO flags VALUES (?, ?, ?)", (ST_NAME, json.dumps(info, ensure_ascii=False), now))
737:     c.commit()
738: 
739: 
740: def _st_view(info: dict) -> dict:
741:     """給頁面和 AI：所有門檻（沒設定過、舊資料庫缺鍵或存壞了就用預設）、最後誰在什麼時候改的（整組共用一份）。
742:     radar_floor（放寬時的保底）預設 15，10/28 起頁面可調。"""
743:     out = dict(ST_DEFAULT)
744:     for k, (lo, hi, _) in ST_RANGE.items():
745:         v = info.get(k)
746:         if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi and v % ST_STEP == 0:
747:             out[k] = v
748:     ts = info.get("updated_ts")
749:     out["updated_at"] = _iso(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else None
750:     out["updated_by"] = (_txt(info.get("updated_by"), 40) or None) if out["updated_at"] else None
751:     if info.get("codex_manual_reset"):
752:         out["codex_manual_reset"] = _iso(_ts(info["codex_manual_reset"]))
753:     return out
754: 
755: 
756: def _st_int(v):
757:     """只收整數（JSON 的 60 或 60.0）；布林、字串、帶小數的都不算。"""
758:     if isinstance(v, bool):
759:         return None
760:     if isinstance(v, int):
761:         return v
762:     if isinstance(v, float) and v == v and v.is_integer():
763:         return int(v)
764:     return None
765: 
766: 
767: def settings_get() -> dict:
768:     with _lock:
769:         return _st_view(_st_get(_conn()))
770: 
771: 
772: def settings_set(data, who: str = "user", now: float = None) -> dict:
773:     """額度頁拉滑桿或打數字：存 ST_RANGE 裡的鍵（radar_avg_threshold、normal_floor、radar_floor、agy_gemini_floor、
774:     agy_claude_gpt_floor 都是 0–100 的整數；33.0 這種沒小數的浮點數當 33 收），可以只帶一個或幾個，沒帶的沿用目前的值。
775:     回 {"ok": True, "settings": {...}}；格式或範圍不對回 {"ok": False, "status": 400, "error": 白話原因}；
776:     一分鐘內第 21 次起回 {"ok": False, "status": 429, "retry_after": 秒}（成功失敗都算一次，免得被亂打）。"""
777:     now = time.time() if now is None else now
778:     with _lock:
779:         c = _conn()
780:         info = _st_get(c)
781:         hist = sorted(t for t in (info.get("hist") or []) if isinstance(t, (int, float)) and now - 60 < t <= now + 300)
782:         if len(hist) >= ST_MIN_MAX:
783:             wait = max(1, int(-(-(hist[-ST_MIN_MAX] + 60 - now) // 1)))
784:             return {"ok": False, "status": 429, "error": f"一分鐘內最多改 {ST_MIN_MAX} 次，{wait} 秒後再試", "retry_after": wait}
785:         hist.append(now)
786:         info["hist"] = hist[-ST_MIN_MAX:]
787:         why = None
788:         new = {}
789:         if not isinstance(data, dict):
790:             why = '要送 JSON 物件，例如 {"normal_floor": 30}'
791:         elif not data:
792:             why = "至少要帶一個：" + "、".join(f"{v[2]}（{k}）" for k, v in ST_RANGE.items())
793:         else:
794:             extra = [str(k)[:30] for k in data if k not in ST_RANGE and k != "codex_manual_reset"]
795:             if extra:
796:                 why = "不認得的欄位：" + "、".join(extra) + "（只能改 " + "、".join(ST_RANGE) + "）"
797:             for k in ([] if extra else [k for k in data if k in ST_RANGE]):
798:                 lo, hi, name = ST_RANGE[k]
799:                 v = _st_int(data[k])
800:                 if v is None:
801:                     why = f"{name}（{k}）要是整數"
802:                 elif not lo <= v <= hi:
803:                     u = ST_UNIT.get(k, "%")
804:                     why = f"{name}（{k}）要在 {lo}{u} 到 {hi}{u} 之間，收到 {v}"
805:                 if why:
806:                     break
807:                 new[k] = v
808:             if not why and "codex_manual_reset" in data:
809:                 value = data["codex_manual_reset"]
810:                 if value is None or value == "":
811:                     new["codex_manual_reset"] = None
812:                 else:
813:                     try:
814:                         parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else None
815:                         if parsed is None or parsed.tzinfo is None:
816:                             raise ValueError()
817:                         stamp = parsed.timestamp()
818:                         if stamp <= now or stamp > now + 366 * 86400:
819:                             raise ValueError()
820:                         new["codex_manual_reset"] = _iso(stamp)
821:                     except (ValueError, OverflowError):
822:                         why = "手填重置要是未來一年內、含時區的日期時間；清除請送 null"
823:         if why:
824:             _st_put(c, info, now)  # 只記這一次嘗試（限次用），門檻不動
825:             return {"ok": False, "status": 400, "error": why}
826:         cur = _st_view(info)
827:         for k in ST_RANGE:
828:             info[k] = new.get(k, cur[k])
829:         if "codex_manual_reset" in new:
830:             info["codex_manual_reset"] = new["codex_manual_reset"]
831:         info["updated_ts"] = now
832:         info["updated_by"] = _txt(who, 40) or "user"
833:         _st_put(c, info, now)
834:         return {"ok": True, "settings": _st_view(info)}
835: 
836: 
837: def _rate(rows, hours):
838:     """rows 是同一期（同一個重置時間）依時間排好的 (ts, used)。回傳每小時漲幾 %；資料不到半小時回 None。"""
839:     last = rows[-1]
840:     base = None
841:     for r in rows:
842:         if r[0] <= last[0] - hours * 3600:
843:             base = r
844:         else:
845:             break
846:     base = base or rows[0]
847:     span = (last[0] - base[0]) / 3600
848:     if span < 0.5:
849:         return None
850:     return {"per_hour": round((last[1] - base[1]) / span, 2), "span_hours": round(span, 1)}
851: 
852: 
853: def _window(c, pid, key, label, now):
854:     rows = c.execute("SELECT ts, used, resets_at, minutes FROM quota WHERE provider = ? AND wkey = ? ORDER BY ts",
855:                      (pid, key)).fetchall()
856:     if not rows:
857:         return None
858:     ts, used, resets, minutes = rows[-1]
859:     # 同一期：重置時間跟最新一筆差不到 10 分鐘（各家回傳的重置時間會有秒級晃動）
860:     same = [(r[0], r[1]) for r in rows if (r[2] is None) == (resets is None) and (resets is None or abs(r[2] - resets) < 600)]
861:     out = {"key": key, "label": label, "used": used, "remaining": round(100 - used, 1), "resets_at": _iso(resets),
862:            "minutes": minutes, "as_of": _iso(ts), "stale": now - ts > STALE_HOURS * 3600,
863:            "rate_6h": _rate(same, 6), "rate_24h": _rate(same, 24), "rate_period": None,
864:            "full_at": None, "runs_out_before_reset": None}
865:     if resets and minutes:
866:         elapsed = (ts - (resets - minutes * 60)) / 3600
867:         if elapsed >= 1:
868:             out["rate_period"] = {"per_hour": round(used / elapsed, 2), "span_hours": round(elapsed, 1)}
869:     speed = next((r["per_hour"] for r in (out["rate_24h"], out["rate_period"], out["rate_6h"]) if r), None)
870:     if speed and speed > 0 and used < 100:
871:         full = ts + (100 - used) / speed * 3600
872:         out["full_at"] = _iso(full)
873:         out["runs_out_before_reset"] = bool(resets) and full < resets
874:     step = max(1, len(same) // 200)
875:     out["points"] = [[_iso(t), u] for t, u in same[::step]]
876:     return out
877: 
878: 
879: def _resets(c, pid, key):
880:     """從快照反推這個窗重置過幾次：重置時間往後跳、而且舊的重置時間已經過了（或已用 % 明顯掉下來）才算。
881:     沒有重置時間的窗，只看已用 % 掉 20 點以上，時間是「大約」（看到掉下來的那一筆）。"""
882:     rows = c.execute("SELECT ts, used, resets_at FROM quota WHERE provider = ? AND wkey = ? ORDER BY ts", (pid, key)).fetchall()
883:     # 舊資料裡存成 0（1970）的重置時間＝沒有重置時間，不然出現真時間時會被當成一次重置
884:     rows = [(t, u, r if r and r >= 1e9 else None) for t, u, r in rows]
885:     out, kept = [], []
886:     for i, ((pt, pu, pr), (ct, cu, cr)) in enumerate(zip(rows, rows[1:])):
887:         if ct - pt < 1:
888:             continue  # 同一次讀到的兩組額度，互相比沒有意義
889:         if pr is not None and cr is not None:
890:             if cr - pr <= 600 or not (pr <= ct + 600 or cu < pu - 5):
891:                 continue  # 同一期（秒級晃動），或只是重置時間被往後改
892:             if pr > ct + 600:
893:                 # 2026-11-25：「比預定早」的重置，舊的那期之後還會再出現就不是重置——同一把 key 底下有好幾組額度輪流送
894:                 # （例如 Antigravity 的 Gemini：兩組各自的重置時間，加一組 0% 的每次讀都往後滾），跳來跳去會被誤判。
895:                 # 最新 30 分鐘內的先不判，等後面的讀數進來再說
896:                 later = rows[i + 2:]
897:                 if not later or later[-1][0] - ct < 1800 or any(r is not None and abs(r - pr) <= RESET_SAME for _, _, r in later):
898:                     continue
899:             at, approx = min(pr, ct), pr > ct
900:         elif pr is None and cr is None and cu <= pu - 20:
901:             at, approx = ct, True
902:         else:
903:             continue
904:         # 2026-11-11：兩個來源輪流送新舊兩期讀數，同一次重置會被判好幾次；跟已留下的差不到 600 秒算同一次
905:         if any(abs(at - k) < RESET_SAME for k in kept):
906:             continue
907:         kept.append(at)
908:         out.append({"at": _iso(at), "approx": approx, "used_before": pu, "used_after": cu,
909:                     "last_seen": _iso(pt), "first_seen": _iso(ct)})
910:     return out
911: 
912: 
913: def _is_five(r):
914:     """5 小時窗的重置紀錄（跟頁面 WEEKLY_RS 同一套判法）。"""
915:     m = r.get("minutes") or 0
916:     return r.get("key") == "five_hour" or 0 < m <= 300 or "5 小時" in (r.get("label") or "")
917: 
918: 
919: def _tok15_out(t):
920:     if not isinstance(t, dict) or t.get("tokens") is None:
921:         return None
922:     return {"tokens": t["tokens"], "minutes": t.get("minutes") or 15, "as_of": _iso(t.get("ts"))}
923: 
924: 
925: def _machines_out(ms):
926:     """{機器: {"codex_version": 版本或 None, "hook_last_seen": ISO 時間, "hook_ms": 最近最多 30 次耗時（毫秒，由舊到新）}}。"""
927:     out = {}
928:     for k, v in (ms.items() if isinstance(ms, dict) else []):
929:         if isinstance(v, dict):
930:             out[k] = {"codex_version": v.get("version") or None, "hook_last_seen": _iso(v.get("seen_ts")),
931:                       "hook_ms": [x for x in (v.get("ms") or []) if isinstance(x, int) and not isinstance(x, bool)][-HOOK_MS_KEEP:]}
932:     return out
933: 
934: 
935: def view(now: float = None) -> dict:
936:     now = time.time() if now is None else now
937:     with _lock:
938:         c = _conn()
939:         metas = c.execute("SELECT provider, info, ts, source FROM meta").fetchall()
940:         mrow = next((m for m in metas if m[0] == MT_ROW), None)
941:         rrow = next((m for m in metas if m[0] == RR_ROW), None)
942:         metas = [m for m in metas if m[0] not in (MT_ROW, RR_ROW)]
943:         refresh = _rf_view(c, now)
944:         settings = _st_view(_st_get(c))
945:         days = [(dt.datetime.fromtimestamp(now, dt.timezone(dt.timedelta(hours=float(os.environ.get("TZ_OFFSET_HOURS", "8"))))) - dt.timedelta(days=i)).strftime("%Y-%m-%d")
946:                 for i in range(DAILY_DAYS - 1, -1, -1)]
947:         out, resets = [], []
948:         for pid, info, ts, source in sorted(metas, key=lambda m: (ORDER.index(m[0]) if m[0] in ORDER else 99, m[0])):
949:             info = json.loads(info)
950:             wins = [w for w in (_window(c, pid, k, lab, now) for k, lab in (info.get("labels") or {}).items()) if w]
951:             wmin = {w["key"]: w.get("minutes") for w in wins}
952:             for k, lab in (info.get("labels") or {}).items():
953:                 resets += [dict(r, provider=pid, name=info.get("name") or pid, key=k, label=lab, minutes=wmin.get(k))
954:                            for r in _resets(c, pid, k)]
955:             daily = [dict(zip(("day", "input", "output", "cache_read", "total", "requests"), r)) for r in c.execute(
956:                 "SELECT day, input, output, cache_read, total, requests FROM daily WHERE provider = ? AND day >= ? ORDER BY day",
957:                 (pid, days[0]))]
958:             hourly = [[_iso(h), int(round(n))] for h, n in c.execute(
959:                 "SELECT hour, total FROM hourly WHERE provider = ? AND hour >= ? ORDER BY hour",
960:                 (pid, int(now // 3600 * 3600) - HOURLY_VIEW_DAYS * 86400))]
961:             out.append({"id": pid, "name": info.get("name") or pid, "plan": info.get("plan", ""),
962:                         "billing": info.get("billing", ""), "note": info.get("note", ""), "online": info.get("online"),
963:                         "power_state": info.get("power_state"),
964:                         "power": info.get("power"), "updated": _iso(ts), "source": source, "windows": wins, "daily": daily,
965:                         "hook_ts": _iso(info.get("hook_ts")), "hook_name": info.get("hook_name") or "",
966:                         "tok15": _tok15_out(info.get("tok15")),
967:                         "m5": info.get("m5") or [], "credits": info.get("credits"),
968:                         "hook_error": info.get("hook_error") or "", "hook_error_ts": _iso(info.get("hook_error_ts")),
969:                         "limit": _limit_out(info.get("limit")),
970:                         "probe": _probe_out(info.get("probe")), "quota_pc_ts": _iso(info.get("quota_pc_ts")),
971:                         "hook_error_session": info.get("hook_error_session") or "",
972:                         "codex_machines": _machines_out(info.get("machines")),
973:                         "tok15_series": [[_iso(t), n] for t, n in (info.get("tok15_hist") or []) if t >= now - TOK15_KEEP],
974:                         "hourly": hourly})
975:     resets.sort(key=lambda r: r["at"], reverse=True)
976:     # 5 小時窗一天重置好幾次，以前會把 40 筆名額擠滿、每週的被擠掉：分開各取 40 筆，順序照舊新的在前
977:     five = [r for r in resets if _is_five(r)]
978:     resets = [r for r in resets if not _is_five(r)][:RESETS_SHOWN] + five[:RESETS_SHOWN]
979:     resets.sort(key=lambda r: r["at"], reverse=True)
980:     res = {"generated": _iso(now), "days": days, "providers": out, "resets": resets, "model_totals": None,
981:            "reset_radar": None, "refresh": refresh, "settings": settings, "codex_machines": {}}
982:     for pr in out:  # 各家的 Codex 機器合成一份給頁面底部；同一台出現在兩家時留最近回報的
983:         for k, v in pr["codex_machines"].items():
984:             if k not in res["codex_machines"] or (v["hook_last_seen"] or "") >= (res["codex_machines"][k]["hook_last_seen"] or ""):
985:                 res["codex_machines"][k] = v
986:     if mrow:
987:         try:
988:             res["model_totals"] = dict(json.loads(mrow[1]), received=_iso(mrow[2]))
989:         except ValueError:
990:             pass
991:     if rrow:
992:         try:
993:             rr = json.loads(rrow[1])
994:             res["reset_radar"] = rr if isinstance(rr, dict) and rr else None
995:         except ValueError:
996:             pass
997:     res["claude_status"] = _claude_status(res, now)
998:     return res
```

### server/server.py（第 6001–6121 行）
```
6001:     return _monitor.series(rng)
6002: 
6003: 
6004: def _mon_snapshot() -> dict:
6005:     """每 5 分鐘存一次：兩區記憶總數、收件匣堆積（沒人讀、要動手）、認領數（含過期）。只走 STORE，不直接打 Mem0。"""
6006:     totals = {USER_ID: STORE.count(USER_ID), OPS_UID: STORE.count(OPS_UID)}
6007:     unread = needs = claims = stale = 0
6008:     for m in _list_uid(OPS_UID):
6009:         md = m.get("metadata") or {}
6010:         kind = md.get("type")
6011:         if kind == "claim":
6012:             claims += 1
6013:             if _age_hours(m) > CLAIM_TTL_HOURS:
6014:                 stale += 1
6015:         elif kind == "message" and not _is_test(m) and not _closed(m):
6016:             if not _readers(m):
6017:                 unread += 1
6018:             if _is_todo(m):
6019:                 needs += 1
6020:     return {"totals": totals, "inbox": {"unread": unread, "needs_action": needs, "claims": claims, "stale_claims": stale}}
6021: 
6022: 
6023: def _mon_eval_search(query: str, user_id: str, limit: int) -> list:
6024:     """每晚考題的搜尋：直接呼叫 memory_search（FastMCP 回傳的就是原函式），和人用的是同一條路。題庫全在 USER_ID 區。"""
6025:     if user_id != USER_ID:
6026:         raise ValueError(f"題庫的區 {user_id!r} 不是 {USER_ID!r}")
6027:     return memory_search(query, limit=limit)
6028: 
6029: 
6030: def _mon_eval_setup() -> dict:
6031:     """考題開跑前在考題執行緒裡呼叫一次：整輪算成 monitor-eval 這個身分（統計時歸機器、不算人用），
6032:     並列一次整區拿現存 id 集合，答案已刪的題目不計分。"""
6033:     current_agent.set("monitor-eval")
6034:     return {"existing_ids": {m.get("id") for m in _list_uid(USER_ID)},
6035:             "log": lambda s: print(f"[監控][考題] {s}", flush=True)}
6036: 
6037: 
6038: # ── 額度 ──
6039: # 額度頁（/board/usage）：電腦上的收集程式和讀到 get_usage 的串送快照進來，程式在 usage.py，存 MONITOR_DIR/usage.db。
6040: try:
6041:     import usage as _usage
6042: except Exception as e:
6043:     _usage = None
6044:     print(f"[額度] 載入失敗，額度頁停用：{type(e).__name__}: {e}", flush=True)
6045: 
6046: 
6047: def _usage_view() -> dict:
6048:     if _usage is None:
6049:         raise ValueError("額度頁沒有啟用")
6050:     return _usage.view()
6051: 
6052: 
6053: @mcp.tool()
6054: def usage_report(report: dict) -> dict:
6055:     """額度頁的資料入口，給電腦上的收集程式和剛讀過 get_usage 的串用，平常做事不用呼叫。
6056:     report = {"source": "claude-session", "providers": [{"id": "claude", "windows": [{"key": "weekly", "label": "每週・全部模型",
6057:     "used": 93, "resets_at": "2026-10-27T13:59:59Z", "minutes": 10080}]}]}；used 是已用百分比。
6058:     Claude 的三個窗 key 用 five_hour／weekly／weekly_fable，minutes 是 300／10080／10080。沒帶的欄位沿用上次。
6059:     hook 連線健康，只送 ping：{"source": "claude-hook", "providers": [{"id": "claude", "hook": {"name": "Stop hook"}}]}（ts 秒可省，省了用伺服器時間）。
6060:     近 15 分鐘 token：provider 加 "tok15": {"tokens": 1490000, "ts": 秒, "minutes": 15}。只帶 hook／tok15 的回報不改「多久前更新」、不清舊額度。
6061:     2.18 起另收：m5（[[UTC 時間, token], ...] 每 5 分鐘一格）、credits（{balance, has_credits, unlimited, seen_at, changes}）、
6062:     hook 裡的 error（存成 hook_error＋hook_error_ts）和 version（Codex 版本，依誰送的記到 codex-laptop／codex-max／codex-mini，
6063:     附伺服器時間的 hook_last_seen）；沒帶就沿用上次，/board/api/usage 原樣回傳。
6064:     hook 裡的 ms（掛勾這次自己跑了幾毫秒，整數）：依機器存成 hook_ms 清單，最近 30 筆，附在 codex_machines 裡。"""
6065:     if _usage is None:
6066:         return {"error": "額度頁沒有啟用"}
6067:     return _usage.put(report, current_agent.get() or "")
6068: 
6069: 
6070: @mcp.tool()
6071: def usage_refresh_poll() -> dict:
6072:     """額度頁「請立刻收」旗標，只給電腦上的收集程式（collect_usage.py --check-flag，每分鐘一次）用，平常做事不要呼叫：
6073:     讀一次旗標就清掉，別人呼叫會把使用者按的「更新」吃掉。
6074:     有人在額度頁按了「更新」回 {"pending": true, "requested_at": ISO}；沒有回 {"pending": false}。"""
6075:     if _usage is None:
6076:         return {"error": "額度頁沒有啟用", "pending": False}
6077:     return _usage.refresh_poll(current_agent.get() or "")
6078: 
6079: 
6080: # 客服訊息分類（選配）：轉呼叫 LAYA_URL 的 /predict；沒設 LAYA_URL 就回錯誤
6081: LAYA_URL = os.environ.get("LAYA_URL", "").rstrip("/")
6082: 
6083: 
6084: @mcp.tool()
6085: def laya_classify(text: str) -> dict:
6086:     """用 Laya（LAYA_URL 指向的分類模型服務）判斷一則客服訊息該交給哪個部門：帳務／技術／業務／其他。
6087:     text 是訊息原文，1～2000 字。回傳 Laya 的原始結果；服務沒回應時回 {"error": ...}，不會丟例外。"""
6088:     if not LAYA_URL:
6089:         return {"error": "沒有設定 LAYA_URL，這個工具沒有啟用"}
6090:     try:
6091:         r = httpx.post(LAYA_URL + "/predict", json={"text": text}, timeout=15)
6092:         data = r.json()
6093:     except Exception as e:
6094:         return {"error": f"Laya 沒回應：{type(e).__name__}: {str(e)[:160]}"}
6095:     if r.status_code != 200:
6096:         return {"error": f"Laya 回 HTTP {r.status_code}", "detail": data}
6097:     return data
6098: 
6099: 
6100: def _mon_start():
6101:     if _monitor is None or os.environ.get("MONITOR_ON", "1") == "0":
6102:         return
6103:     _monitor.start(search_fn=_mon_eval_search, eval_setup_fn=_mon_eval_setup, snapshot_fn=_mon_snapshot,
6104:                    emb_url=EMB_URL, emb_model=EMB_MODEL, mem0_url=getattr(STORE, "url", "") or "",
6105:                    pg_dsn=os.environ.get("DATABASE_URL", ""))
6106: 
6107: 
6108: app = AuthMiddleware(mcp.streamable_http_app())
6109: if _monitor is not None:
6110:     app = _monitor.wrap_asgi(app)  # ── 監控 ── 記來源 IP、數 /mcp 的錯誤回應；失敗一律放行
6111: 
6112: if __name__ == "__main__":
6113:     import uvicorn
6114: 
6115:     STORE.start()  # pg：等資料庫、建表；mem0：不用做事
6116:     if MSG_ARCHIVE_ON:
6117:         threading.Thread(target=_archive_loop, name="msg-archive", daemon=True).start()
6118:     if ESCALATE_ON:
6119:         threading.Thread(target=_escalate_loop, name="overdue-escalate", daemon=True).start()
6120:     _mon_start()  # ── 監控 ── 背景執行緒；起不來只印 log
6121:     uvicorn.run(app, host="0.0.0.0", port=8890)
```
