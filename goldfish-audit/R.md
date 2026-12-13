# 盲審包裹 R：自動考題與診斷

你是「金魚」審查員：你對這個專案一無所知，也不該知道。只根據下面的說明和程式碼判斷，不要猜測包裹外的東西。

## 這塊在做什麼（由設計者寫的需求）
監控的一部分：每晚拿題庫考搜尋品質並記分；diagnostics 收集診斷資訊。期望：沒題庫時安靜跳過、分數算法合理、診斷輸出不洩漏密碼或權杖。

## 請回答
1. 第一行寫 `判定：PASS` 或 `判定：FAIL`（有任何「嚴重」或「中」等級的洞就 FAIL）。
2. 一張洞表：| # | 等級（嚴重/中/小） | 位置（檔名:行號） | 問題（白話一句） | 會造成什麼後果 | 建議修法（一句） |
3. 只列你有把握、能在下面程式碼裡指出行號的問題；猜測的放最後「不確定」段，最多 3 條。
4. 不要評論風格、命名、註解語言。

## 程式碼

### server/monitor_eval.py（第 1–225 行）
```
1: """每晚考題（監控網頁的「命中率乙」）：拿固定的 1,020 題題庫，走正式的搜尋路徑一題一題問，
2: 算 hit@1、hit@5 和搜尋耗時 p50／p95，結果交給後端寫進 metrics.db 的 eval_daily。
3: 
4: 題庫 eval/questions.json（由千題考試（題庫自備）轉出，對 2026-10-21 匯出的記憶）：
5:     {"user_id": "roundtable", "n": 1020, "questions": [{"q": 題目, "a": 答案記憶 id, "style": plain|desc|code, "alt": [近似重複的 id]}]}
6:     每題的標準答案是「出題的那一則記憶」的 id（嚴格算法，報告主表用的就是這個）；36 題另有 alt（內容近似重複、
7:     cosine>=0.9 的另一則），寬鬆算法也算對，只放在 hit5_loose 給人參考，主指標不用。
8: 
9: 後端怎麼包 search_fn（server.py「# ── 監控 ──」那段照這樣寫）：
10:     import monitor_eval
11: 
12:     def _eval_search(query: str, user_id: str, limit: int) -> list:
13:         # 題庫全部在 roundtable 區，也就是 server.USER_ID；memory_search 預設就只搜這一區（不帶 messages、不帶篩選），
14:         # 所以 user_id 只拿來核對，不用傳進去。memory_search 是 @mcp.tool() 包的，FastMCP 會把原函式原樣回傳，直接呼叫就是正式路徑：
15:         # STORE.search（向量）＋ _kw_scores（關鍵字）＋ TYPE_ADJ（類型微調），回傳每則精簡版 dict，裡面有 "id"。
16:         if user_id != USER_ID:
17:             raise ValueError(f"題庫的區 {user_id!r} 不是 {USER_ID!r}")
18:         return memory_search(query, limit=limit)
19: 
20:     # 「答案已不存在」怎麼判斷：開跑前列一次整區拿現存 id 集合（一次呼叫，不用 1,020 次 get）
21:     ids = {m.get("id") for m in _list_uid(USER_ID)}
22:     # 或者給 exists_fn=lambda mid: STORE.get(mid) is not None（每題多一次 get，較慢但不用先列整區）
23:     tok = current_agent.set("monitor-eval")   # 呼叫紀錄看得出是考題在跑，不是人用；後端統計時可把這個 agent 排除
24:     try:
25:         r = monitor_eval.run_nightly(_eval_search, monitor_eval.DEFAULT_QUESTIONS, sleep_sec=0.2, existing_ids=ids)
26:     finally:
27:         current_agent.reset(tok)
28:     # r 的欄位見 run_nightly 的說明；hit1／hit5 是 0～1 的比例，沒有可計分題時是 None（API 回 null，網頁畫斷線）
29: 
30:     Dockerfile 的 COPY 要多帶 monitor_eval.py 和 eval/questions.json（現在只 COPY server.py experience_store.py store.py）。
31:     要在背景執行緒跑（當地 00:00–06:00 之間挑一個時間），不要擋到工具呼叫；run_nightly 本身是同步、單執行緒、一次一題。
32: 
33: 節流與時間估算：
34:     一次一題、題間 sleep_sec（預設 0.2 秒）。正式 memory_search 每題約 0.1～0.3 秒（10/19 量過中位 95.5 ms；
35:     關鍵字比對每 30 秒重列一次整區，約 3,000 則時多 0.1～0.2 秒），所以 1,020 題約 1,020 × (0.2 + 0.2) ≈ 7 分鐘；
36:     就算每題慢到 1 秒也只要 20 分鐘，遠低於 6 小時。max_sec（預設 5 小時）是保險：超過就停、結果標 aborted。
37:     EMB 主節點每題只算一句向量，跟一個人慢慢搜一樣，不會滿載。
38: 
39: 錯誤處理：
40:     每一題的 search_fn／exists_fn 例外都接住、記進 errors、該題不計分，整輪不中斷；
41:     連續錯 MAX_CONSEC_ERRORS 題（服務多半掛了）就提早停，省得整晚打一台壞掉的服務。
42: """
43: import datetime as dt
44: import json
45: import math
46: import os
47: import time
48: import traceback
49: 
50: DEFAULT_QUESTIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "eval", "questions.json")
51: TOP_K = 5                 # 每題向 search_fn 要幾則：hit@5 只看前 5
52: MAX_CONSEC_ERRORS = 25    # 連續錯這麼多題就提早停
53: STYLES = ("plain", "desc", "code")
54: 
55: 
56: def load_questions(path: str) -> tuple:
57:     """讀題庫，回 (user_id, [題目 dict])。題目至少要有 q 和 a；壞掉的題直接丟 ValueError（寧可整輪不跑也不要悄悄算錯）。"""
58:     with open(path, encoding="utf-8") as f:
59:         data = json.load(f)
60:     if isinstance(data, list):  # 也接受純陣列
61:         data = {"questions": data}
62:     qs = data.get("questions") or []
63:     uid = data.get("user_id") or "roundtable"
64:     for i, q in enumerate(qs):
65:         if not isinstance(q, dict) or not q.get("q") or not q.get("a"):
66:             raise ValueError(f"題庫第 {i} 題缺 q 或 a：{q!r}")
67:     return uid, qs
68: 
69: 
70: def _norm(x) -> str:
71:     """結果的 id：接受 dict（取 "id"）或純字串；統一小寫、去空白，比對才不會因大小寫失誤。"""
72:     if isinstance(x, dict):
73:         x = x.get("id")
74:     return str(x or "").strip().lower()
75: 
76: 
77: def rank_of(result_ids: list, targets: set) -> int:
78:     """答案在結果裡排第幾（從 1 起算）；沒出現回 0。"""
79:     for i, rid in enumerate(result_ids, 1):
80:         if rid in targets:
81:             return i
82:     return 0
83: 
84: 
85: def _pct(vals: list, p: float):
86:     """最近秩百分位（跟壓測報告同一種算法）；空的回 None。"""
87:     if not vals:
88:         return None
89:     s = sorted(vals)
90:     k = min(len(s) - 1, max(0, math.ceil(p / 100.0 * len(s)) - 1))
91:     return round(s[k], 1)
92: 
93: 
94: def _now() -> str:
95:     return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
96: 
97: 
98: def run_nightly(search_fn, questions_path: str = DEFAULT_QUESTIONS, sleep_sec: float = 0.2, limit=None, *,
99:                 exists_fn=None, existing_ids=None, max_sec: float = 5 * 3600, log=None, pick=None) -> dict:
100:     """跑一輪考題。
101:     search_fn(query, user_id, limit) -> list[dict]：由後端包好的正式搜尋，每則至少有 "id"（也接受純 id 字串）。
102:     questions_path：題庫路徑。sleep_sec：題與題之間睡幾秒。limit：只跑前幾題（手動冒煙用），None＝全部。
103:     exists_fn(mid) -> bool 或 existing_ids（現存 id 的集合）：判斷答案記憶還在不在；都不給就不跳過任何題。
104:     max_sec：整輪時間上限，超過就停。log(msg)：進度訊息的出口（例如 print），None＝不印。
105:     pick：只考題庫裡這幾題（題號清單，從 0 起算；超出範圍的略過），給白天抽考用；None＝照 limit。先套 limit 再套 pick。
106: 
107:     回傳 dict：
108:       hit1、hit5    前 1／前 5 名命中的比例（0～1，四位小數；沒有可計分題時 None）
109:       p50_ms、p95_ms 每題搜尋耗時（只算 search_fn 那一段，不含 sleep；沒有成功的搜尋時 None）
110:       scored        可計分題數（搜尋成功且答案還存在）
111:       total         這輪嘗試的題數（limit 截後）
112:       skipped_missing 答案記憶已不存在而跳過的題數（不計分、不搜尋）
113:       started、finished  UTC 時間（ISO 8601）
114:       其餘參考欄位：errors（出錯的題數）、hit1_n／hit5_n（命中題數）、hit5_loose（近似重複也算對的前 5 命中比例）、
115:       by_style（各問法的 hit1／hit5／n）、not_run（提早停而沒跑到的題數）、aborted（提早停的原因，正常是 None）、
116:       missing_check（怎麼判斷答案不存在：existing_ids／exists_fn／none）、elapsed_sec、questions（題庫路徑）、user_id。
117:     """
118:     started = _now()
119:     t_start = time.monotonic()
120:     uid, qs = load_questions(questions_path)
121:     if limit is not None:
122:         qs = qs[: max(0, int(limit))]
123:     if pick is not None:
124:         qs = [qs[i] for i in pick if isinstance(i, int) and 0 <= i < len(qs)]
125:     if existing_ids is not None:
126:         existing = {str(i).strip().lower() for i in existing_ids if i}
127:         check = "existing_ids"
128:     elif exists_fn is not None:
129:         existing = None
130:         check = "exists_fn"
131:     else:
132:         existing = None
133:         check = "none"
134: 
135:     ranks = []          # (style, 嚴格名次, 寬鬆名次)
136:     times = []          # 每題 search_fn 耗時（毫秒）
137:     skipped = errors = consec = 0
138:     aborted = None
139:     done = 0
140:     for n, q in enumerate(qs, 1):
141:         if time.monotonic() - t_start >= max_sec:
142:             aborted = f"超過時間上限 {max_sec:.0f} 秒，停在第 {n - 1} 題"
143:             break
144:         if consec >= MAX_CONSEC_ERRORS:
145:             aborted = f"連續錯 {consec} 題，服務可能掛了，停在第 {n - 1} 題"
146:             break
147:         done = n
148:         ans = _norm(q["a"])
149:         alts = {_norm(x) for x in (q.get("alt") or []) if x}
150:         style = q.get("style") or "plain"
151:         qid = f"{ans[:8]}-{style}"
152:         try:
153:             if existing is not None:
154:                 missing = ans not in existing
155:             elif exists_fn is not None:
156:                 missing = not exists_fn(q["a"])
157:             else:
158:                 missing = False
159:         except Exception as e:  # 查存在與否本身出錯：當這題出錯，不當作「已刪」
160:             errors += 1
161:             consec += 1
162:             if log:
163:                 log(f"考題 {qid} 查答案是否存在時出錯：{type(e).__name__}: {e}")
164:             continue
165:         if missing:
166:             skipped += 1
167:             continue
168:         t0 = time.perf_counter()
169:         try:
170:             res = search_fn(q["q"], uid, TOP_K)
171:             ms = (time.perf_counter() - t0) * 1000.0
172:             ids = [_norm(r) for r in (res or [])][:TOP_K]
173:         except Exception as e:
174:             errors += 1
175:             consec += 1
176:             if log:
177:                 log(f"考題 {qid} 搜尋出錯：{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}")
178:             if sleep_sec > 0:
179:                 time.sleep(sleep_sec)
180:             continue
181:         consec = 0
182:         times.append(ms)
183:         ranks.append((style, rank_of(ids, {ans}), rank_of(ids, {ans} | alts)))
184:         if log and n % 200 == 0:
185:             log(f"考題進度 {n}/{len(qs)}，目前 hit@5 {sum(1 for _, r, _ in ranks if 0 < r <= 5)}/{len(ranks)}")
186:         if sleep_sec > 0:
187:             time.sleep(sleep_sec)
188: 
189:     scored = len(ranks)
190:     hit1_n = sum(1 for _, r, _ in ranks if r == 1)
191:     hit5_n = sum(1 for _, r, _ in ranks if 0 < r <= 5)
192:     loose5 = sum(1 for _, _, r in ranks if 0 < r <= 5)
193:     by_style = {}
194:     for s in STYLES:
195:         rs = [r for st, r, _ in ranks if st == s]
196:         if rs:
197:             by_style[s] = {"n": len(rs), "hit1": round(sum(1 for r in rs if r == 1) / len(rs), 4),
198:                            "hit5": round(sum(1 for r in rs if 0 < r <= 5) / len(rs), 4)}
199:     return {
200:         "hit1": round(hit1_n / scored, 4) if scored else None,
201:         "hit5": round(hit5_n / scored, 4) if scored else None,
202:         "p50_ms": _pct(times, 50),
203:         "p95_ms": _pct(times, 95),
204:         "scored": scored,
205:         "total": len(qs),
206:         "skipped_missing": skipped,
207:         "started": started,
208:         "finished": _now(),
209:         "errors": errors,
210:         "hit1_n": hit1_n,
211:         "hit5_n": hit5_n,
212:         "hit5_loose": round(loose5 / scored, 4) if scored else None,
213:         "by_style": by_style,
214:         "not_run": len(qs) - done,
215:         "aborted": aborted,
216:         "missing_check": check,
217:         "elapsed_sec": round(time.monotonic() - t_start, 1),
218:         "questions": questions_path,
219:         "user_id": uid,
220:     }
221: 
222: 
223: if __name__ == "__main__":  # 手動冒煙：python monitor_eval.py 只檢查題庫讀得進來，不打任何服務
224:     u, qq = load_questions(DEFAULT_QUESTIONS)
225:     print(f"題庫 {DEFAULT_QUESTIONS}：{len(qq)} 題，區 {u}")
```

### server/diagnostics.py（第 1–280 行）
```
1: """Opt-in bounded diagnostics. Never serialize queries, headers, arguments, or exception text.
2: 
3: Stage timers may nest: list_fetch/lock are part of keyword_ms, not extra time to add to it.
4: Only the top-level event is written. Offline tests can provide an in-memory sink.
5: """
6: from contextlib import contextmanager
7: import contextvars
8: import datetime
9: import functools
10: import json
11: import logging
12: from logging.handlers import RotatingFileHandler
13: import math
14: import os
15: from pathlib import Path
16: import queue
17: import threading
18: import time
19: import uuid
20: import httpx
21: 
22: ENABLED = os.environ.get('RT_DIAGNOSTICS', '0') == '1'
23: _current = contextvars.ContextVar('roundtable_diagnostic', default=None)
24: _queue = queue.Queue(maxsize=512)
25: _start_lock = threading.Lock()
26: _started = False
27: _sink = None
28: _dropped = 0
29: _TIMES = frozenset(('recall_ms', 'keyword_ms', 'list_fetch_ms', 'list_lock_wait_ms',
30:                     'write_lock_wait_ms', 'rerank_ms', 'worker_queue_ms'))
31: _CODES = frozenset(('OK', 'VERSION_CONFLICT', 'SESSION_SCOPE', 'INVALID_ARGUMENT',
32:                     'VALUE_ERROR', 'UPSTREAM_TIMEOUT', 'UPSTREAM_HTTP',
33:                     'UPSTREAM_CONNECT', 'CANCELLED', 'INTERNAL_EXCEPTION'))
34: 
35: 
36: def set_sink(sink):
37:     """Offline tests only; exceptions here must not affect the tool."""
38:     global _sink
39:     _sink = sink
40: 
41: 
42: def _write_loop():
43:     global _dropped
44:     logger = logging.Logger('roundtable.safe_diagnostics')
45:     logger.propagate = False
46:     handler = None
47:     while True:
48:         row = _queue.get()
49:         try:
50:             if handler is None:
51:                 path = Path(os.environ.get('MONITOR_DIR', '/metrics'))
52:                 # Same writable metrics directory as the existing service. No new path/mount.
53:                 handler = RotatingFileHandler(path / 'search-diagnostics.jsonl',
54:                     maxBytes=5 * 1024 * 1024, backupCount=3, encoding='utf8')
55:                 def failed(record):
56:                     global _dropped
57:                     _dropped += 1  # Never print captured locals/errors.
58:                 handler.handleError = failed
59:                 logger.addHandler(handler)
60:             logger.info(json.dumps(row, separators=(',', ':'), ensure_ascii=True))
61:         except Exception:
62:             _dropped += 1
63:         finally:
64:             _queue.task_done()
65: 
66: 
67: def _emit(row):
68:     global _started, _dropped
69:     if not ENABLED:
70:         return
71:     try:
72:         row['dropped_events'] = _dropped
73:         if _sink is not None:
74:             _sink(row)
75:             return
76:         with _start_lock:
77:             if not _started:
78:                 threading.Thread(target=_write_loop, daemon=True,
79:                                  name='roundtable-safe-diagnostics').start()
80:                 _started = True
81:         _queue.put_nowait(row)
82:     except Exception:
83:         _dropped += 1
84: 
85: 
86: def _is_httpx_instance(item, attr_name):
87:     cls = getattr(httpx, attr_name, None)
88:     try:
89:         return isinstance(item, cls)
90:     except TypeError:
91:         return False
92: 
93: 
94: def error_code(exc):
95:     """Classify the existing SDK cause chain, without emitting arbitrary error text."""
96:     if exc is None:
97:         return 'OK'
98:     chain, seen = [], set()
99:     while exc is not None and id(exc) not in seen and len(chain) < 8:
100:         seen.add(id(exc))
101:         chain.append(exc)
102:         exc = exc.__cause__ or exc.__context__
103:     for item in reversed(chain):
104:         if _is_httpx_instance(item, 'TimeoutException'):
105:             return 'UPSTREAM_TIMEOUT'
106:         if _is_httpx_instance(item, 'HTTPStatusError'):
107:             return 'UPSTREAM_HTTP'
108:         if _is_httpx_instance(item, 'ConnectError'):
109:             return 'UPSTREAM_CONNECT'
110:         if type(item).__name__ == 'ValidationError':
111:             return 'INVALID_ARGUMENT'
112:         if isinstance(item, ValueError):
113:             # Read only in RAM to recognize fixed server guard messages; never save this string.
114:             text = str(item)
115:             if 'base_version' in text or 'VERSION_CONFLICT' in text:
116:                 return 'VERSION_CONFLICT'
117:             if 'session=' in text or 'session 是對話串名稱' in text or '這不是寫給你的留言' in text or '不要替別串 ACK' in text:
118:                 return 'SESSION_SCOPE'
119:             return 'VALUE_ERROR'  # Unknown ValueError is not automatically a valid business rejection.
120:         if type(item).__name__ == 'CancelledError':
121:             return 'CANCELLED'
122:     return 'INTERNAL_EXCEPTION'
123: 
124: 
125: 
126: def exception_site(exc):
127:     """Only fixed server/store code locations; never exception text, paths, arguments or locals."""
128:     seen = set()
129:     found = 'UNKNOWN'
130:     while exc is not None and id(exc) not in seen and len(seen) < 8:
131:         seen.add(id(exc))
132:         tb = exc.__traceback__
133:         while tb is not None:
134:             code = tb.tb_frame.f_code
135:             name = code.co_filename.replace(chr(92), '/').rsplit('/', 1)[-1]
136:             func = code.co_name
137:             if name in ('server.py', 'store.py') and func.isascii() and func.replace('_', '').isalnum() and len(func) <= 64:
138:                 found = name[:-3] + '.' + func + ':' + str(tb.tb_lineno)
139:             tb = tb.tb_next
140:         exc = exc.__cause__ or exc.__context__
141:     return found
142: 
143: 
144: def begin(tool, admission):
145:     if not ENABLED:
146:         return None
147:     # Tool names are bounded identifiers; never accept an arbitrary string into a log.
148:     name = tool if isinstance(tool, str) and len(tool) <= 64 and tool.isascii() and tool.replace('_', '').isalnum() else 'UNKNOWN'
149:     row = {'kind': 'tool', 'tool': name, 'admission': admission, 'trace': uuid.uuid4().hex,
150:            'at': datetime.datetime.now(datetime.timezone.utc).isoformat()}
151:     state = {'row': row, 'start': time.perf_counter(), 'dispatch': None}
152:     token = _current.set(state)
153:     return state, token
154: 
155: 
156: def finish(handle, exc=None):
157:     if handle is None:
158:         return
159:     state, token = handle
160:     try:
161:         row = state['row']
162:         row['total_ms'] = round((time.perf_counter() - state['start']) * 1000, 3)
163:         row['error_code'] = error_code(exc)
164:         if exc is not None:
165:             row['exception_site'] = exception_site(exc)
166:         _emit(row)
167:     except Exception:
168:         pass  # Observability failure must not replace a successful result or the original exception.
169:     finally:
170:         try:
171:             _current.reset(token)
172:         except Exception:
173:             pass
174: 
175: 
176: def dispatch():
177:     state = _current.get()
178:     if state is not None:
179:         state['dispatch'] = time.perf_counter()
180: 
181: 
182: def elapsed(name, start):
183:     state = _current.get()
184:     if state is not None and name in _TIMES:
185:         value = max(0, (time.perf_counter() - start) * 1000)
186:         if math.isfinite(value):
187:             state['row'][name] = round(state['row'].get(name, 0) + value, 3)
188: 
189: 
190: def worker_started():
191:     state = _current.get()
192:     if state is not None and state['dispatch'] is not None:
193:         elapsed('worker_queue_ms', state['dispatch'])
194: 
195: 
196: def flag(name, code):
197:     state = _current.get()
198:     if state is not None and name in ('rerank_fallback', 'keyword_fallback') and code in _CODES:
199:         state['row'][name] = code
200: 
201: 
202: @contextmanager
203: def stage(name):
204:     start = time.perf_counter()
205:     try:
206:         yield
207:     finally:
208:         elapsed(name, start)
209: 
210: 
211: def timed(name):
212:     def deco(fn):
213:         @functools.wraps(fn)
214:         def call(*args, **kwargs):
215:             with stage(name):
216:                 return fn(*args, **kwargs)
217:         return call
218:     return deco
219: 
220: 
221: def direct_search(fn):
222:     @functools.wraps(fn)
223:     def call(*args, **kwargs):
224:         handle = begin('memory_search', 'DIRECT') if _current.get() is None else None
225:         error = None
226:         try:
227:             return fn(*args, **kwargs)
228:         except BaseException as exc:
229:             error = exc
230:             raise
231:         finally:
232:             finish(handle, error)
233:     return call
234: 
235: 
236: class TimedLock:
237:     def __init__(self, lock, name):
238:         self._lock, self._name = lock, name
239: 
240:     def __enter__(self):
241:         start = time.perf_counter()
242:         self._lock.acquire()
243:         elapsed(self._name, start)
244:         return self
245: 
246:     def __exit__(self, *args):
247:         self._lock.release()
248: 
249: 
250: def wrap_http(app, path):
251:     async def wrapped(scope, receive, send):
252:         if not ENABLED or scope.get('type') != 'http' or scope.get('path', '').rstrip('/') != path:
253:             return await app(scope, receive, send)
254:         status, prefix = 0, bytearray()
255:         headers = dict(scope.get('headers') or [])
256:         # Headers are inspected only for these fixed categories, never written.
257:         ua = headers.get(b'user-agent', b'').lower()[:160]
258:         family = next((name for marker, name in ((b'httpx', 'HTTPX'), (b'curl', 'CURL'),
259:             (b'chatgpt', 'CHATGPT'), (b'claude', 'CLAUDE'), (b'mozilla', 'BROWSER')) if marker in ua), 'OTHER')
260:         async def capture(message):
261:             nonlocal status
262:             if message.get('type') == 'http.response.start':
263:                 status = int(message['status'])
264:             elif message.get('type') == 'http.response.body' and status >= 400:
265:                 prefix.extend(message.get('body', b'')[:max(0, 512 - len(prefix))])
266:             await send(message)  # Exact stream messages and disconnect handling remain untouched.
267:         try:
268:             return await app(scope, receive, capture)
269:         finally:
270:             if status >= 400:
271:                 raw = bytes(prefix).lower()
272:                 reason = {401: 'AUTH_REQUIRED', 403: 'AUTH_REJECTED', 404: 'NOT_FOUND',
273:                           405: 'METHOD_NOT_ALLOWED', 406: 'ACCEPT_MISMATCH'}.get(status, 'UNKNOWN')
274:                 if status == 400:
275:                     reason = 'JSON_PARSE' if b'parse error' in raw else 'INVALID_REQUEST' if b'validation' in raw else 'PROTOCOL_VERSION' if b'unsupported protocol version' in raw else 'MISSING_SESSION' if b'session' in raw else 'CLIENT_DISCONNECTED' if b'clientdisconnect' in raw else 'UNKNOWN'
276:                 method = scope.get('method', '')
277:                 _emit({'kind': 'mcp_http_error', 'at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
278:                        'method': method if method in ('GET', 'POST', 'HEAD', 'DELETE', 'OPTIONS') else 'OTHER',
279:                        'status': status, 'reason': reason, 'client_family': family})
280:     return wrapped
```
