# 盲審包裹 Q：運作監控

你是「金魚」審查員：你對這個專案一無所知，也不該知道。只根據下面的說明和程式碼判斷，不要猜測包裹外的東西。

## 這塊在做什麼（由設計者寫的需求）
伺服器自帶的監控：定時探測資料庫、embedding、重排序等服務是否活著，記錄延遲，存在本機 SQLite，給監控網頁看。期望：探測失敗不會拖垮主服務、資料庫不會無限長大、併發寫 SQLite 安全。

## 請回答
1. 第一行寫 `判定：PASS` 或 `判定：FAIL`（有任何「嚴重」或「中」等級的洞就 FAIL）。
2. 一張洞表：| # | 等級（嚴重/中/小） | 位置（檔名:行號） | 問題（白話一句） | 會造成什麼後果 | 建議修法（一句） |
3. 只列你有把握、能在下面程式碼裡指出行號的問題；猜測的放最後「不確定」段，最多 3 條。
4. 不要評論風格、命名、註解語言。

## 程式碼

### server/monitor.py（第 1–1380 行）
```
1: """運作監控：工具呼叫計時、每分鐘彙總、EMB 閘道流量、節點探測、每晚考題，全部在背景執行緒做，
2: 結果寫 sqlite（MONITOR_DIR/metrics.db，WAL），`series(range)` 產出監控頁要的 JSON（格式見 monitor-page/SPEC.md）。
3: 
4: 原則：
5: - 工具呼叫路徑上只做一件事：把一列 (ts, agent, tool, ms, ok, err, poll) append 進記憶體佇列，其他都在背景執行緒。
6: - 任何收集失敗只印一行 log，不能影響工具呼叫、也不能讓服務起不來（server.py 只在 __main__ 才 start()）。
7: - 保留：原始列 8 天、5 分鐘彙總 90 天、每日彙總與考題結果永久；磁碟總量目標 <200 MB。
8: 
9: 環境變數（都有預設，不寫死內網位址）：
10:   MONITOR_DIR            metrics.db 放哪（預設 /metrics，由 docker-compose 把主機資料夾掛進來）
11:   MONITOR_HISTORY_DB     Mem0 history.db 路徑（唯讀；預設 /mem0-history/history.db）
12:   MONITOR_EMB_LOG_DIR    emb-gw 的 access log 資料夾（唯讀；預設 /emb-logs，檔名 access-YYYY-MM-DD.log）
13:   MONITOR_EMB_CONF       emb.conf 路徑（唯讀；預設 /emb-gw/emb.conf；讀不到就從 log 推斷主節點）
14:   MONITOR_EMB_PRIMARY    手動指定主節點 host:port（emb.conf 讀不到時才用）
15:   MONITOR_POLL_TOOLS     算「機器輪詢」的工具名（逗號分隔，預設 inbox）
16:   MONITOR_POLL_IPS       算「機器輪詢」的來源 IP（逗號分隔，例如等信器那台；預設空）
17:   MONITOR_POLL_AGENTS    算「機器輪詢」的 agent 名（預設 monitor-eval，每晚考題自己打的搜尋不算人用）
18:   MONITOR_SEARCH_TOOLS   算「搜尋延遲」的工具名（預設 memory_search）
19:   MONITOR_QUESTIONS      每晚考題題庫（預設 /app/eval/questions.json）
20:   MONITOR_EVAL_SLEEP     考題題與題之間停幾秒（預設 2）
21:   MONITOR_EVAL_WINDOW    考題時段，當地時間小時 "0-6"（預設 0 到 6 點之間跑一次）
22:   ── 白天抽考（eval_spot）：除了每晚那次（nightly），白天另外抽小份考題，分兩種 ──
23:      random＝事先抽好的隨機時間點，到點就考、不管忙不忙（順便記下當時多忙）；
24:      idle  ＝事先抽好的最早時間，到點後等到「近 10 分鐘夠閒」才考，等太久就記一筆略過。
25:   MONITOR_SPOT_ON        設 1 才開（預設 0：沒經批准部署也不會自己開始考）
26:   MONITOR_SPOT_WINDOW    白天抽考可以開考的時段（當地 "HH:MM-HH:MM"，預設 06:00-23:30；離峰 00:00–05:59 一律不碰）
27:   MONITOR_SPOT_RANDOM    每天 random 幾次（"最少-最多"，預設 2-4，每天隨機）
28:   MONITOR_SPOT_IDLE      每天 idle 幾次（預設 2-4）
29:   MONITOR_SPOT_N         每次考幾題（預設 20，從題庫隨機抽，不重複）
30:   MONITOR_SPOT_SLEEP     題與題之間停幾秒（預設 1）
31:   MONITOR_SPOT_GAP       同一天任兩次預定時間至少隔幾分鐘（預設 60）
32:   MONITOR_SPOT_IDLE_CALLS idle 的門檻：近 10 分鐘人用的工具呼叫（不含輪詢、不含考題自己）最多幾次（預設 10）
33:   MONITOR_SPOT_IDLE_EMB  idle 的門檻：近 10 分鐘 EMB 閘道請求（不含探測）最多幾次（預設 30）
34:   MONITOR_SPOT_IDLE_WAIT idle 到點後最多等幾分鐘（預設 180，等不到就記 skipped）
35:   MONITOR_SELF_URL       探測自己的網址（預設 http://127.0.0.1:8890）
36:   MONITOR_PG_ADDR        資料庫探測的 host:port（沒有 DATABASE_URL 時才看；不設就不探）
37:   MONITOR_LAYA_URL       LAYA 客服分類的網址（沒設就不探；設 off 也不探）；探 /health，逾時 3 秒
38:   MONITOR_LAYA_SLOW_MS   LAYA /health 回應超過幾毫秒算「慢」（預設 500；設 0 不分慢）
39:   MONITOR_ON             設 0 整個不啟動（server.py 看的）
40:   TZ_OFFSET_HOURS        當地時區（預設 8）
41: """
42: import collections
43: import diagnostics as _diag
44: import contextvars
45: import datetime as dt
46: import json
47: import os
48: import random
49: import re
50: import socket
51: import sqlite3
52: import sys
53: import threading
54: import time
55: import urllib.parse
56: from concurrent.futures import ThreadPoolExecutor
57: 
58: try:
59:     import httpx
60: except Exception:  # 測試環境可能沒裝；探測會略過
61:     httpx = None
62: 
63: DIR = os.environ.get("MONITOR_DIR", "/metrics")
64: HISTORY_DB = os.environ.get("MONITOR_HISTORY_DB", "/mem0-history/history.db")
65: EMB_LOG_DIR = os.environ.get("MONITOR_EMB_LOG_DIR", "/emb-logs")
66: EMB_CONF = os.environ.get("MONITOR_EMB_CONF", "/emb-gw/emb.conf")
67: EMB_PRIMARY_ENV = os.environ.get("MONITOR_EMB_PRIMARY", "").strip()
68: POLL_TOOLS = {x.strip() for x in os.environ.get("MONITOR_POLL_TOOLS", "inbox").split(",") if x.strip()}
69: POLL_IPS = {x.strip() for x in os.environ.get("MONITOR_POLL_IPS", "").split(",") if x.strip()}
70: POLL_AGENTS = {x.strip() for x in os.environ.get("MONITOR_POLL_AGENTS", "monitor-eval").split(",") if x.strip()}
71: SEARCH_TOOLS = {x.strip() for x in os.environ.get("MONITOR_SEARCH_TOOLS", "memory_search").split(",") if x.strip()}
72: QUESTIONS = os.environ.get("MONITOR_QUESTIONS", "/app/eval/questions.json")
73: EVAL_SLEEP = float(os.environ.get("MONITOR_EVAL_SLEEP", "2"))
74: SELF_URL = os.environ.get("MONITOR_SELF_URL", "http://127.0.0.1:8890").rstrip("/")
75: TZ = dt.timezone(dt.timedelta(hours=float(os.environ.get("TZ_OFFSET_HOURS", "8"))))
76: RAW_DAYS = 8      # 原始列保留天數（7 天 + 1 天餘裕，7d 的最舊一小時才不會缺）
77: AGG_DAYS = 90     # 5 分鐘彙總保留天數
78: STEP = {"24h": 300, "7d": 3600, "30d": 86400}
79: SPAN = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
80: TOP_N = 8         # calls_by_tool／calls_by_agent 只回前幾名，其餘併成「其他」
81: OTHER = "其他"
82: QUEUE_MAX = 200000
83: PROBE_INTERVAL = 60  # 每分鐘探測；超過三輪沒有結果就不明
84: RPS_WIN = 60         # 節點「每秒請求數」看近幾秒（近 1 分鐘）
85: 
86: _SCHEMA = (
87:     "CREATE TABLE IF NOT EXISTS calls_raw (ts REAL, agent TEXT, tool TEXT, ms REAL, ok INTEGER, err TEXT, poll INTEGER)",
88:     "CREATE INDEX IF NOT EXISTS calls_raw_ts ON calls_raw (ts)",
89:     "CREATE TABLE IF NOT EXISTS mcp_err_raw (ts REAL, status INTEGER)",
90:     "CREATE INDEX IF NOT EXISTS mcp_err_raw_ts ON mcp_err_raw (ts)",
91:     "CREATE TABLE IF NOT EXISTS emb_raw (ts REAL, ms REAL, status INTEGER, upstream TEXT, is_primary INTEGER, ok INTEGER)",
92:     "CREATE INDEX IF NOT EXISTS emb_raw_ts ON emb_raw (ts)",
93:     "CREATE TABLE IF NOT EXISTS writes_5m (ts INTEGER PRIMARY KEY, add_n INTEGER, upd_n INTEGER, del_n INTEGER)",
94:     "CREATE TABLE IF NOT EXISTS agg_5m (ts INTEGER PRIMARY KEY, data TEXT)",
95:     "CREATE TABLE IF NOT EXISTS agg_1d (day TEXT PRIMARY KEY, ts INTEGER, data TEXT)",
96:     "CREATE TABLE IF NOT EXISTS snapshot_5m (ts INTEGER PRIMARY KEY, totals TEXT, inbox TEXT)",
97:     "CREATE TABLE IF NOT EXISTS node_1m (ts INTEGER, node TEXT, up INTEGER, ms REAL)",
98:     "CREATE INDEX IF NOT EXISTS node_1m_ts ON node_1m (ts)",
99:     "CREATE TABLE IF NOT EXISTS node_state (node TEXT PRIMARY KEY, label TEXT, up INTEGER, since REAL, ms REAL, ts REAL, note TEXT)",
100:     "CREATE TABLE IF NOT EXISTS eval_daily (day TEXT PRIMARY KEY, ts INTEGER, hit1 REAL, hit5 REAL, p50_ms REAL, p95_ms REAL,"
101:     " scored INTEGER, total INTEGER, skipped_missing INTEGER, extra TEXT, started REAL, finished REAL, error TEXT)",
102:     "CREATE TABLE IF NOT EXISTS state (k TEXT PRIMARY KEY, v TEXT)",
103:     # 白天抽考：一次一列；kind＝random／idle；status＝running／done／error／skipped；load_*＝開考當下近 10 分鐘的忙碌程度
104:     "CREATE TABLE IF NOT EXISTS eval_spot (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, day TEXT, planned REAL, started REAL,"
105:     " finished REAL, status TEXT, n INTEGER, seed INTEGER, load_calls INTEGER, load_emb INTEGER, hit1 REAL, hit5 REAL,"
106:     " p50_ms REAL, p95_ms REAL, scored INTEGER, total INTEGER, skipped_missing INTEGER, extra TEXT, error TEXT)",
107:     "CREATE INDEX IF NOT EXISTS eval_spot_started ON eval_spot (started)",
108: )
109: SPOT_KINDS = ("random", "idle")
110: SPOT_LOAD_SEC = 600   # 「多忙」看近 10 分鐘
111: 
112: 
113: def _log(msg: str) -> None:
114:     print(f"[監控] {msg}", flush=True)
115: 
116: 
117: def _pct(values, p: float):
118:     """百分位（values 已排序）；沒資料回 None。"""
119:     if not values:
120:         return None
121:     i = int(round(p * (len(values) - 1)))
122:     return round(float(values[max(0, min(i, len(values) - 1))]), 1)
123: 
124: 
125: def _bucket(ts: float, step: int = 300) -> int:
126:     return int(ts // step) * step
127: 
128: 
129: def _parse_time(v):
130:     """ISO 字串（有無時區都行，沒有就當 UTC）或 epoch 數字 → epoch 秒；看不懂回 None。"""
131:     if v is None:
132:         return None
133:     if isinstance(v, (int, float)):
134:         return float(v)
135:     s = str(v).strip()
136:     if not s:
137:         return None
138:     try:
139:         if re.fullmatch(r"\d+(\.\d+)?", s):
140:             return float(s)
141:         d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
142:         if d.tzinfo is None:
143:             d = d.replace(tzinfo=dt.timezone.utc)
144:         return d.timestamp()
145:     except ValueError:
146:         return None
147: 
148: 
149: def _utc(ts: float) -> str:
150:     return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
151: 
152: 
153: def _local_day(ts: float) -> str:
154:     return dt.datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d")
155: 
156: 
157: def _day_start(ts: float) -> int:
158:     d = dt.datetime.fromtimestamp(ts, TZ).replace(hour=0, minute=0, second=0, microsecond=0)
159:     return int(d.timestamp())
160: 
161: 
162: # ───────────────────────── 工具呼叫路徑：只做 append ─────────────────────────
163: 
164: _queue: collections.deque = collections.deque(maxlen=QUEUE_MAX)  # ("call", ts, agent, tool, ms, ok, err, poll) 或 ("mcp_err", ts, status)
165: _client_ip: contextvars.ContextVar = contextvars.ContextVar("monitor_client_ip", default="")
166: 
167: 
168: def record_call(agent: str, tool: str, ms: float, ok: bool, err: str = "", poll=None) -> None:
169:     """記一次工具呼叫；只 append 進佇列，背景每分鐘才寫 sqlite。永遠不丟例外。"""
170:     try:
171:         if poll is None:
172:             poll = tool in POLL_TOOLS or agent in POLL_AGENTS or (_client_ip.get() in POLL_IPS if POLL_IPS else False)
173:         _queue.append(("call", time.time(), agent or "", tool or "", float(ms), 1 if ok else 0, err or "", 1 if poll else 0))
174:     except Exception:
175:         pass
176: 
177: 
178: # 協定版本被退（用戶端帶伺服器還不認得的 MCP-Protocol-Version，被退一次後自己降版重送，不影響使用）。
179: # 使用者定「只改監控」：這一種另外記成 PROTO_STATUS，不算進連線錯誤數，另外給一個 mcp_proto 計數。
180: # 沿用 mcp_err_raw 的 status 欄，不改資料表；改版前已經記成 400 的舊資料不回頭改。
181: PROTO_STATUS = 4001
182: 
183: 
184: def record_mcp_error(status: int) -> None:
185:     try:
186:         _queue.append(("mcp_err", time.time(), int(status)))
187:     except Exception:
188:         pass
189: 
190: 
191: # ── /mcp 回 400 的原因（2026-11-21 負載查核加）──
192: # 監控只記狀態碼，查不出 400 是誰、為什麼。這裡只看 SDK 錯誤訊息開頭分類，加上來源 IP、User-Agent、
193: # 客戶端宣告的協定版本，寫一行到容器紀錄。不記請求內容（SDK 的 Validation error 可能夾帶參數值，只取分類字）。
194: _REASON_KEYS = (("Unsupported protocol version", "協定版本不支援"), ("Parse error", "JSON 解析失敗"),
195:                 ("Validation error", "訊息格式不符"), ("Missing session ID", "缺 session"))
196: 
197: 
198: def classify_400(body: bytes) -> str:
199:     try:
200:         text = body[:300].decode("utf8", "replace")
201:     except Exception:
202:         return "其他"
203:     for key, label in _REASON_KEYS:
204:         if key in text:
205:             return label
206:     return "其他"
207: 
208: 
209: def _hdr(scope, name: bytes) -> str:
210:     try:
211:         for k, v in scope.get("headers") or ():
212:             if k.lower() == name:
213:                 return v.decode("latin1")[:80]
214:     except Exception:
215:         pass
216:     return ""
217: 
218: 
219: def log_mcp_400(scope, body: bytes) -> str:
220:     """寫一行『[MCP 400] 原因=… 來源=… 版本=… UA=…』；回傳那一行（測試用）。永遠不丟例外。"""
221:     try:
222:         client = scope.get("client")
223:         line = "[MCP 400] 原因=%s 來源=%s 版本=%s UA=%s" % (
224:             classify_400(body), client[0] if client else "?",
225:             _hdr(scope, b"mcp-protocol-version") or "-", _hdr(scope, b"user-agent") or "-")
226:         print(line, flush=True)
227:         return line
228:     except Exception:
229:         return ""
230: 
231: 
232: def install(tool_manager, agent_fn) -> None:
233:     """包住 FastMCP 的 ToolManager.call_tool 來計時（FastMCP.call_tool 每次都從 _tool_manager 取方法，換掉這個就夠）。"""
234:     orig = tool_manager.call_tool
235: 
236:     async def call_tool(name, arguments, *a, **k):
237:         t0 = time.perf_counter()
238:         _trace = _diag.begin(name if name in tool_manager._tools else "UNKNOWN", "MCP_TOOL")
239:         _exc = None
240:         ok, err = True, ""
241:         try:
242:             return await orig(name, arguments, *a, **k)
243:         except BaseException as e:
244:             _exc = e
245:             ok, err = False, type(e).__name__
246:             raise
247:         finally:
248:             _diag.finish(_trace, _exc)
249:             try:
250:                 record_call(agent_fn(), name, (time.perf_counter() - t0) * 1000.0, ok, err)
251:             except Exception:
252:                 pass
253: 
254:     tool_manager.call_tool = call_tool
255: 
256: 
257: def wrap_asgi(app, mcp_path: str = "/mcp"):
258:     """最外層 ASGI 包裝：記下來源 IP（分辨等信器輪詢用），並數 /mcp 回非 2xx 的次數。失敗一律放行。"""
259: 
260:     async def wrapped(scope, receive, send):
261:         if scope.get("type") != "http":
262:             return await app(scope, receive, send)
263:         try:
264:             client = scope.get("client")
265:             token = _client_ip.set(client[0] if client else "")
266:         except Exception:
267:             token = None
268:         is_mcp = (scope.get("path") or "").rstrip("/") == mcp_path
269:         pending_400 = [False]
270: 
271:         async def send_counted(message):
272:             try:
273:                 if message.get("type") == "http.response.start" and int(message.get("status", 0)) >= 400:
274:                     if int(message["status"]) == 400:
275:                         pending_400[0] = True  # 等看到回應內容才知道是不是協定版本被退，那時再記
276:                     else:
277:                         record_mcp_error(message["status"])
278:                 elif pending_400[0] and message.get("type") == "http.response.body":
279:                     pending_400[0] = False
280:                     body = message.get("body") or b""
281:                     record_mcp_error(PROTO_STATUS if classify_400(body) == "協定版本不支援" else 400)
282:                     log_mcp_400(scope, body)
283:             except Exception:
284:                 pass
285:             await send(message)
286: 
287:         try:
288:             await app(scope, receive, send_counted if is_mcp else send)
289:         finally:
290:             if pending_400[0]:  # 400 但一直沒看到回應內容：照原本算一次連線錯誤，不漏記
291:                 pending_400[0] = False
292:                 record_mcp_error(400)
293:             if token is not None:
294:                 _client_ip.reset(token)
295: 
296:     return _diag.wrap_http(wrapped, mcp_path)
297: 
298: 
299: # ───────────────────────── emb.conf 與 access log ─────────────────────────
300: 
301: def parse_emb_conf(text: str) -> list:
302:     """第一個 upstream 區塊裡的 server 清單：[{"addr": "host:port", "backup": bool}]，順序照檔案。"""
303:     m = re.search(r"upstream\s+\S+\s*\{(.*?)\}", text, re.S)
304:     if not m:
305:         return []
306:     out = []
307:     for line in m.group(1).splitlines():
308:         line = line.split("#", 1)[0].strip().rstrip(";")
309:         parts = line.split()
310:         if len(parts) >= 2 and parts[0] == "server":
311:             out.append({"addr": parts[1], "backup": "backup" in parts[2:]})
312:     return out
313: 
314: 
315: def primary_from_conf(servers: list):
316:     for s in servers:
317:         if not s["backup"]:
318:             return s["addr"]
319:     return None
320: 
321: 
322: def final_upstream(ua: str):
323:     """nginx 的 $upstream_addr 可能是 "A, B" 或 "A : B"（重試、切備援）；最後一個才是真正回應的。"""
324:     s = (ua or "").strip()
325:     if not s or s == "-":
326:         return None
327:     parts = [p.strip() for p in re.split(r"\s*[,:]\s+", s) if p.strip()]
328:     return parts[-1] if parts else None
329: 
330: 
331: def parse_emb_line(line: str):
332:     """一行 JSON access log → (ts, ms, status, upstream, ok)；探測、看不懂的回 None。"""
333:     try:
334:         d = json.loads(line)
335:     except ValueError:
336:         return None
337:     if not isinstance(d, dict) or d.get("probe"):
338:         return None
339:     ts = _parse_time(d.get("t"))
340:     if ts is None:
341:         return None
342:     try:
343:         status = int(d.get("status") or 0)
344:     except ValueError:
345:         status = 0
346:     try:
347:         ms = float(d.get("rt") or 0) * 1000.0
348:     except ValueError:
349:         ms = 0.0
350:     return ts, round(ms, 1), status, final_upstream(d.get("ua")), 1 if 200 <= status < 400 else 0
351: 
352: 
353: class Collector:
354:     def __init__(self, db_path=None, history_db=None, emb_log_dir=None, emb_conf=None, now=None):
355:         self.db_path = db_path or os.path.join(DIR, "metrics.db")
356:         self.history_db = history_db or HISTORY_DB
357:         self.emb_log_dir = emb_log_dir or EMB_LOG_DIR
358:         self.emb_conf = emb_conf or EMB_CONF
359:         self.now = now or time.time          # 測試可以換成假時鐘
360:         self.probes: list = []               # [(key, label, fn)]，fn() -> (up, ms, note)
361:         self.slow_ms: dict = {}              # 節點 key -> 在線但回應超過幾毫秒算「慢」（沒列的節點不分慢）
362:         self.snapshot_fn = None              # () -> {"totals": {...}, "inbox": {...}}
363:         self.search_fn = None                # 每晚考題用的搜尋函式：search_fn(query, user_id, limit) -> list[dict]
364:         self.eval_setup_fn = None            # 考題開跑前在考題執行緒裡呼叫一次，回 run_nightly 的額外關鍵字參數（例如 existing_ids）
365:         self.questions = QUESTIONS
366:         self.eval_sleep = EVAL_SLEEP
367:         self.started_at = None
368:         self._db = None
369:         self._last_agg = None                # 已彙總到哪個 5 分鐘桶（桶起點）
370:         self._last_cleanup = 0.0
371:         self._last_snapshot = 0
372:         self._eval_running = False
373:         self._eval_skip_day = ""             # 這一天已經確定不用再試（題庫缺、模組缺）
374:         self.rand = random.Random()          # 白天抽考抽時間、抽題用；測試可以換成固定種子
375:         self._conf_cache = (None, None)      # (mtime, servers)
376:         self._cache: dict = {}
377:         self._cache_lock = threading.Lock()
378:         self._pool = None
379:         self._tz_hours = None
380: 
381:     # ---- sqlite ----
382:     def open(self):
383:         os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
384:         c = sqlite3.connect(self.db_path, timeout=10, check_same_thread=False)
385:         c.execute("PRAGMA journal_mode=WAL")
386:         c.execute("PRAGMA synchronous=NORMAL")
387:         for stmt in _SCHEMA:
388:             c.execute(stmt)
389:         c.commit()
390:         return c
391: 
392:     def db(self):
393:         if self._db is None:
394:             self._db = self.open()
395:         return self._db
396: 
397:     def _state(self, k, default=None):
398:         r = self.db().execute("SELECT v FROM state WHERE k = ?", (k,)).fetchone()
399:         return json.loads(r[0]) if r else default
400: 
401:     def _set_state(self, k, v):
402:         self.db().execute("INSERT OR REPLACE INTO state (k, v) VALUES (?, ?)", (k, json.dumps(v)))
403: 
404:     # ---- 每分鐘的工作 ----
405:     def start(self):
406:         self.started_at = self.now()
407:         try:
408:             self.db()
409:         except Exception as e:
410:             _log(f"metrics.db 開不起來，監控停用：{e}")
411:             return None
412:         t = threading.Thread(target=self._loop, name="monitor", daemon=True)
413:         t.start()
414:         _log(f"背景執行緒已啟動，資料庫 {self.db_path}")
415:         return t
416: 
417:     def _loop(self):
418:         while True:
419:             now = time.time()
420:             nxt = (int(now // PROBE_INTERVAL) + 1) * PROBE_INTERVAL + 2  # 每分鐘第 2 秒做事，讓整分鐘的呼叫都進佇列
421:             time.sleep(max(1.0, nxt - now))
422:             t0 = time.perf_counter()
423:             try:
424:                 self.tick()
425:             except Exception as e:
426:                 _log(f"這一輪失敗：{type(e).__name__}: {e}")
427:             spent = time.perf_counter() - t0
428:             if spent > 1.0:
429:                 _log(f"這一輪花了 {spent:.1f} 秒（目標 1 秒內）")
430: 
431:     def _step(self, name, fn):
432:         """跑一步：成功就 commit 這一步；失敗就 rollback，不讓半套寫入被下一步的 commit 一起存進去
433:         （2026-11-21 審查第 8 條；原本只在 tick 最後 commit 一次，游標沒更新但半套資料進庫，下一輪重算會重複計數）。"""
434:         try:
435:             fn()
436:             self.db().commit()
437:         except Exception as e:
438:             _log(f"{name}失敗：{type(e).__name__}: {e}")
439:             try:
440:                 self.db().rollback()
441:             except Exception:
442:                 pass
443: 
444:     def tick(self):
445:         """一分鐘一輪；每一步各自 try，一步壞了不影響其他步，也各自一個交易。"""
446:         now = self.now()
447:         for name, fn in (("寫入佇列", self.flush_queue), ("讀 history.db", self.ingest_history),
448:                          ("讀 EMB log", self.ingest_emb_log), ("節點探測", self.probe_nodes),
449:                          ("每秒請求數", self.count_rps)):
450:             self._step(name, fn)
451:         self._step("彙總", lambda: self.aggregate(now))
452: 
453:         def _snap():
454:             if self.snapshot_fn and _bucket(now) != self._last_snapshot and now - _bucket(now) < 120:
455:                 self._last_snapshot = _bucket(now)
456:                 self.take_snapshot(now)
457: 
458:         def _clean():
459:             if now - self._last_cleanup > 3600:
460:                 self._last_cleanup = now
461:                 self.cleanup(now)
462:                 self.rollup_daily(now)
463: 
464:         self._step("快照", _snap)
465:         self._step("清理", _clean)
466:         self._step("考題排程", lambda: self.maybe_eval(now))
467:         self._step("白天抽考排程", lambda: self.maybe_spot(now))
468:         self.db().commit()
469: 
470:     def flush_queue(self):
471:         calls, errs = [], []
472:         while True:
473:             try:
474:                 item = _queue.popleft()
475:             except IndexError:
476:                 break
477:             if item[0] == "call":
478:                 calls.append(item[1:])
479:             elif item[0] == "mcp_err":
480:                 errs.append(item[1:])
481:         c = self.db()
482:         if calls:
483:             c.executemany("INSERT INTO calls_raw (ts, agent, tool, ms, ok, err, poll) VALUES (?, ?, ?, ?, ?, ?, ?)", calls)
484:         if errs:
485:             c.executemany("INSERT INTO mcp_err_raw (ts, status) VALUES (?, ?)", errs)
486:         c.commit()
487: 
488:     # ---- Mem0 history.db：每小時／每 5 分鐘的 ADD／UPDATE／DELETE ----
489:     def ingest_history(self, limit: int = 20000):
490:         if not os.path.isfile(self.history_db):
491:             return 0
492:         last = int(self._state("history_rowid", 0) or 0)
493:         src = sqlite3.connect(f"file:{urllib.parse.quote(self.history_db)}?mode=ro", uri=True, timeout=5)
494:         try:
495:             rows = src.execute("SELECT rowid, event, created_at FROM history WHERE rowid > ? ORDER BY rowid LIMIT ?",
496:                                (last, limit)).fetchall()
497:         finally:
498:             src.close()
499:         if not rows:
500:             return 0
501:         counts: dict = {}
502:         for rowid, event, created in rows:
503:             last = max(last, rowid)
504:             ts = _parse_time(created)
505:             if ts is None:
506:                 continue
507:             key = (_bucket(ts), (event or "").upper())
508:             counts[key] = counts.get(key, 0) + 1
509:         c = self.db()
510:         for (b, event), n in counts.items():
511:             col = {"ADD": "add_n", "UPDATE": "upd_n", "DELETE": "del_n"}.get(event)
512:             if not col:
513:                 continue
514:             c.execute("INSERT INTO writes_5m (ts, add_n, upd_n, del_n) VALUES (?, 0, 0, 0) ON CONFLICT(ts) DO NOTHING", (b,))
515:             c.execute(f"UPDATE writes_5m SET {col} = {col} + ? WHERE ts = ?", (n, b))
516:         self._set_state("history_rowid", last)
517:         c.commit()
518:         return len(rows)
519: 
520:     # ---- emb-gw access log ----
521:     def emb_servers(self) -> list:
522:         try:
523:             mtime = os.path.getmtime(self.emb_conf)
524:         except OSError:
525:             return []
526:         if self._conf_cache[0] != mtime:
527:             try:
528:                 with open(self.emb_conf, encoding="utf-8") as f:
529:                     self._conf_cache = (mtime, parse_emb_conf(f.read()))
530:             except OSError:
531:                 return []
532:         return self._conf_cache[1]
533: 
534:     def primary(self, c=None):
535:         """主節點：emb.conf 第一個非 backup 的 server；讀不到就用環境變數；再不行就拿最近 24 小時最常回應的。"""
536:         p = primary_from_conf(self.emb_servers())
537:         if p:
538:             return p
539:         if EMB_PRIMARY_ENV:
540:             return EMB_PRIMARY_ENV
541:         try:
542:             r = (c or self.db()).execute("SELECT upstream, count(*) n FROM emb_raw WHERE ts >= ? AND upstream IS NOT NULL"
543:                                          " GROUP BY upstream ORDER BY n DESC LIMIT 1", (self.now() - 86400,)).fetchone()
544:             return r[0] if r else None
545:         except Exception:
546:             return None
547: 
548:     def ingest_emb_log(self, max_bytes: int = 4 * 1024 * 1024):
549:         if not os.path.isdir(self.emb_log_dir):
550:             return 0
551:         names = sorted(n for n in os.listdir(self.emb_log_dir) if n.startswith("access") and n.endswith(".log"))
552:         if not names:
553:             return 0
554:         st = self._state("emb_log", {"file": "", "offset": 0}) or {}
555:         cur_file, cur_off = st.get("file", ""), int(st.get("offset", 0))
556:         if cur_file and cur_file not in names and all(n < cur_file for n in names):
557:             cur_file, cur_off = "", 0  # 記的檔不見了而且沒有更新的檔：從頭來
558:         primary = self.primary()
559:         rows, budget = [], max_bytes
560:         for name in names:
561:             if name < cur_file:
562:                 continue
563:             path = os.path.join(self.emb_log_dir, name)
564:             offset = cur_off if name == cur_file else 0
565:             try:
566:                 size = os.path.getsize(path)
567:             except OSError:
568:                 continue
569:             if offset > size:
570:                 offset = 0  # 檔被截短（輪替）：從頭讀
571:             if offset == size:
572:                 cur_file, cur_off = name, offset
573:                 continue
574:             with open(path, "rb") as f:
575:                 f.seek(offset)
576:                 chunk = f.read(min(budget, size - offset))
577:             budget -= len(chunk)
578:             end = chunk.rfind(b"\n")
579:             if end < 0:
580:                 cur_file, cur_off = name, offset
581:                 break  # 半行：下次再讀
582:             for line in chunk[:end].decode("utf-8", "replace").splitlines():
583:                 p = parse_emb_line(line)
584:                 if p:
585:                     ts, ms, status, up, ok = p
586:                     rows.append((ts, ms, status, up, 1 if (up and up == primary) else 0, ok))
587:             cur_file, cur_off = name, offset + end + 1
588:             if budget <= 0:
589:                 break
590:         if rows:
591:             self.db().executemany("INSERT INTO emb_raw (ts, ms, status, upstream, is_primary, ok) VALUES (?, ?, ?, ?, ?, ?)", rows)
592:         self._set_state("emb_log", {"file": cur_file, "offset": cur_off})
593:         self.db().commit()
594:         return len(rows)
595: 
596:     # ---- 節點探測 ----
597:     def probe_nodes(self):
598:         if not self.probes:
599:             return
600:         if self._pool is None:
601:             self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="monitor-probe")
602:         now = self.now()
603:         futures = [(key, label, self._pool.submit(fn)) for key, label, fn in self.probes]
604:         c = self.db()
605:         for key, label, fut in futures:
606:             try:
607:                 up, ms, note = fut.result(timeout=8)
608:             except Exception as e:
609:                 up, ms, note = False, None, type(e).__name__
610:             c.execute("INSERT INTO node_1m (ts, node, up, ms) VALUES (?, ?, ?, ?)", (int(now // 60) * 60, key, 1 if up else 0, ms))
611:             prev = c.execute("SELECT up, since, ts FROM node_state WHERE node = ?", (key,)).fetchone()
612:             # 沿用既有 state 表，保留最後成功時間；失敗不能把它改成這次的 ts。
613:             seen_key = "node_last_seen:" + key
614:             if up:
615:                 self._set_state(seen_key, now)
616:             elif self._state(seen_key) is None and prev:
617:                 last_seen = self._node_last_seen(c, key, prev[0], prev[2])
618:                 if last_seen is not None:
619:                     self._set_state(seen_key, last_seen)
620:             since = prev[1] if prev and prev[0] == (1 if up else 0) and prev[1] else now
621:             c.execute("INSERT OR REPLACE INTO node_state (node, label, up, since, ms, ts, note) VALUES (?, ?, ?, ?, ?, ?, ?)",
622:                       (key, label, 1 if up else 0, since, ms, now, note or ""))
623:         c.commit()
624: 
625:     # ---- 節點每秒請求數（近 1 分鐘） ----
626:     def count_rps(self):
627:         """每輪數一次近 RPS_WIN 秒的請求數，存進 state 的 node_rps。只數真的讀得到的來源，讀不到的節點不放（頁面顯示「—」）：
628:         圓桌 MCP＝calls_raw（工具呼叫，含自動查詢）；EMB 閘道＝emb_raw 全部（access log，已排除監控探測）；
629:         EMB 主節點／備援＝emb_raw 裡最後回應的上游是那一台的筆數。access log 資料夾不存在時 EMB 三個都不放。"""
630:         now = self.now()
631:         t0 = now - RPS_WIN
632:         c = self.db()
633:         n = {"mem0-mcp": c.execute("SELECT count(*) FROM calls_raw WHERE ts > ? AND ts <= ?", (t0, now)).fetchone()[0]}
634:         if os.path.isdir(self.emb_log_dir):
635:             by_up = dict(c.execute("SELECT coalesce(upstream, ''), count(*) FROM emb_raw WHERE ts > ? AND ts <= ? GROUP BY 1",
636:                                    (t0, now)).fetchall())
637:             n["emb-gw"] = sum(by_up.values())
638:             for key, _label, addr in emb_probe_keys(self.emb_servers()):
639:                 n[key] = by_up.get(addr, 0)
640:         self._set_state("node_rps", {"ts": now, "win": RPS_WIN, "n": n})
641:         c.commit()
642:         return n
643: 
644:     # ---- 5 分鐘彙總 ----
645:     def _agg_bucket(self, b: int) -> dict:
646:         c = self.db()
647:         t0, t1 = b, b + 300
648:         rows = c.execute("SELECT agent, tool, ms, ok, poll FROM calls_raw WHERE ts >= ? AND ts < ?", (t0, t1)).fetchall()
649:         human = poll = tool_err = 0
650:         by_tool: dict = {}
651:         by_agent: dict = {}
652:         ms_all, ms_search = [], []
653:         for agent, tool, ms, ok, is_poll in rows:
654:             if is_poll:
655:                 poll += 1
656:             else:
657:                 human += 1
658:             if not ok:
659:                 tool_err += 1
660:             by_tool[tool] = by_tool.get(tool, 0) + 1
661:             a = agent or "?"
662:             by_agent[a] = by_agent.get(a, 0) + 1
663:             ms_all.append(ms)
664:             if tool in SEARCH_TOOLS:
665:                 ms_search.append(ms)
666:         ms_all.sort()
667:         ms_search.sort()
668:         mcp_err = c.execute("SELECT count(*) FROM mcp_err_raw WHERE ts >= ? AND ts < ? AND status != ?", (t0, t1, PROTO_STATUS)).fetchone()[0]
669:         mcp_proto = c.execute("SELECT count(*) FROM mcp_err_raw WHERE ts >= ? AND ts < ? AND status = ?", (t0, t1, PROTO_STATUS)).fetchone()[0]
670:         emb = c.execute("SELECT ms, ok, is_primary FROM emb_raw WHERE ts >= ? AND ts < ?", (t0, t1)).fetchall()
671:         emb_ms = sorted(ms for ms, ok, _ in emb if ok)
672:         emb_ok = len(emb_ms)
673:         emb_primary = sum(1 for ms, ok, p in emb if ok and p)
674:         emb_err = sum(1 for _, ok, _ in emb if not ok)
675:         node: dict = {}
676:         for key, up, ms in c.execute("SELECT node, up, ms FROM node_1m WHERE ts >= ? AND ts < ?", (t0, t1)).fetchall():
677:             d = node.setdefault(key, {"n": 0, "up": 0, "ms_n": 0, "ms_sum": 0.0})
678:             d["n"] += 1
679:             d["up"] += 1 if up else 0
680:             if up and ms is not None:
681:                 d["ms_n"] += 1
682:                 d["ms_sum"] += float(ms)
683:         return {
684:             "calls": {"human": human, "poll": poll},
685:             "by_tool": by_tool, "by_agent": by_agent,
686:             "tool_ms": {"p50": _pct(ms_all, 0.5), "p95": _pct(ms_all, 0.95), "n": len(ms_all)},
687:             "search_ms": {"p50": _pct(ms_search, 0.5), "p95": _pct(ms_search, 0.95), "n": len(ms_search)},
688:             "errors": {"mcp": mcp_err, "tool": tool_err, "emb": emb_err, "mcp_proto": mcp_proto},
689:             "emb": {"calls": emb_ok, "p50_ms": _pct(emb_ms, 0.5), "p95_ms": _pct(emb_ms, 0.95), "primary": emb_primary},
690:             "node": node,
691:         }
692: 
693:     def aggregate(self, now: float):
694:         """把已經收完的 5 分鐘桶（桶結束 + 60 秒 ≤ 現在）各算一筆寫進 agg_5m；只算這次啟動以後的桶，沒資料的時段留空（網頁畫斷線）。"""
695:         c = self.db()
696:         if self._last_agg is None:
697:             r = c.execute("SELECT max(ts) FROM agg_5m").fetchone()
698:             start = _bucket(self.started_at or now)
699:             self._last_agg = max(r[0], start - 300) if r and r[0] is not None else start - 300
700:         b = self._last_agg + 300
701:         n = 0
702:         while b + 300 + 60 <= now and n < 12:
703:             c.execute("INSERT OR REPLACE INTO agg_5m (ts, data) VALUES (?, ?)", (b, json.dumps(self._agg_bucket(b), ensure_ascii=False)))
704:             self._last_agg = b
705:             b += 300
706:             n += 1
707:         if n:
708:             c.commit()
709:             with self._cache_lock:
710:                 self._cache.clear()
711: 
712:     def take_snapshot(self, now: float):
713:         snap = self.snapshot_fn() or {}
714:         self.db().execute("INSERT OR REPLACE INTO snapshot_5m (ts, totals, inbox) VALUES (?, ?, ?)",
715:                           (_bucket(now), json.dumps(snap.get("totals") or {}, ensure_ascii=False),
716:                            json.dumps(snap.get("inbox") or {}, ensure_ascii=False)))
717:         self.db().commit()
718: 
719:     def cleanup(self, now: float):
720:         c = self.db()
721:         raw_cut, agg_cut = now - RAW_DAYS * 86400, now - AGG_DAYS * 86400
722:         for table in ("calls_raw", "mcp_err_raw", "emb_raw", "node_1m"):
723:             c.execute(f"DELETE FROM {table} WHERE ts < ?", (raw_cut,))
724:         for table in ("agg_5m", "writes_5m", "snapshot_5m"):
725:             c.execute(f"DELETE FROM {table} WHERE ts < ?", (agg_cut,))
726:         c.commit()
727:         try:
728:             c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
729:         except sqlite3.Error:
730:             pass
731: 
732:     def rollup_daily(self, now: float):
733:         """每日彙總永久保留：把昨天（當地時間）以前還沒做的日子各併成一筆（一次最多 7 天）。"""
734:         c = self.db()
735:         today = _day_start(now)
736:         done = {r[0] for r in c.execute("SELECT day FROM agg_1d").fetchall()}
737:         day = today - 86400
738:         n = 0
739:         while n < 7 and day > now - AGG_DAYS * 86400:
740:             key = _local_day(day + 1)
741:             if key not in done:
742:                 blobs = [json.loads(r[0]) for r in c.execute("SELECT data FROM agg_5m WHERE ts >= ? AND ts < ?", (day, day + 86400)).fetchall()]
743:                 if blobs:
744:                     w = c.execute("SELECT coalesce(sum(add_n),0), coalesce(sum(upd_n),0), coalesce(sum(del_n),0) FROM writes_5m WHERE ts >= ? AND ts < ?",
745:                                   (day, day + 86400)).fetchone()
746:                     data = _merge(blobs)
747:                     data["writes"] = {"add": w[0], "update": w[1], "delete": w[2]}
748:                     c.execute("INSERT OR REPLACE INTO agg_1d (day, ts, data) VALUES (?, ?, ?)", (key, day, json.dumps(data, ensure_ascii=False)))
749:                     n += 1
750:             day -= 86400
751:         c.commit()
752: 
753:     # ---- 每晚考題 ----
754:     def eval_window(self) -> tuple:
755:         raw = os.environ.get("MONITOR_EVAL_WINDOW", "0-6")
756:         try:
757:             a, b = raw.split("-")
758:             return int(a), int(b)
759:         except ValueError:
760:             return 0, 6
761: 
762:     def maybe_eval(self, now: float):
763:         if not self.search_fn or self._eval_running:
764:             return
765:         local = dt.datetime.fromtimestamp(now, TZ)
766:         a, b = self.eval_window()
767:         if not (a <= local.hour < b):
768:             return
769:         day = local.strftime("%Y-%m-%d")
770:         if day == self._eval_skip_day:
771:             return
772:         r = self.db().execute("SELECT started, finished FROM eval_daily WHERE day = ?", (day,)).fetchone()
773:         if r and (r[1] is not None or (r[0] and now - r[0] < 3 * 3600)):
774:             return  # 今天跑完了，或 3 小時內剛開始跑（例如容器重啟前那一次）
775:         if not os.path.isfile(self.questions):
776:             self._eval_skip_day = day
777:             _log(f"考題題庫不存在，今天略過：{self.questions}")
778:             return
779:         try:
780:             import monitor_eval  # 考題模組由另一個檔提供；缺了就略過
781:         except Exception as e:
782:             self._eval_skip_day = day
783:             _log(f"monitor_eval 載入失敗，今天略過：{type(e).__name__}: {e}")
784:             return
785:         self._eval_running = True
786:         self.db().execute("INSERT OR REPLACE INTO eval_daily (day, ts, started) VALUES (?, ?, ?)", (day, _day_start(now), now))
787:         self.db().commit()
788:         threading.Thread(target=self._run_eval, args=(monitor_eval, day, _day_start(now)), name="monitor-eval", daemon=True).start()
789: 
790:     def _run_eval(self, mod, day: str, day_ts: int):
791:         _log(f"每晚考題開始（{day}）")
792:         c = None
793:         try:
794:             kw = dict(self.eval_setup_fn() or {}) if self.eval_setup_fn else {}
795:             res = mod.run_nightly(self.search_fn, self.questions, self.eval_sleep, **kw) or {}
796:             main = ("hit1", "hit5", "p50_ms", "p95_ms", "scored", "total", "skipped_missing")
797:             extra = {k: v for k, v in res.items() if k not in main}
798:             c = self.open()
799:             c.execute("UPDATE eval_daily SET ts = ?, hit1 = ?, hit5 = ?, p50_ms = ?, p95_ms = ?, scored = ?, total = ?, skipped_missing = ?,"
800:                       " extra = ?, finished = ?, error = NULL WHERE day = ?",
801:                       (day_ts, res.get("hit1"), res.get("hit5"), res.get("p50_ms"), res.get("p95_ms"), res.get("scored"), res.get("total"),
802:                        res.get("skipped_missing"), json.dumps(extra, ensure_ascii=False, default=str), time.time(), day))
803:             c.commit()
804:             _log(f"每晚考題完成（{day}）：hit@1 {res.get('hit1')}、hit@5 {res.get('hit5')}、p50 {res.get('p50_ms')} ms、"
805:                  f"可計分 {res.get('scored')}/{res.get('total')}、答案已刪 {res.get('skipped_missing')}、出錯 {res.get('errors')}")
806:         except Exception as e:
807:             _log(f"每晚考題失敗（{day}）：{type(e).__name__}: {e}")
808:             try:
809:                 c = c or self.open()
810:                 c.execute("UPDATE eval_daily SET finished = ?, error = ? WHERE day = ?", (time.time(), f"{type(e).__name__}: {e}"[:300], day))
811:                 c.commit()
812:             except Exception:
813:                 pass
814:         finally:
815:             if c is not None:
816:                 c.close()
817:             self._eval_running = False
818:             with self._cache_lock:
819:                 self._cache.clear()
820: 
821:     # ---- 白天抽考（random／idle）----
822:     @staticmethod
823:     def spot_cfg() -> dict:
824:         env = os.environ.get
825: 
826:         def rng(k, d):
827:             try:
828:                 a, b = (int(x) for x in env(k, d).split("-"))
829:                 if a < 0 or b < 0:
830:                     raise ValueError
831:                 return min(a, b), max(a, b)
832:             except ValueError:
833:                 return tuple(int(x) for x in d.split("-"))
834: 
835:         def hm(x):
836:             h, m = x.strip().split(":")
837:             return int(h) * 60 + int(m)
838: 
839:         try:
840:             lo, hi = (hm(x) for x in env("MONITOR_SPOT_WINDOW", "06:00-23:30").split("-"))
841:         except ValueError:
842:             lo, hi = 360, 1410
843:         lo = max(lo, 360)            # 離峰 00:00–05:59 一律不碰，設錯也一樣
844:         hi = min(hi, 23 * 60 + 45)   # 最晚 23:45 開考，一次約 1 分鐘，不會跨進 00:00
845: 
846:         def num(k, d, f=int):
847:             try:
848:                 return f(env(k, str(d)))
849:             except ValueError:
850:                 return d
851: 
852:         return {"on": env("MONITOR_SPOT_ON", "0") == "1", "lo": lo, "hi": hi,
853:                 "random": rng("MONITOR_SPOT_RANDOM", "2-4"), "idle": rng("MONITOR_SPOT_IDLE", "2-4"),
854:                 "n": num("MONITOR_SPOT_N", 20), "sleep": num("MONITOR_SPOT_SLEEP", 1.0, float), "gap": num("MONITOR_SPOT_GAP", 60),
855:                 "idle_calls": num("MONITOR_SPOT_IDLE_CALLS", 10), "idle_emb": num("MONITOR_SPOT_IDLE_EMB", 30),
856:                 "wait": num("MONITOR_SPOT_IDLE_WAIT", 180)}
857: 
858:     def spot_plan(self, now: float, cfg: dict) -> dict:
859:         """當天的預定表（存在 state，重啟不會重抽）：random 和 idle 各抽 2～4 個時間，任兩個至少隔 gap 分鐘。"""
860:         day = _local_day(now)
861:         plan = self._state("eval_spot_plan")
862:         if plan and plan.get("day") == day:
863:             return plan
864:         kinds = [k for k in SPOT_KINDS for _ in range(self.rand.randint(*cfg[k]))]
865:         self.rand.shuffle(kinds)
866:         lo, hi, gap = cfg["lo"], cfg["hi"], max(0, cfg["gap"])
867:         mins = None
868:         for _ in range(500):
869:             m = sorted(self.rand.randint(lo, hi) for _ in kinds)
870:             if all(b - a >= gap for a, b in zip(m, m[1:])):
871:                 mins = m
872:                 break
873:         if mins is None:  # 抽不到夠分散的就平均分
874:             step = (hi - lo) / max(1, len(kinds))
875:             mins = [int(lo + step * (i + 0.5)) for i in range(len(kinds))]
876:         d0 = _day_start(now)
877:         plan = {"day": day, "slots": [{"kind": k, "at": d0 + m * 60 + self.rand.randint(0, 59), "state": "wait"}
878:                                       for k, m in zip(kinds, mins)]}
879:         self._set_state("eval_spot_plan", plan)
880:         return plan
881: 
882:     def load_now(self, now: float) -> tuple:
883:         """近 10 分鐘有多忙：(人用工具呼叫數, EMB 閘道請求數)。輪詢和考題自己（monitor-eval）不算人用；EMB 探測本來就不進 emb_raw。"""
884:         c = self.db()
885:         calls = c.execute("SELECT count(*) FROM calls_raw WHERE ts >= ? AND poll = 0", (now - SPOT_LOAD_SEC,)).fetchone()[0]
886:         emb = c.execute("SELECT count(*) FROM emb_raw WHERE ts >= ?", (now - SPOT_LOAD_SEC,)).fetchone()[0]
887:         return int(calls), int(emb)
888: 
889:     def maybe_spot(self, now: float):
890:         cfg = self.spot_cfg()
891:         if not cfg["on"] or not self.search_fn or self._eval_running:
892:             return
893:         local = dt.datetime.fromtimestamp(now, TZ)
894:         if not (cfg["lo"] <= local.hour * 60 + local.minute <= cfg["hi"]):
895:             return
896:         plan = self.spot_plan(now, cfg)
897:         if not os.path.isfile(self.questions):
898:             return
899:         changed = False
900:         start = None
901:         for sl in plan["slots"]:
902:             if sl.get("state") != "wait" or now < sl["at"]:
903:                 continue
904:             calls, emb = self.load_now(now)
905:             if sl["kind"] == "idle":
906:                 if now - sl["at"] > cfg["wait"] * 60:
907:                     cur = self.db().execute(
908:                         "INSERT INTO eval_spot (kind, day, planned, finished, status, load_calls, load_emb, error)"
909:                         " VALUES ('idle', ?, ?, ?, 'skipped', ?, ?, ?)",
910:                         (plan["day"], sl["at"], now, calls, emb, f"等了 {cfg['wait']} 分鐘都不夠閒"))
911:                     sl.update(state="skipped", id=cur.lastrowid)
912:                     changed = True
913:                     continue
914:                 if calls > cfg["idle_calls"] or emb > cfg["idle_emb"]:
915:                     continue  # 還不夠閒，下一分鐘再看
916:             start = (sl, calls, emb)
917:             break
918:         if start is None:
919:             if changed:
920:                 self._set_state("eval_spot_plan", plan)
921:             return
922:         try:
923:             import monitor_eval
924:         except Exception as e:
925:             _log(f"monitor_eval 載入失敗，白天抽考略過：{type(e).__name__}: {e}")
926:             return
927:         sl, calls, emb = start
928:         seed = self.rand.randrange(2 ** 31)
929:         cur = self.db().execute(
930:             "INSERT INTO eval_spot (kind, day, planned, started, status, n, seed, load_calls, load_emb)"
931:             " VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?)", (sl["kind"], plan["day"], sl["at"], now, cfg["n"], seed, calls, emb))
932:         sl.update(state="started", id=cur.lastrowid)
933:         self._set_state("eval_spot_plan", plan)
934:         self.db().commit()
935:         self._eval_running = True
936:         threading.Thread(target=self._run_spot, args=(monitor_eval, cur.lastrowid, sl["kind"], cfg, seed),
937:                          name="monitor-eval-spot", daemon=True).start()
938: 
939:     def _run_spot(self, mod, rowid: int, kind: str, cfg: dict, seed: int):
940:         c = None
941:         try:
942:             kw = dict(self.eval_setup_fn() or {}) if self.eval_setup_fn else {}
943:             kw.pop("log", None)  # 小份考題不印進度
944:             _, qs = mod.load_questions(self.questions)
945:             pick = sorted(random.Random(seed).sample(range(len(qs)), min(max(1, cfg["n"]), len(qs))))
946:             res = mod.run_nightly(self.search_fn, self.questions, cfg["sleep"], pick=pick, max_sec=900, **kw) or {}
947:             main = ("hit1", "hit5", "p50_ms", "p95_ms", "scored", "total", "skipped_missing")
948:             extra = {k: v for k, v in res.items() if k not in main}
949:             c = self.open()
950:             c.execute("UPDATE eval_spot SET status = 'done', hit1 = ?, hit5 = ?, p50_ms = ?, p95_ms = ?, scored = ?, total = ?,"
951:                       " skipped_missing = ?, extra = ?, finished = ? WHERE id = ?",
952:                       (res.get("hit1"), res.get("hit5"), res.get("p50_ms"), res.get("p95_ms"), res.get("scored"), res.get("total"),
953:                        res.get("skipped_missing"), json.dumps(extra, ensure_ascii=False, default=str), time.time(), rowid))
954:             c.commit()
955:             _log(f"白天抽考完成（{kind}）：hit@1 {res.get('hit1')}、hit@5 {res.get('hit5')}、可計分 {res.get('scored')}/{res.get('total')}、"
956:                  f"花 {res.get('elapsed_sec')} 秒")
957:         except Exception as e:
958:             _log(f"白天抽考失敗（{kind}）：{type(e).__name__}: {e}")
959:             try:
960:                 c = c or self.open()
961:                 c.execute("UPDATE eval_spot SET status = 'error', finished = ?, error = ? WHERE id = ?",
962:                           (time.time(), f"{type(e).__name__}: {e}"[:300], rowid))
963:                 c.commit()
964:             except Exception:
965:                 pass
966:         finally:
967:             if c is not None:
968:                 c.close()
969:             self._eval_running = False
970:             with self._cache_lock:
971:                 self._cache.clear()
972: 
973:     @staticmethod
974:     def _node_last_seen(c, key, up, ts):
975:         saved = c.execute("SELECT v FROM state WHERE k = ?", ("node_last_seen:" + key,)).fetchone()
976:         if saved:
977:             return json.loads(saved[0])
978:         # 舊 DB 尚未保存成功時間：在線時 ts 是成功證據，否則只用保留的成功探測。
979:         if up and ts is not None:
980:             return ts
981:         return c.execute("SELECT max(ts) FROM node_1m WHERE node = ? AND up = 1", (key,)).fetchone()[0]
982: 
983:     # ---- 輸出 ----
984:     def series(self, rng: str = "24h") -> dict:
985:         rng = rng if rng in STEP else "24h"
986:         with self._cache_lock:
987:             hit = self._cache.get(rng)
988:             if hit and self.now() - hit[0] < 30 and (hit[2] is None or self.now() <= hit[2]):
989:                 return hit[1]
990:         out, stale_at = self._series(rng)
991:         with self._cache_lock:
992:             self._cache[rng] = (self.now(), out, stale_at)
993:         return out
994: 
995:     def _series(self, rng: str) -> tuple[dict, float | None]:
996:         now = self.now()
997:         step, span = STEP[rng], SPAN[rng]
998:         c = sqlite3.connect(f"file:{urllib.parse.quote(self.db_path)}?mode=ro", uri=True, timeout=10) if os.path.isfile(self.db_path) else None
999:         try:
1000:             out = self._build(c, now, rng, step, span)
1001:             # 快取不能跨過任何節點的三輪期限；恰好三輪仍沿用探測結果。
1002:             row = c.execute("SELECT min(ts) FROM node_state WHERE ts >= ? AND up IS NOT NULL",
1003:                             (now - 3 * PROBE_INTERVAL,)).fetchone() if c is not None else None
1004:             stale_at = row[0] + 3 * PROBE_INTERVAL if row and row[0] is not None else None
1005:             return out, stale_at
1006:         finally:
1007:             if c is not None:
1008:                 c.close()
1009: 
1010:     def _build(self, c, now, rng, step, span) -> dict:
1011:         if step == 86400:
1012:             end = _day_start(now) + 86400  # 今天（當地）算進去
1013:         else:
1014:             end = _bucket(now - 60, 300) + 300 if step == 300 else _bucket(now, step) + step
1015:         t = list(range(end - span, end, step))
1016:         n = len(t)
1017:         nulls = lambda: [None] * n
1018:         out = {
1019:             "generated": _utc(now), "range": rng, "step_sec": step,
1020:             "summary": {
1021:                 "writes_24h": {"add": 0, "update": 0, "delete": 0},
1022:                 "calls_24h": {"total": 0, "human": 0, "poll": 0},
1023:                 "tool_ms_24h": {"p50": None, "p95": None},
1024:                 "search_ms_24h": {"p50": None, "p95": None},
1025:                 "emb_24h": {"calls": 0, "p50_ms": None, "p95_ms": None, "primary": None, "primary_share": None, "fallback": 0},
1026:                 "errors_24h": {"mcp": 0, "tool": 0, "emb": 0, "mcp_proto": 0},
1027:                 "totals": {}, "inbox": {},
1028:                 "eval": {"date": None, "hit1": None, "hit5": None, "p50_ms": None, "scored": None},  # 還沒考過就全是 null
1029:             },
1030:             "nodes": [],
1031:             "series": {
1032:                 "t": t,
1033:                 "writes": {"add": nulls(), "update": nulls(), "delete": nulls()},
1034:                 "calls": {"human": nulls(), "poll": nulls()},
1035:                 "calls_by_tool": {}, "calls_by_agent": {},
1036:                 "tool_ms": {"p50": nulls(), "p95": nulls()},
1037:                 "search_ms": {"p50": nulls(), "p95": nulls()},
1038:                 "emb": {"calls": nulls(), "p50_ms": nulls(), "p95_ms": nulls(), "primary_share": nulls()},
1039:                 "errors": {"mcp": nulls(), "tool": nulls(), "emb": nulls(), "mcp_proto": nulls()},
1040:                 "totals": {}, "node_ms": {},
1041:             },
1042:             "eval_daily": {"t": [], "hit1": [], "hit5": [], "p50_ms": [], "scored": []},
1043:             # 白天抽考：每次一個點，t 是開考時間（epoch 秒），kind 是 random／idle；近 90 天、只列考完的
1044:             "eval_spot": {"t": [], "kind": [], "hit1": [], "hit5": [], "p50_ms": [], "scored": [], "load_calls": [], "load_emb": []},
1045:         }
1046:         out["summary"]["eval_spot"] = {k: {"at": None, "hit1": None, "hit5": None, "scored": None, "today_planned": 0,
1047:                                            "today_done": 0, "today_skipped": 0} for k in SPOT_KINDS}
1048:         if c is None:
1049:             out["nodes"] = [{"key": key, "label": label, "up": False, "ms": None, "since": None,
1050:                              "state": "unknown", "last_seen": None, "slow_ms": self.slow_ms.get(key) or None,
1051:                              "rps": None, "req_1m": None} for key, label, _ in self.probes]
1052:             out["note"] = "監控資料庫還沒建立"
1053:             return out
1054:         idx = lambda ts: int((ts - t[0]) // step) if t[0] <= ts < end else None
1055:         S = out["series"]
1056:         # 5 分鐘彙總 → 桶
1057:         groups: list = [[] for _ in range(n)]
1058:         for ts, data in c.execute("SELECT ts, data FROM agg_5m WHERE ts >= ? AND ts < ? ORDER BY ts", (t[0], end)).fetchall():
1059:             i = idx(ts)
1060:             if i is not None:
1061:                 groups[i].append(json.loads(data))
1062:         tool_tot: dict = {}
1063:         agent_tot: dict = {}
1064:         merged = []
1065:         for i, g in enumerate(groups):
1066:             if not g:
1067:                 merged.append(None)
1068:                 continue
1069:             m = _merge(g)
1070:             merged.append(m)
1071:             S["calls"]["human"][i], S["calls"]["poll"][i] = m["calls"]["human"], m["calls"]["poll"]
1072:             S["tool_ms"]["p50"][i], S["tool_ms"]["p95"][i] = m["tool_ms"]["p50"], m["tool_ms"]["p95"]
1073:             S["search_ms"]["p50"][i], S["search_ms"]["p95"][i] = m["search_ms"]["p50"], m["search_ms"]["p95"]
1074:             S["emb"]["calls"][i], S["emb"]["p50_ms"][i], S["emb"]["p95_ms"][i] = m["emb"]["calls"], m["emb"]["p50_ms"], m["emb"]["p95_ms"]
1075:             S["emb"]["primary_share"][i] = round(m["emb"]["primary"] / m["emb"]["calls"], 3) if m["emb"]["calls"] else None
1076:             for k in ("mcp", "tool", "emb"):
1077:                 S["errors"][k][i] = m["errors"][k]
1078:             S["errors"]["mcp_proto"][i] = m["errors"].get("mcp_proto", 0)  # 舊的彙總沒有這個鍵
1079:             for k, v in m["by_tool"].items():
1080:                 tool_tot[k] = tool_tot.get(k, 0) + v
1081:             for k, v in m["by_agent"].items():
1082:                 agent_tot[k] = agent_tot.get(k, 0) + v
1083:             for key, d in m["node"].items():
1084:                 S["node_ms"].setdefault(key, nulls())[i] = round(d["ms_sum"] / d["ms_n"], 1) if d["ms_n"] else None
1085:         for field, totals in (("calls_by_tool", tool_tot), ("calls_by_agent", agent_tot)):
1086:             top = [k for k, _ in sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_N]]
1087:             rest = [k for k in totals if k not in top]
1088:             for k in top:
1089:                 S[field][k] = nulls()
1090:             if rest:
1091:                 S[field][OTHER] = nulls()
1092:             for i, m in enumerate(merged):
1093:                 if m is None:
1094:                     continue
1095:                 src = m["by_tool"] if field == "calls_by_tool" else m["by_agent"]
1096:                 for k in top:
1097:                     S[field][k][i] = src.get(k, 0)
1098:                 if rest:
1099:                     S[field][OTHER][i] = sum(src.get(k, 0) for k in rest)
1100:         # 寫入
1101:         for ts, a, u, d in c.execute("SELECT ts, add_n, upd_n, del_n FROM writes_5m WHERE ts >= ? AND ts < ?", (t[0], end)).fetchall():
1102:             i = idx(ts)
1103:             if i is None:
1104:                 continue
1105:             for k, v in (("add", a), ("update", u), ("delete", d)):
1106:                 S["writes"][k][i] = (S["writes"][k][i] or 0) + v
1107:         # 記憶總數（桶裡最後一次快照）
1108:         for ts, totals in c.execute("SELECT ts, totals FROM snapshot_5m WHERE ts >= ? AND ts < ? ORDER BY ts", (t[0], end)).fetchall():
1109:             i = idx(ts)
1110:             if i is None:
1111:                 continue
1112:             for k, v in (json.loads(totals) or {}).items():
1113:                 S["totals"].setdefault(k, nulls())[i] = v
1114:         # 24 小時摘要（從原始列算，百分位是精確的）
1115:         day0 = now - 86400
1116:         sm = out["summary"]
1117:         w = c.execute("SELECT coalesce(sum(add_n),0), coalesce(sum(upd_n),0), coalesce(sum(del_n),0) FROM writes_5m WHERE ts >= ?", (_bucket(day0),)).fetchone()
1118:         sm["writes_24h"] = {"add": w[0], "update": w[1], "delete": w[2]}
1119:         human = poll = 0
1120:         for is_poll, cnt in c.execute("SELECT poll, count(*) FROM calls_raw WHERE ts >= ? GROUP BY poll", (day0,)).fetchall():
1121:             if is_poll:
1122:                 poll += cnt
1123:             else:
1124:                 human += cnt
1125:         sm["calls_24h"] = {"total": human + poll, "human": human, "poll": poll}
1126:         ms_all = sorted(r[0] for r in c.execute("SELECT ms FROM calls_raw WHERE ts >= ?", (day0,)).fetchall())
1127:         sm["tool_ms_24h"] = {"p50": _pct(ms_all, 0.5), "p95": _pct(ms_all, 0.95)}
1128:         q = ",".join("?" * len(SEARCH_TOOLS)) or "''"
1129:         ms_s = sorted(r[0] for r in c.execute(f"SELECT ms FROM calls_raw WHERE ts >= ? AND tool IN ({q})", (day0, *SEARCH_TOOLS)).fetchall())
1130:         sm["search_ms_24h"] = {"p50": _pct(ms_s, 0.5), "p95": _pct(ms_s, 0.95)}
1131:         emb = c.execute("SELECT ms, ok, is_primary FROM emb_raw WHERE ts >= ?", (day0,)).fetchall()
1132:         emb_ms = sorted(ms for ms, ok, _ in emb if ok)
1133:         emb_ok = len(emb_ms)
1134:         emb_pri = sum(1 for _, ok, p in emb if ok and p)
1135:         sm["emb_24h"] = {"calls": emb_ok, "p50_ms": _pct(emb_ms, 0.5), "p95_ms": _pct(emb_ms, 0.95), "primary": self.primary(c),
1136:                          "primary_share": round(emb_pri / emb_ok, 3) if emb_ok else None, "fallback": emb_ok - emb_pri}
1137:         sm["errors_24h"] = {
1138:             "mcp": c.execute("SELECT count(*) FROM mcp_err_raw WHERE ts >= ? AND status != ?", (day0, PROTO_STATUS)).fetchone()[0],
1139:             "mcp_proto": c.execute("SELECT count(*) FROM mcp_err_raw WHERE ts >= ? AND status = ?", (day0, PROTO_STATUS)).fetchone()[0],
1140:             "tool": c.execute("SELECT count(*) FROM calls_raw WHERE ts >= ? AND ok = 0", (day0,)).fetchone()[0],
1141:             "emb": sum(1 for _, ok, _ in emb if not ok),
1142:         }
1143:         snap = c.execute("SELECT totals, inbox FROM snapshot_5m ORDER BY ts DESC LIMIT 1").fetchone()
1144:         if snap:
1145:             sm["totals"], sm["inbox"] = json.loads(snap[0]) or {}, json.loads(snap[1]) or {}
1146:         # 節點現況：state 四種＝up 正常／slow 慢（在線但超過 slow_ms）／down 不通／unknown 不明（超過三輪沒結果）
1147:         rr = c.execute("SELECT v FROM state WHERE k = 'node_rps'").fetchone()
1148:         rr = json.loads(rr[0]) if rr else {}
1149:         if not rr or rr.get("ts") is None or now - rr["ts"] > 3 * PROBE_INTERVAL:
1150:             rr = {}  # 太久沒數（或沒數過）：不拿舊數字充數
1151:         win = rr.get("win") or RPS_WIN
1152: 
1153:         def rps(key):
1154:             req = (rr.get("n") or {}).get(key)
1155:             return (round(req / win, 2), req) if req is not None else (None, None)
1156: 
1157:         for key, label, up, since, ms, ts, note in c.execute("SELECT node, label, up, since, ms, ts, note FROM node_state ORDER BY rowid").fetchall():
1158:             last_seen = self._node_last_seen(c, key, up, ts)
1159:             state = "unknown" if ts is None or now - ts > 3 * PROBE_INTERVAL or up is None else ("up" if up else "down")
1160:             slow = self.slow_ms.get(key) or None
1161:             if state == "up" and slow and ms is not None and ms > slow:
1162:                 state = "slow"
1163:             r, req = rps(key)
1164:             out["nodes"].append({"key": key, "label": label, "up": bool(up), "ms": ms, "since": _utc(since) if since else None,
1165:                                  "state": state, "last_seen": _utc(last_seen) if last_seen is not None else None,
1166:                                  "slow_ms": slow, "rps": r, "req_1m": req})
1167:         known = {node["key"] for node in out["nodes"]}
1168:         for key, label, _ in self.probes:
1169:             if key not in known:
1170:                 r, req = rps(key)
1171:                 out["nodes"].append({"key": key, "label": label, "up": False, "ms": None, "since": None,
1172:                                      "state": "unknown", "last_seen": None, "slow_ms": self.slow_ms.get(key) or None,
1173:                                      "rps": r, "req_1m": req})
1174:         # 每晚考題
1175:         rows = c.execute("SELECT day, ts, hit1, hit5, p50_ms, p95_ms, scored, total, error FROM eval_daily WHERE finished IS NOT NULL"
1176:                          " ORDER BY day DESC LIMIT 90").fetchall()
1177:         for day, ts, h1, h5, p50, p95, scored, total, err in reversed(rows):
1178:             if err or h1 is None:
1179:                 continue
1180:             ed = out["eval_daily"]
1181:             ed["t"].append(ts)
1182:             ed["hit1"].append(h1)
1183:             ed["hit5"].append(h5)
1184:             ed["p50_ms"].append(p50)
1185:             ed["scored"].append(scored)
1186:         for day, ts, h1, h5, p50, p95, scored, total, err in rows:
1187:             if err or h1 is None:
1188:                 continue
1189:             sm["eval"] = {"date": day, "hit1": h1, "hit5": h5, "p50_ms": p50, "scored": scored}
1190:             break
1191:         # 白天抽考
1192:         es = out["eval_spot"]
1193:         for ts, kind, h1, h5, p50, scored, lc, le in c.execute(
1194:                 "SELECT started, kind, hit1, hit5, p50_ms, scored, load_calls, load_emb FROM eval_spot"
1195:                 " WHERE status = 'done' AND hit1 IS NOT NULL AND started >= ? ORDER BY started", (now - 90 * 86400,)).fetchall():
1196:             for k, v in (("t", int(ts)), ("kind", kind), ("hit1", h1), ("hit5", h5), ("p50_ms", p50), ("scored", scored),
1197:                          ("load_calls", lc), ("load_emb", le)):
1198:                 es[k].append(v)
1199:             if kind in sm["eval_spot"]:
1200:                 sm["eval_spot"][kind].update(at=_utc(ts), hit1=h1, hit5=h5, scored=scored)
1201:         today = _local_day(now)
1202:         for kind, status, n in c.execute("SELECT kind, status, count(*) FROM eval_spot WHERE day = ? GROUP BY kind, status", (today,)).fetchall():
1203:             key = {"done": "today_done", "skipped": "today_skipped"}.get(status)
1204:             if kind in sm["eval_spot"] and key:
1205:                 sm["eval_spot"][kind][key] += n
1206:         plan = c.execute("SELECT v FROM state WHERE k = 'eval_spot_plan'").fetchone()
1207:         p = json.loads(plan[0]) if plan else {}
1208:         if (p or {}).get("day") == today:
1209:             for sl in p.get("slots") or []:
1210:                 if sl.get("kind") in sm["eval_spot"]:
1211:                     sm["eval_spot"][sl["kind"]]["today_planned"] += 1
1212:         return out
1213: 
1214: 
1215: def _wavg(pairs):
1216:     """[(值, 權重)] 加權平均；沒有有效值回 None。"""
1217:     tot = sum(w for v, w in pairs if v is not None and w)
1218:     if not tot:
1219:         vals = [v for v, _ in pairs if v is not None]
1220:         return round(sum(vals) / len(vals), 1) if vals else None
1221:     return round(sum(v * w for v, w in pairs if v is not None and w) / tot, 1)
1222: 
1223: 
1224: def _merge(blobs: list) -> dict:
1225:     """好幾個 5 分鐘桶併成一個（7 天用 1 小時、30 天用 1 天）：次數相加；百分位用呼叫數加權平均（近似值）。"""
1226:     if len(blobs) == 1:
1227:         b = blobs[0]
1228:         return {**b, "node": {k: dict(v) for k, v in b.get("node", {}).items()}}
1229:     out = {"calls": {"human": 0, "poll": 0}, "by_tool": {}, "by_agent": {}, "errors": {"mcp": 0, "tool": 0, "emb": 0, "mcp_proto": 0},
1230:            "emb": {"calls": 0, "primary": 0}, "node": {}}
1231:     tp50, tp95, sp50, sp95, ep50, ep95 = [], [], [], [], [], []
1232:     tn = sn = 0
1233:     for b in blobs:
1234:         out["calls"]["human"] += b["calls"]["human"]
1235:         out["calls"]["poll"] += b["calls"]["poll"]
1236:         for k, v in b.get("by_tool", {}).items():
1237:             out["by_tool"][k] = out["by_tool"].get(k, 0) + v
1238:         for k, v in b.get("by_agent", {}).items():
1239:             out["by_agent"][k] = out["by_agent"].get(k, 0) + v
1240:         for k in ("mcp", "tool", "emb", "mcp_proto"):
1241:             out["errors"][k] += b["errors"].get(k, 0)
1242:         n = b["tool_ms"].get("n", b["calls"]["human"] + b["calls"]["poll"])
1243:         tp50.append((b["tool_ms"]["p50"], n))
1244:         tp95.append((b["tool_ms"]["p95"], n))
1245:         tn += n
1246:         m = b["search_ms"].get("n", 0)
1247:         sp50.append((b["search_ms"]["p50"], m))
1248:         sp95.append((b["search_ms"]["p95"], m))
1249:         sn += m
1250:         ec = b["emb"]["calls"]
1251:         out["emb"]["calls"] += ec
1252:         out["emb"]["primary"] += b["emb"]["primary"]
1253:         ep50.append((b["emb"]["p50_ms"], ec))
1254:         ep95.append((b["emb"]["p95_ms"], ec))
1255:         for key, d in b.get("node", {}).items():
1256:             o = out["node"].setdefault(key, {"n": 0, "up": 0, "ms_n": 0, "ms_sum": 0.0})
1257:             for f in ("n", "up", "ms_n", "ms_sum"):
1258:                 o[f] += d.get(f, 0)
1259:     out["tool_ms"] = {"p50": _wavg(tp50), "p95": _wavg(tp95), "n": tn}
1260:     out["search_ms"] = {"p50": _wavg(sp50), "p95": _wavg(sp95), "n": sn}
1261:     out["emb"].update(p50_ms=_wavg(ep50), p95_ms=_wavg(ep95))
1262:     return out
1263: 
1264: 
1265: # ───────────────────────── 節點探測函式 ─────────────────────────
1266: 
1267: def probe_http(url: str, timeout: float = 3.0, ok_status=None, headers=None):
1268:     """GET 一個網址；回 (up, ms, note)。ok_status 不給就只要有回應（<500）都算活著。"""
1269:     def fn():
1270:         if httpx is None:
1271:             return False, None, "沒有 httpx"
1272:         t0 = time.perf_counter()
1273:         r = httpx.get(url, timeout=timeout, headers=headers or {})
1274:         ms = round((time.perf_counter() - t0) * 1000, 1)
1275:         up = (r.status_code == ok_status) if ok_status else r.status_code < 500
1276:         return up, ms, f"HTTP {r.status_code}"
1277:     return fn
1278: 
1279: 
1280: def probe_embedding(url: str, model: str, timeout: float = 8.0):
1281:     """真的打一句 embedding 到閘道，記耗時與 X-Emb-Backend（帶 X-Monitor-Probe 標頭，access log 會把它排除在真實流量外）。"""
1282:     def fn():
1283:         if httpx is None:
1284:             return False, None, "沒有 httpx"
1285:         t0 = time.perf_counter()
1286:         r = httpx.post(url.rstrip("/") + "/v1/embeddings", json={"model": model, "input": ["監控探測"]},
1287:                        headers={"X-Monitor-Probe": "1"}, timeout=timeout)
1288:         ms = round((time.perf_counter() - t0) * 1000, 1)
1289:         backend = r.headers.get("x-emb-backend", "")
1290:         return r.status_code == 200, ms, backend or f"HTTP {r.status_code}"
1291:     return fn
1292: 
1293: 
1294: def probe_tcp(host: str, port: int, timeout: float = 3.0):
1295:     def fn():
1296:         t0 = time.perf_counter()
1297:         with socket.create_connection((host, port), timeout=timeout):
1298:             pass
1299:         return True, round((time.perf_counter() - t0) * 1000, 1), ""
1300:     return fn
1301: 
1302: 
1303: def pg_host_port(dsn: str):
1304:     """DATABASE_URL → (host, port)；看不懂回 None。"""
1305:     try:
1306:         u = urllib.parse.urlsplit(dsn)
1307:         if u.hostname:
1308:             return u.hostname, u.port or 5432
1309:     except ValueError:
1310:         pass
1311:     return None
1312: 
1313: 
1314: def emb_probe_keys(servers: list) -> list:
1315:     """emb.conf 的 server 清單 → [(節點 key, 標籤, host:port)]；探測和每秒請求數用同一套 key。"""
1316:     out, nb = [], 0
1317:     for s in servers:
1318:         if s["backup"]:
1319:             nb += 1
1320:             out.append((f"emb-backup{nb if nb > 1 else ''}", f"EMB 備援 {s['addr']}", s["addr"]))
1321:         else:
1322:             out.append(("emb-primary", f"EMB 主節點 {s['addr']}", s["addr"]))
1323:     return out
1324: 
1325: 
1326: def default_probes(collector: "Collector", emb_url: str = "", emb_model: str = "", mem0_url: str = "", pg_dsn: str = "") -> list:
1327:     """照環境組出探測清單：EMB 閘道、emb.conf 裡每個上游、mem0-api、資料庫、自己。"""
1328:     probes = []
1329:     if emb_url:
1330:         probes.append(("emb-gw", "EMB 閘道", probe_embedding(emb_url, emb_model)))
1331:     for key, label, addr in emb_probe_keys(collector.emb_servers()):
1332:         probes.append((key, label, probe_http(f"http://{addr}/v1/models")))
1333:     if mem0_url:
1334:         probes.append(("mem0-api", "mem0-api", probe_http(mem0_url.rstrip("/") + "/")))
1335:     hp = pg_host_port(pg_dsn) if pg_dsn else None
1336:     if not hp and os.environ.get("MONITOR_PG_ADDR", "").strip():  # 用 mem0 儲存層時沒有 DATABASE_URL，另外指定 host:port
1337:         host, _, port = os.environ["MONITOR_PG_ADDR"].strip().rpartition(":")
1338:         hp = (host, int(port)) if host and port.isdigit() else None
1339:     if hp:
1340:         probes.append(("postgres", "資料庫", probe_tcp(hp[0], hp[1])))
1341:     # RNK 重排序（server.py 搜尋用的 llama-server）和 LAYA 客服分類（選配）：2.16.2 使用者要在節點列看到這兩台。
1342:     # 網址照 server.py 同一個環境變數與預設值；設成 off 就不探測
1343:     for key, label, env, default in (("rerank", "RNK 重排序", "MONITOR_RERANK_URL", (os.environ.get("MEM0_RERANK_URL", "") if os.environ.get("MEM0_RERANK_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on") else "")),
1344:                                      ("laya", "LAYA 客服分類", "MONITOR_LAYA_URL", os.environ.get("LAYA_URL", ""))):
1345:         url = (os.environ.get(env, "").strip() or default).rstrip("/")
1346:         if url and url.lower() != "off":
1347:             addr = urllib.parse.urlsplit(url).netloc or url
1348:             probes.append((key, f"{label} {addr}", probe_http(url + "/health", timeout=3.0, ok_status=200)))
1349:     # LAYA 分「慢」：/health 平常從伺服器本機量到約 30 毫秒，超過門檻算慢（只是提醒，不算不通）
1350:     try:
1351:         laya_slow = float(os.environ.get("MONITOR_LAYA_SLOW_MS", "500") or 0)
1352:     except ValueError:
1353:         laya_slow = 500.0
1354:     if laya_slow > 0 and any(p[0] == "laya" for p in probes):
1355:         collector.slow_ms["laya"] = laya_slow
1356:     probes.append(("mem0-mcp", "圓桌 MCP", probe_http(SELF_URL + "/health", ok_status=200)))
1357:     return probes
1358: 
1359: 
1360: # ───────────────────────── 給 server.py 用的單例 ─────────────────────────
1361: 
1362: COLLECTOR = Collector()
1363: 
1364: 
1365: def start(search_fn=None, snapshot_fn=None, emb_url: str = "", emb_model: str = "", mem0_url: str = "", pg_dsn: str = "",
1366:           eval_setup_fn=None):
1367:     """啟動背景執行緒（server.py 的 __main__ 呼叫）。任何錯都只記 log、回 None。"""
1368:     try:
1369:         COLLECTOR.search_fn = search_fn
1370:         COLLECTOR.eval_setup_fn = eval_setup_fn
1371:         COLLECTOR.snapshot_fn = snapshot_fn
1372:         COLLECTOR.probes = default_probes(COLLECTOR, emb_url, emb_model, mem0_url, pg_dsn)
1373:         return COLLECTOR.start()
1374:     except Exception as e:
1375:         _log(f"啟動失敗，監控停用：{type(e).__name__}: {e}")
1376:         return None
1377: 
1378: 
1379: def series(rng: str = "24h") -> dict:
1380:     return COLLECTOR.series(rng)
```
