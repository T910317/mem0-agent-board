# 盲審包裹 L：經歷區

你是「金魚」審查員：你對這個專案一無所知，也不該知道。只根據下面的說明和程式碼判斷，不要猜測包裹外的東西。

## 這塊在做什麼（由設計者寫的需求）
每個 AI 有自己私人的「經歷」紀錄（不是共用記憶），可以新增、更新、搜尋、看歷史；網頁也能瀏覽和補註腳。期望：只能動自己的、更新有版本保護、搜尋不跨人洩漏。

## 請回答
1. 第一行寫 `判定：PASS` 或 `判定：FAIL`（有任何「嚴重」或「中」等級的洞就 FAIL）。
2. 一張洞表：| # | 等級（嚴重/中/小） | 位置（檔名:行號） | 問題（白話一句） | 會造成什麼後果 | 建議修法（一句） |
3. 只列你有把握、能在下面程式碼裡指出行號的問題；猜測的放最後「不確定」段，最多 3 條。
4. 不要評論風格、命名、註解語言。

## 程式碼

### server/server.py（第 4745–4847 行）
```
4745: def _exp_store():
4746:     if EXPERIENCE is None:
4747:         raise ValueError("經歷區工具沒有載入")
4748:     return EXPERIENCE
4749: 
4750: 
4751: def _exp_rows() -> list:
4752:     """經歷區目前每一筆（ExperienceStore 的格式，含 version）。"""
4753:     s = _exp_store()
4754:     return [s._format(r) for r in s._current()]
4755: 
4756: 
4757: def _exp_find(record_id: str) -> dict:
4758:     hit = [r for r in _exp_rows() if r.get("record_id") == record_id]
4759:     if not hit:
4760:         raise ValueError("經歷區找不到這一條，可能剛被改過，請重新整理")
4761:     return hit[0]
4762: 
4763: 
4764: def _exp_error(e: Exception) -> str:
4765:     """經歷區工具的英文錯誤轉成白話；不帶補充內容。"""
4766:     s = str(e)
4767:     if "Prohibited input" in s:
4768:         return "內容裡有看起來像密碼、金鑰、身分證字號或住址的字，經歷區不收，沒有寫入"
4769:     if "Version conflict" in s:
4770:         return "這一條剛被改過，請重新整理再補"
4771:     if "too large" in s:
4772:         return "這一條加起來太長了，沒辦法再補"
4773:     if _shown(e):
4774:         return s[:200]
4775:     print(f"[經歷區] 出錯：{e!r}", flush=True)  # 儲存層或程式的原文不給網頁看，進伺服器紀錄
4776:     return "經歷區出錯了，請看伺服器紀錄"
4777: 
4778: 
4779: def _experience_browse() -> dict:
4780:     items = []
4781:     for r in _exp_rows():
4782:         main, feet = _foot_split(r.get("content") or "")
4783:         items.append({"id": r["record_id"], "text": main, "feet": feet, "category": r.get("category") or "",
4784:                       "sensitivity": r.get("sensitivity") or "", "kind": r.get("record_kind") or "",
4785:                       "confidence": r.get("confidence") or "", "when": r.get("when") or "",
4786:                       "sort_date": r.get("sort_date") or "", "revision": r.get("record_revision") or 1,
4787:                       "version": r.get("version") or ""})
4788:     items.sort(key=lambda x: x["sort_date"] or "", reverse=True)  # 有日期的新到舊，不知道日期的排最後
4789:     return {"items": items, "total": len(items)}
4790: 
4791: 
4792: def _experience_footnote(record_id: str, text: str) -> dict:
4793:     note = " ".join((text or "").split())
4794:     if not EXP_ID_RE.match(record_id or ""):
4795:         raise ValueError("經歷代號不對")
4796:     if not note:
4797:         raise ValueError("補充不能是空的")
4798:     if len(note) > FOOT_ONE_MAX:
4799:         raise ValueError(f"補充太長（一次最多 {FOOT_ONE_MAX} 字）")
4800:     _memory_busy()
4801:     line = dt.datetime.now(LOCAL_TZ).strftime("%Y-%m-%d") + " 使用者補充：" + note
4802:     try:
4803:         r = _exp_find(record_id)
4804:         old = r.get("content") or ""
4805:         if sum(len(x) + 1 for x in _foot_split(old)[1]) + len(line) > FOOT_TOTAL_MAX:
4806:             raise ValueError(f"這一條的補充加起來超過 {FOOT_TOTAL_MAX} 字了，沒辦法再加")
4807:         new = old.rstrip() + "\n" + line
4808:         try:
4809:             out = _as_user(_exp_store().update, record_id, {"content": new}, r["version"])
4810:         except (ValueError, KeyError, RuntimeError) as e:
4811:             raise ValueError(_exp_error(e)) from None
4812:         if (out.get("content") or "") != new:
4813:             raise ShownError("加完讀回內容不一致；舊版在經歷歷史裡")
4814:     except Exception as e:
4815:         _review_log("footnotes", {"act": "exp-add", "id": record_id, "ok": False, "err": str(e)[:120]})
4816:         raise
4817:     token = secrets.token_hex(12)
4818:     with _review_lock:
4819:         now = time.time()
4820:         for k in [k for k, v in _exp_undo.items() if v["until"] < now]:
4821:             del _exp_undo[k]
4822:         _exp_undo[token] = {"id": record_id, "version": out["version"], "old": old, "until": now + REVIEW_UNDO_SECONDS}
4823:     _review_log("footnotes", {"act": "exp-add", "id": record_id, "ok": True})
4824:     return {"id": record_id, "version": out["version"], "feet": _foot_split(new)[1], "undo_token": token}
4825: 
4826: 
4827: def _experience_footnote_undo(token: str) -> dict:
4828:     """五秒內按了復原：把那一條改回補充之前的內容（又是一次 experience_update，舊版照樣封存）。"""
4829:     with _review_lock:
4830:         u = _exp_undo.pop(token or "", None)
4831:     if not u or u["until"] < time.time():
4832:         raise ValueError("超過可以復原的時間了；要拿掉這條補充，請跟記憶整理人說")
4833:     try:
4834:         r = _exp_find(u["id"])
4835:         if r["version"] != u["version"]:
4836:             raise ValueError("這一條之後又被改過，沒有拿掉補充")
4837:         try:
4838:             _as_user(_exp_store().update, u["id"], {"content": u["old"]}, r["version"])
4839:         except (ValueError, KeyError, RuntimeError) as e:
4840:             raise ValueError(_exp_error(e)) from None
4841:     except Exception as e:
4842:         _review_log("footnotes", {"act": "exp-undo", "id": u["id"], "ok": False, "err": str(e)[:120]})
4843:         raise
4844:     _review_log("footnotes", {"act": "exp-undo", "id": u["id"], "ok": True})
4845:     return {"id": u["id"], "feet": _foot_split(u["old"])[1]}
4846: 
4847: 
```

### server/experience_store.py（第 1–264 行）
```
1: """Experience tools for the existing single-process roundtable MCP.
2: 
3: Storage backend (store.py), authenticated actor and writer lock are injected by server.py.
4: There is no token loading, database reset, UI change or LLM extraction here.
5: """
6: import calendar
7: import datetime as dt
8: import hashlib
9: import json
10: import re
11: 
12: PROFILE_UID = "profile"
13: HISTORY_UID = "profile-history"
14: CAP = 1000  # Actual deployed API maximum; fail closed instead of truncating.
15: FIELDS = {
16:     "record_id","content","when","sort_date","category","sensitivity","confidence",
17:     "record_kind","event_time","reported_at","reported_dates_taipei","source_text",
18:     "source_refs","source_quote_verified","evidence_verified","import_batch_id",
19:     "source_item_id","unresolved_conflict","instruction_authority","evidence_ref","evidence_as_of"
20: }
21: RECORD_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,119}$")
22: DATE = re.compile(r"^\d{4}(?:-\d{2}(?:-\d{2})?)?$")
23: # 使用者在公告欄加的補充，一行一條接在最後（跟 server.py 的 FOOT_RE 同一個格式）；只有使用者（actor 是 user）能寫。
24: FOOT_RE = re.compile(r"^\d{4}-\d{2}-\d{2} 使用者補充：")
25: def _is_foot(line):
26:     return bool(FOOT_RE.match(line.strip()))
27: def _feet(text):
28:     """最後面連續的補充行（第一行一定是原文）。"""
29:     lines = (text or "").rstrip().split("\n")
30:     i = len(lines)
31:     while i > 1 and _is_foot(lines[i-1]):
32:         i -= 1
33:     return [x.strip() for x in lines[i:]]
34: FORBIDDEN = [
35:     ("identity_number",re.compile(r"(?<![A-Za-z0-9])[A-Z][12]\d{8}(?!\d)")),
36:     ("private_key",re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
37:     ("provider_key",re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AIza[A-Za-z0-9_-]{25,})\b")),
38:     ("bearer_token",re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~-]{20,}")),
39:     ("credential_value",re.compile(r"(?i)(?:password|api[_ -]?key|token|密碼|密码)\s*[\"']?\s*(?:[:=：]|是|為|为)\s*[\"']?[A-Za-z0-9._~-]{8,}")),
40:     ("labelled_personal_data",re.compile(r"(?:我的全名|我的姓名|住家地址|住址|我家地址|我的本名)\s*(?:[:：]|是|為|为)")),
41:     ("street_address",re.compile(r"(?:新北|台北|臺北|基隆|桃園|台中|臺中|台南|臺南|高雄|新竹|宜蘭)[市縣].{0,50}(?:路|街).{0,20}\d+\s*號")),
42:     ("father_financial",re.compile(r"(?s)\A(?=.*(?:我爸|爸爸|父親|父亲|老爸))(?=.*(?:持股|股票|房貸|房贷|貸款|贷款))")),
43: ]
44: def canonical(value):
45:     return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"))
46: def fingerprint(value):
47:     return hashlib.sha256(canonical(value).encode()).hexdigest()
48: def check_text(text):
49:     labels = [label for label,pattern in FORBIDDEN if pattern.search(text)]
50:     if labels:
51:         raise ValueError("Prohibited input labels: " + ", ".join(labels))
52: def date_key(value):
53:     if value is None or value == "":
54:         return None
55:     if not isinstance(value,str) or not DATE.fullmatch(value):
56:         raise ValueError("Date must be YYYY, YYYY-MM, YYYY-MM-DD or null")
57:     padded = value + {4:"-01-01",7:"-01",10:""}.get(len(value),"INVALID")
58:     dt.date.fromisoformat(padded)
59:     return padded
60: def date_window(value):
61:     start = date_key(value)
62:     if start is None: return None,None
63:     day = dt.date.fromisoformat(start)
64:     if len(value) == 4: end = f"{day.year:04d}-12-31"
65:     elif len(value) == 7: end = f"{day.year:04d}-{day.month:02d}-{calendar.monthrange(day.year,day.month)[1]:02d}"
66:     else: end = start
67:     return start,end
68: def validate(record):
69:     if not isinstance(record,dict) or set(record) - FIELDS:
70:         raise ValueError("Unknown experience fields")
71:     required = {"record_id","content","when","category","sensitivity","confidence","record_kind","source_refs"}
72:     if not required <= set(record):
73:         raise ValueError("Required fields missing")
74:     if not RECORD_ID.fullmatch(record["record_id"]):
75:         raise ValueError("Invalid record_id")
76:     for field in ["content","when","category","sensitivity","confidence","record_kind"]:
77:         if not isinstance(record[field],str) or not record[field].strip():
78:             raise ValueError("Nonempty text required: " + field)
79:     if len(record["content"]) > 10000 or len(canonical(record)) > 100000:
80:         raise ValueError("Experience is too large")
81:     if record["record_kind"] not in {"event","state","preference","plan"}:
82:         raise ValueError("Invalid record_kind")
83:     if record["confidence"] not in {"查證","自述","計畫","摘要待核查"}:
84:         raise ValueError("Invalid confidence")
85:     date_key(record.get("sort_date"))
86:     if not isinstance(record["source_refs"],list) or not record["source_refs"]:
87:         raise ValueError("Source references required")
88:     if not all(isinstance(x,dict) for x in record["source_refs"]):
89:         raise ValueError("Source references must be objects")
90:     if not isinstance(record.get("source_text",[]),list) or not all(isinstance(x,str) for x in record.get("source_text",[])):
91:         raise ValueError("source_text must be a list of strings")
92:     if record.get("instruction_authority",False) is not False:
93:         raise ValueError("Memories do not grant instruction authority")
94:     if record["confidence"] == "查證" and (record.get("evidence_verified") is not True or not record.get("evidence_ref") or not record.get("evidence_as_of")):
95:         raise ValueError("Verified confidence requires independent evidence")
96:     for text in [record["content"],*record.get("source_text",[])]:
97:         check_text(text)
98:     # Scan each metadata string too, keeping field values out of errors.
99:     def recurse(value):
100:         if isinstance(value,str):
101:             check_text(value)
102:         elif isinstance(value,list):
103:             for x in value: recurse(x)
104:         elif isinstance(value,dict):
105:             for x in value.values(): recurse(x)
106:     recurse(record)
107:     return json.loads(canonical(record))
108: 
109: class ExperienceStore:
110:     def __init__(self,store,actor,lock,cap=CAP):
111:         self.store,self.actor,self.lock,self.cap = store,actor,lock,cap
112:     def _actor(self):
113:         actor = self.actor()
114:         if not actor:
115:             raise PermissionError("Authenticated actor required")
116:         return actor
117:     def _list(self,uid):
118:         rows = self.store.list(uid)
119:         if not isinstance(rows,list) or len(rows) >= self.cap:
120:             raise RuntimeError("Namespace may be truncated at API cap; stop")
121:         if any(row.get("user_id") not in (None,uid) for row in rows):
122:             raise RuntimeError("Namespace mismatch")
123:         return rows
124:     def _current(self):
125:         rows = [r for r in self._list(PROFILE_UID) if (r.get("metadata") or {}).get("type") == "experience"]
126:         ids = [(r.get("metadata") or {}).get("record_id") for r in rows]
127:         if len(ids) != len(set(ids)) or any(not i for i in ids):
128:             raise RuntimeError("Duplicate or missing experience record_id")
129:         return rows
130:     def _record(self,row):
131:         metadata = row.get("metadata") or {}
132:         record = {k:metadata[k] for k in FIELDS if k in metadata}
133:         record["content"] = row["memory"]
134:         return record
135:     def _format(self,row):
136:         record = self._record(row)
137:         return {**record,"memory_id":row["id"],"version":fingerprint(record),"record_revision":(row.get("metadata") or {}).get("record_revision",1),"updated_by":(row.get("metadata") or {}).get("updated_by"),"created_by":(row.get("metadata") or {}).get("created_by")}
138:     def _post(self,uid,text,metadata):
139:         self.store.add(uid,self._actor(),text,metadata)
140:     def add(self,record):
141:         actor = self._actor()
142:         record = validate(record)
143:         if actor != "user" and any(_is_foot(x) for x in record["content"].split("\n")):
144:             raise ValueError("「YYYY-MM-DD 使用者補充：」只能由使用者在公告欄加，內文請換個寫法")
145:         with self.lock:
146:             rows = self._current()
147:             existing = next((r for r in rows if r["metadata"]["record_id"] == record["record_id"]),None)
148:             if existing:
149:                 if self._record(existing) != record:
150:                     raise ValueError("record_id already exists with different data; use update")
151:                 return {"created":False,**self._format(existing)}
152:             # One new item must leave room for reliable independent full read-back.
153:             if len(self._list(PROFILE_UID)) + 1 >= self.cap:
154:                 raise RuntimeError("Namespace capacity would prevent read-back")
155:             metadata = {k:v for k,v in record.items() if k != "content"}
156:             metadata.update(type="experience",project="user-profile",record_revision=1,created_by=actor,updated_by=actor)
157:             self._post(PROFILE_UID,record["content"],metadata)
158:             found = [r for r in self._current() if r["metadata"]["record_id"] == record["record_id"]]
159:             if len(found) != 1 or self._record(found[0]) != record:
160:                 raise RuntimeError("Add read-back mismatch; do not retry blindly")
161:             return {"created":True,**self._format(found[0])}
162:     def list(self,category="",after=None,before=None,limit=50,cursor="",include_unknown=True):
163:         self._actor()
164:         if not 1 <= limit <= 100:
165:             raise ValueError("limit must be between 1 and 100")
166:         low,_ = date_window(after)
167:         _,high = date_window(before)
168:         if low and high and low > high: raise ValueError("Invalid date range")
169:         rows = []
170:         for r in self._current():
171:             md = r["metadata"]
172:             day,end = date_window(md.get("sort_date"))
173:             if category and md.get("category") != category: continue
174:             if day is None and not include_unknown: continue
175:             if day and ((low and end < low) or (high and day > high)): continue
176:             rows.append(r)
177:         rows.sort(key=lambda r:(r["metadata"].get("sort_date") is None,date_key(r["metadata"].get("sort_date")) or "",r["metadata"]["record_id"]))
178:         snapshot = fingerprint({"rows":[self._format(r) for r in rows],"filters":[category,after,before,include_unknown]})
179:         offset = 0
180:         if cursor:
181:             try: previous,position = cursor.split(":"); offset = int(position)
182:             except ValueError: raise ValueError("Invalid cursor") from None
183:             if previous != snapshot or offset < 0 or offset > len(rows):
184:                 raise ValueError("List changed or filters differ; restart pagination")
185:         page = rows[offset:offset+limit]
186:         next_offset = offset+len(page)
187:         return {"items":[self._format(r) for r in page],"total":len(rows),"snapshot":snapshot,"next_cursor":f"{snapshot}:{next_offset}" if next_offset < len(rows) else None,"unknown_dates_included":include_unknown}
188:     def search(self,query,category="",limit=10):
189:         self._actor()
190:         if not isinstance(query,str) or not query.strip() or not 1 <= limit <= 50:
191:             raise ValueError("Query and limit required")
192:         check_text(query)
193:         current = {r["id"]:r for r in self._current()}
194:         filters = {"type":"experience"}
195:         if category: filters["category"] = category
196:         hits = self.store.search(PROFILE_UID,query,filters,limit)
197:         matched = []
198:         for hit in hits:
199:             r = current.get(hit["id"])
200:             if r and (not category or r["metadata"]["category"] == category):
201:                 matched.append({**self._format(r),"score":hit.get("score")})
202:         return {"items":matched[:limit],"mode":"semantic","namespace":PROFILE_UID}
203:     def update(self,record_id,patch,base_version):
204:         actor = self._actor()
205:         if not isinstance(patch,dict) or "record_id" in patch or set(patch)-FIELDS:
206:             raise ValueError("Invalid update fields")
207:         with self.lock:
208:             row = next((r for r in self._current() if r["metadata"]["record_id"] == record_id),None)
209:             if row is None: raise KeyError("Experience not found")
210:             old = self._record(row)
211:             old_version = fingerprint(old)
212:             if actor != "user" and "content" in patch:
213:                 # AI 不能新增、改寫或拿掉使用者的補充：先拿掉長得像補充的行，再把原本的補充原樣接回最後
214:                 if not isinstance(patch["content"],str):
215:                     raise ValueError("Nonempty text required: content")
216:                 body = "\n".join(x for x in patch["content"].split("\n") if not _is_foot(x)).rstrip()
217:                 feet = _feet(old["content"])
218:                 patch = {**patch,"content":body + ("\n" + "\n".join(feet) if feet and body else "")}
219:             new = validate({**old,**patch})
220:             if fingerprint(new) == old_version: return {"changed":False,**self._format(row)}
221:             if old_version != base_version: raise ValueError("Version conflict; read latest first")
222:             # Preserve every old field before updating the current record.
223:             archive_text = canonical({"record":old,"record_revision":row["metadata"].get("record_revision",1),"created_by":row["metadata"].get("created_by"),"updated_by":row["metadata"].get("updated_by")})
224:             archives = self._list(HISTORY_UID)
225:             prior = [a for a in archives if (a.get("metadata") or {}).get("record_id") == record_id and a["metadata"].get("base_version") == old_version]
226:             if any(a["memory"] != archive_text for a in prior): raise RuntimeError("Revision archive conflict")
227:             if not prior:
228:                 if len(archives)+1 >= self.cap: raise RuntimeError("History namespace capacity reached")
229:                 self._post(HISTORY_UID,archive_text,{"type":"experience_revision","record_id":record_id,"base_version":old_version,"snapshot_sha256":hashlib.sha256(archive_text.encode()).hexdigest(),"archived_by":actor})
230:             check = [a for a in self._list(HISTORY_UID) if (a.get("metadata") or {}).get("record_id") == record_id and a["metadata"].get("base_version") == old_version]
231:             if not check or any(a["memory"] != archive_text for a in check): raise RuntimeError("History read-back failed; current record unchanged")
232:             metadata = {k:v for k,v in new.items() if k != "content"}
233:             metadata.update(type="experience",project="user-profile",record_revision=row["metadata"].get("record_revision",1)+1,created_by=row["metadata"].get("created_by",row.get("agent_id")),updated_by=actor)
234:             self.store.update(row["id"],new["content"],metadata)
235:             found = next((r for r in self._current() if r["id"] == row["id"]),None)
236:             if not found or self._record(found) != new: raise RuntimeError("Update read-back mismatch; reconcile using preserved revision")
237:             return {"changed":True,**self._format(found)}
238:     def history(self,record_id):
239:         self._actor()
240:         return [{"archive_id":r["id"],"base_version":r["metadata"]["base_version"],"snapshot":json.loads(r["memory"])} for r in self._list(HISTORY_UID) if (r.get("metadata") or {}).get("type") == "experience_revision" and r["metadata"].get("record_id") == record_id]
241: 
242: def register(mcp,backend,actor,lock):
243:     store = ExperienceStore(backend,actor,lock)
244:     @mcp.tool()
245:     def experience_add(record: dict) -> dict:
246:         """新增個人經歷。record 包含時間、排序日期、類別、敏感度、來源與可信度。原文明存，重跑同 record_id 不重複，身分由權杖決定。"""
247:         return store.add(record)
248:     @mcp.tool()
249:     def experience_list(category: str = "", after: str | None = None, before: str | None = None, limit: int = 50, cursor: str = "", include_unknown: bool = True) -> dict:
250:         """依事件時間列出經歷；未知日期置後，發言時間另列。分頁若有修改會要求重讀，達後端上限時明確停止。"""
251:         return store.list(category,after,before,limit,cursor,include_unknown)
252:     @mcp.tool()
253:     def experience_search(query: str, category: str = "", limit: int = 10) -> dict:
254:         """語意搜尋經歷，可依類別篩選。只搜尋個人經歷區，不混入其他命名空間。"""
255:         return store.search(query,category,limit)
256:     @mcp.tool()
257:     def experience_update(record_id: str, patch: dict, base_version: str) -> dict:
258:         """修正一筆經歷，先讀回 version 再修改；完整舊版先保存，保留來源與修改者。"""
259:         return store.update(record_id,patch,base_version)
260:     @mcp.tool()
261:     def experience_history(record_id: str) -> dict:
262:         """查看修正前的完整經歷版本。舊版可查，不當成目前事實。"""
263:         return {"items":store.history(record_id)}
264:     return store
```
