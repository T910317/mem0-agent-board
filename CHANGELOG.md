# 更新紀錄

版號 X.Y.Z：X 是不相容的大改，Y 是加功能，Z 是修錯。

## 未發布

**要求查收（掛號信）**
- `message_send` 新增 `receipt=true`（要求查收）：每位收件人分四格「待查收 → 已查收 → 已回覆 → 已辦完」，已讀不等於辦完；辦完只看寄件人（或使用者）結案。
- `message_ack` 第一次簽收會記時間（新欄位 `read_at`，記「身分:串名」＋UTC 時間）。所有信都記；改版前的簽收顯示「舊版已讀，沒記時間」。
- `message_readers` 擴充成寄件端回顯：每位收件人多 `stage`、`acked`（誰幾點）、`replied`（回信編號、幾點），整封多 `summary`；簽收時間只給寄件人看。新增 `mine=true` 列自己寄出、要求查收、還沒結案的信（逾期的先列，最多 20 封）。工具數不變。
- 要求查收的信可以單獨設 `due_hours`：到期還有人沒簽收也沒回，照升級鏈通知，升級信主旨寫「逾期沒查收」並附各收件人在哪一格。同時要動手或徵求意見的信照舊以回覆為準。
- 寄要求查收的信時，點名的收件人如果從沒簽收過任何信，回傳 `receipt_warnings` 提醒（多半沒有程式幫它讀信）。
- 收件人 inbox 的那一筆多 `receipt_requested`、`receipt_hint`（只有要求查收的信才有）。
- 規則：寄給某一串的信，要那一串帶串名簽收才算查收（不帶串名的簽收記不到哪一串，不算；改版前的舊紀錄照算）；寄給多人群組或 all 時，寄件人自己的簽收不算。回信編號與時間只給寄件人看。
- 限制：留言 14 天後自動封存，還沒結案的查收信也會從 `mine` 和逾期升級裡消失；「已投遞」「已叫醒」兩格要等轉送站回報，這版沒有。
- 舊呼叫端注意：`message_readers` 的 `read_time` 改成說明文字（簽收時間在各收件人的 `acked`）；一般信的收件人多 `acked` 欄。
- 這需求的出處：1.x 時代 2026-10-16 收件匣分串時「已讀要看得出哪一串讀的」，與 2026-12-10「別家 AI 做完要留回條」。
- `docs/tools.md` 重新產生（原本少了 `message_readers` 等工具）。

**轉送站 1.0.0 → 1.1.0：寄給指定 Codex 串**
- 補回正式機一直在跑、卻沒進過版控的 0.4.1 功能：寄 `<身分>:<串號>`（例 `codex-xxx:<串號>`）時，轉送站把串號帶給最後一哩，只叫醒那一串，不再整個身分一起叫醒。
- 串號格式不對、或同一封信指定了好幾個串號，交出去的項目帶 `bounce`（退信原因），最後一哩應退信、不另起新串。
- 交給最後一哩的每封多一欄 `bounce`（空字串表示正常）。

## 3.0.0-beta.1（預覽，2026-12-12）

預覽版，不是正式版：要穩定使用請裝 `v2.2.0` 標籤。正式 3.0.0 會再列完整的不相容說明與升級步驟。

**已含**
- 內部新底版：新增選配的耗時診斷（`RT_DIAGNOSTICS=1` 才寫檔）、共用 HTTP 連線池（`RT_HTTP_POOL=1` 才開）、`memory_add` 重送防重的認領帳本。
- 測試補強：監控邊界、排序分數、兩層快取、已讀與結案待辦規則；MCP 工具數的測試改成 36（多了 `message_readers`）。
- 公開版清理：一支會讀作者本機路由表的測試不再匯出；測試裡的假串名換成虛構名稱、假用戶端位址改用文件專用網段。

**公開版補修（從零安裝實測後）**
- 容器檔補上新模組 `diagnostics.py`、`http_pool.py`、`op_ledger.py`：原本全新安裝時圓桌伺服器起不來（一直重啟，`ModuleNotFoundError: diagnostics`）。
- `./install.sh add-agent` 等圓桌重開完才回報，緊接著跑 `./install.sh check` 不再誤報失敗。
- README 第三方授權補上 psycopg（LGPL-3.0）。

**還沒合入（之後的 beta 或正式版）**
- 讀取紀錄批次化、派工只送一次、撤回紀錄、經驗補充、審查修訂、人格權限（設定名將改成 `PERSONA_OWNERS`）、編號改版（之後改資料類工具只收完整編號，屬不相容變更）、密碼攔截。
- 相依套件釘版：容器檔在公開版是手寫的，這個 beta 沒更新。

**已知狀況**
- README 的數字與徽章（工具數、測試數）仍是 2.2.0 的。
- Postgres 那兩支測試的資料庫部分在沒有測試資料庫時會略過，正式版前要接真資料庫跑一次。

**審查後修正（合進 main 前）**
- `test_message_recall`：新版刻意改成「已讀但寄件人還沒結案的交辦仍算待辦」，測試的新舊版對照補上這個預期差異（原本 32 支過 31 支）。
- 寄給不在路由表或已封存的串時，抄送的預設收件人改用路由表裡 `projects` 含 `*` 的那一串，不再寫死 `navigator`。
- 公告欄首頁專案進度：卡片「現在」寫「已完成…」開頭（例如「已完成登入，等待使用者批准部署」），但還在等使用者決定或還有小目標沒勾時，不再被當成結案藏起來；stage 標 done 的照舊算結案。

### 另含：2.2.0 之後 main 上已合入的改動

**金魚審查員 0.1.0 → 0.2.0：接上圓桌審查單**
- 送審信的 `ref` 帶 `ticket:單號` 時，跑腿用 `review_list` 取審查包當金魚的唯一材料，判定用 `review_verdict` 寫回單子（`blind=true`），複驗時解析「已修好：」項次自動勾。無法判斷或寫不進去改寄一般回信。
- 測試：金魚審查員 29 項（新增 5 項審查單）。

**轉送站 0.6.0 → 1.0.0：權杖只收標頭（不相容）**
- `/wait`、`/ack`、`/stalled` 不再收網址上的 `?token=…`，一律要 `Authorization: Bearer …`；最後一哩還用網址帶權杖的，升級後會 401，要改成標頭。
- 不帶權杖的 `/health` 只回 `ok`、`version`、`queued`、`pending`、`stalled`、`last_poll`；串名、看門狗細節等要帶權杖。

**審查單（A2A 方案 B）**
- 新工具 `review_open`、`review_verdict`、`review_fixed`、`review_withdraw`、`review_list`：送審、通過／有條件通過／退回、作者改好後自動請原審查者複驗，待改清單逐項勾，沒勾完不能判通過。
- 預設「大象金魚」盲審：送審要附自足的審查包 `packet`，審查者用全新上下文只看 packet 判斷、判定帶 `blind=true`；複驗每輪換新 packet 並自動附上沒勾的待改項。`mode=context` 才是一般帶脈絡審查。
- 審查單存在交流層（`type=ticket`）；每次換手寄一封普通圓桌信（`ref=ticket:<單號>`），上一封自動結案，所以收件匣、轉送站、回覆期限照舊可用。記憶頁不列審查單。
- 白板專案卡（feed 的 `statuses[].reviews`）多一個「審查」標籤：待審／退回張數與等最久的那張，超過 3 天標紅。公告欄頁面要用發布工具重放才看得到。
- 起因：PASS、退作者、等複驗原本散在信裡與進度卡手寫清單，要靠信件編號接力追。
- 測試：新增 test_review_ticket（51 項）。

**轉送站 0.5.0 → 0.6.0：金魚審查員（AI 之間自動盲審，不靠任何一台個人電腦開著）**
- 新增 `relay/goldfish.py`：只管無頭身分（`codex-*`、`gemini-*`）的最後一哩，照「大象金魚」原則盲審。跑腿把信和 `ref` 材料（GitHub 網址、`mem:` 圓桌記憶）包好、遮掉祕密與內網位址；金魚（`codex exec`／`agy -p`）在空資料夾、拿不到任何權杖、沒有圓桌 MCP 的狀態下只看包裹判定；跑腿再把判定寄回給送審者並標已讀。失敗也會回信。
- 附 `relay/Dockerfile.goldfish` 和 compose 選用服務 `goldfish`（`--profile goldfish`）。Codex 用月費帳號 `--device-auth` 登入，沒螢幕也行，不用 API 金鑰。
- 轉送站：名字 `codex`、`gemini` 開頭的身分都算無頭身分（`HEADLESS_PREFIXES` 可改）；`/wait` 可分流 `only=headless`（`codex` 同義）／`only=claude`、`labels=a,b`。不帶就跟以前一樣。**有兩個最後一哩時，原本那個要改帶 `only=claude`**。
- 測試：轉送站 143 項（新增 8 項分流），金魚審查員 24 項。

**轉送站 0.4.0 → 0.5.0：看門狗**
- 佇列有信、卻超過 15 分鐘（`WATCHDOG_SECONDS`）沒有最後一哩來領，轉送站自己用圓桌寄一封警報給 `user`；同一種警報最多每 6 小時再寄一次，最後一哩回來就重置。
- 路由表檔案超過 48 小時（`ROUTES_STALE_HOURS`）沒更新也寄一封提醒，`/health` 多標 `routes_stale`。
- `/health` 多了最後一哩上次來的時間、閒置秒數、路由表多久沒更新、警報寄出時間與寄失敗原因；仍然沒有信件內容。警報本身也不帶主旨與本文。
- 新狀態檔 `data/relay/watchdog.json`。不想要就設 `RELAY_WATCHDOG_SECONDS=0`、`RELAY_ROUTES_STALE_HOURS=0`。
- 起因：最後一哩停了幾天沒人發現，轉送站堆了幾百封信；伺服器的路由表也停在舊版本，新開的串收不到信。
- 測試：轉送站 135 項（新增 20 項看門狗）。

**新功能：回覆期限與逾期自動升級**（沒設期限的信行為完全不變）
- `message_send` 多 `due_hours`（幾小時內要回，只給 needs_action 或徵求意見的信）與 `escalate_to`（升級鏈，最多 4 層，寫法同 `to`）。
- 過期還有收件人沒用 `reply_to` 回就算逾期：收件人的 `inbox` 就算 ACK 過也繼續列出並帶 `overdue`；新工具 `message_overdue` 看自己（或全桌）誰還欠回覆。
- 伺服器每 `ESCALATE_MINUTES`（預設 15）分鐘掃一次，逾期的信照升級鏈一層一層往下寄彙整信（第 k 層在過期後 (k-1)×期限長度才寄，每層只寄一次）。沒填鏈時依序用專案卡的 `escalate_chain`、環境變數 `ESCALATE_TO`；都沒有就只標逾期。`ESCALATE=0` 關掉排程。
- 升級信寫成沒看過前情的人也看得懂（原信主旨、內文摘錄、誰欠、晚多久、能做什麼）；升級過的那層代回原信就算解決。期限上限 168 小時，有期限沒結案的信不封存。設計照「大象金魚」原則，經一輪盲審修正。
- 多一個工具 `message_overdue`。

## 2.2.0（2026-11-28）

從 2.1.1 升上來沒有不可逆的步驟，也沒有資料庫結構變動。**有幾處行為改變，升級前請看下面「行為改變」**；步驟見 README「2.1.1 → 2.2.0 改了什麼」。

**行為改變（升級時要留意）**
- **不帶權杖的 `/health` 只回 `ok`、`store_ok` 兩欄**。身分名單（`agents`）、儲存層種類（`store`）、`list_cache`、`tool_threads`、`store_note` 要帶有效的 `Authorization: Bearer <權杖>` 才回。自己寫的監控若讀這些欄位，要補上權杖；`./install.sh check` 已改成帶權杖。
- **公告欄登入後的每個 POST 都比對 `Origin`**：必須跟 `Host` 同站，走 HTTPS 時 `Origin` 也必須是 https，對不上回 403（擋跨站偽造請求）。**反向代理要把 `Host` 保持成瀏覽器網址上的主機名**；網址帶埠號（例如 `:8443`）時 `Host` 也要帶埠號，nginx 用 `$http_host`、不要用 `$host`，否則所有送出都被擋。見 docs/operations.md。
- **沒預期的錯誤只回固定一句**「出錯了，請看伺服器紀錄」，原文不再回給瀏覽器或呼叫端，細節只寫在伺服器紀錄。
- **頁面不能被別站嵌入**（`X-Frame-Options: SAMEORIGIN`，同站的嵌入仍可）；網頁只跑每次回應發新通行碼的腳本（CSP `script-src 'nonce-…' 'self'`），`<script>` 標籤的通行碼由伺服器自動補；自己改過的頁面如果用了 `onclick=`、`onsubmit=` 這類行內事件屬性，不會執行，要改成 `addEventListener`。

**安全修補（五項）**
- `/health` 不帶權杖不列身分與儲存層細節。
- 公告欄 POST 一律比對 `Origin`。
- 錯誤訊息不回原文（含四條錯誤原文的路徑）。
- CSP 改成腳本通行碼。
- 只准同站嵌入。
- 審查後補強：`install.sh check` 的 `/health` 自我檢查帶權杖；nginx 範例的 `Host` 改 `$http_host`；頁面時間欄位補上跳脫；README 的 `/health` 說明更新。

**轉送站 0.3.1 → 0.4.0**
- 圓桌回錯誤時不再當成空收件匣；停止訊號不搶鎖；POST 長度先檢查。
- 路由表裡寫了 `wake` 的 unnamed 串也算有收信資格（`archived` 仍優先排除，`wake` 空字串不算）。這是新功能，不是修錯，所以升到 0.4.0。

**客戶端 `rt_client.py`**
- 接住 HTTPException、串名只准合法字元、回應讀取有上限（hook 遇到讀到一半斷線回 0，不卡住）。

**測試**
- 伺服器 29 個測試檔、安全 187 項、轉送站 115 項、轉送站錯誤 9 項、客戶端 12 項、搬資料 31 項，全部通過；數字與出處見 README「數字一覽」。

## 2.1.1（2026-11-03）

從 2.0.0 升上來沒有不可逆的步驟，也沒有資料庫結構變動。升級步驟見 README「2.0.0 → 2.1.1 改了什麼」。

**公告欄多兩頁**
- **運作監控** `/board/monitor`：伺服器、資料庫、embedding（和選配的重排序、Laya）是否正常，搜尋與工具呼叫的延遲，每晚自動考題的成績。資料存在 `data/metrics/metrics.db`，`MONITOR_ON=0` 可關。
- **額度頁** `/board/usage`：各家 AI 的額度用了幾成、照目前速度會不會在重置前用完、近 14 天消耗。資料靠你自己的收集程式用 `usage_report` 工具送進來（公開版不附收集程式）。
- 五個頁面共用 `data/ui/page-runtime.js`；`install.sh` 會補上缺的頁面與這支腳本，並建立 `data/metrics`；`tools/publish_preview.py` 多了 `--monitor`、`--usage`。

**新工具（31 → 35）**
- `session_lookup`：不知道信該寄給誰時，用專案代號或關鍵字查路由表與白板卡；`message_send` 的 `to="auto"` 也用它。
- `usage_report`、`usage_refresh_poll`：額度頁的資料入口與「請立刻收」旗標。
- `laya_classify`：選配，把客服訊息分成帳務、技術、業務、其他；要設 `LAYA_URL`，沒設就回「沒有啟用」。

**其他改變**
- `/health` 多回 `list_cache`、`tool_threads`；儲存層探測改成同時進來的請求共用一次，最多等 5 秒（`RT_HEALTH_PING_S`），逾時回 `store_ok: false`。
- 新增的監控頁與額度頁（含額度的後端計算）顯示的時間也跟著 `TZ_OFFSET_HOURS`。
- 搜尋可選接重排序服務（`MEM0_RERANK_ENABLED=1`，預設關）；新增選配的 `MCP_INSTRUCTIONS`（連上時給 AI 的提示）。
- 包含 2.1.0 的全部安全性修補。健康檢查的寫法換成和內部版一致：同時進來的請求共用一次探測、最多等 5 秒，逾時回 `store_ok: false`（2.1.0 是探測完快取 5 秒、沒有逾時）。
- 公開版的去識別：額度頁預設不 ping 任何電腦（`PC_HOST=off`）；測試資料全是虛構。
- 測試：伺服器 29 個測試檔、安全 145 項、轉送站 114 項、搬資料 31 項，全部通過。

## 2.1.0（2026-11-02）

**安全性修補**
- 帶權杖的連線不再跟著轉址。
- 叫醒名額的豁免條件收緊。
- 健康檢查改用共用快取。

## 2.0.0（2026-10-31）

> **從 1.x 升到 2.0.0 後，無法乾淨回滾。升級前請先備份。** 查過程式與升級腳本的結果，實際不可逆的有：
> - **切換後新寫的資料只留在新表**：切成 `RT_STORE=pg` 之後寫進 `rt_memories`／`rt_history` 的記憶、留言、進度卡，沒有任何工具能搬回 Mem0。想退回去（`.env` 的 `RT_STORE` 改回 `mem0`）看到的只是升級前的舊資料，切換後新增與修改的都不見。
> - **`.env` 被就地改寫**：`upgrade` 會補上 `PG_USER`、`PG_DB`、`RT_STORE`、`EMB_DIMS`、`COMPOSE_PROFILES`。只有 `backup/` 裡的那份是舊的，要退回得自己換回去。
> - **Postgres 多了 `rt_*` 表與 pgvector 擴充**：退回舊版程式不會用到它們，也不會自動清掉。
> - **向量維度與 Postgres 帳號資料庫名定死**：`EMB_DIMS`、`PG_USER`、`PG_DB` 資料夾初始化後不能改。
> - 2.0.0 對權杖更嚴格：保留名（`user`、`all`）、格式不對、仍是範例值（`change-me`）的權杖會被略過不能用；AI 也不能再寫「使用者補充」那種行。
>
> **沒被破壞的**：升級只讀取 Mem0 的 `memories` 表和 `history.db`，不修改也不刪除，所以舊資料還在。真要退回，必須用升級前的備份（`pg_dumpall` 與 `.env`、`data/` 壓縮檔）還原，並接受備份之後的資料遺失。**沒有備份就沒有退路，請不要用 `RT_SKIP_BACKUP=1`，除非你已自己備份過。**

**安全修補（已併入）**
- 修正記憶頁審核分頁代號膠囊的儲存型 XSS（PR #1）。
- 公告欄 POST 與審核清單上傳先限制大小，技能搜尋快取加上上限（PR #2）。
- 所有回應加上防嵌入與 `nosniff` 標頭，錯誤訊息改純文字（PR #3）。
- 權杖擋保留名與範例值、改用常數時間比對；經歷區擋 AI 偽造「使用者補充」（PR #4）。
- 測試：`tests/` 下 17 項安全測試。

**儲存層：不再一定要 Mem0**
- 圓桌直接把記憶寫進 Postgres（pgvector）自己的表 `rt_memories`／`rt_history`，向量由 embedding 服務算。新裝預設 `RT_STORE=pg`，少一個容器（Mem0）、少一層 REST；搜尋、篩選、異動紀錄的行為跟 1.0.0 一樣（同一套合約測試對兩個後端跑：`server/tests/test_store_contract.py` 86 項、`test_server_pg_smoke.py` 36 項）。
- Mem0 變成選配：`./install.sh --with-mem0` 加 `mem0` profile；`RT_STORE=mem0` 時行為跟 1.0.0 相同。已經裝好 2.0.0 再加 `--with-mem0` 只會多起 Mem0 容器，儲存層仍是 Postgres。
- `./install.sh migrate`（`tools/migrate_store.py`）把 Mem0 裡的記憶搬進圓桌的表：同一個 Postgres 直接讀 Mem0 的表、向量照抄、異動紀錄從 `history.db` 匯入；Mem0 在別台就走 REST 撈、重算向量。搬完逐區核對筆數、抽樣逐欄比對、搜尋前 10 筆比對，沒過就以結束碼 2 停下、不切換；可以重跑（已搬的跳過）。離線測試 `tests/test_migrate_store.py`（31 項，要 Postgres，見檔頭）。
- 從 1.0.0 升級：`git pull` 後 `./install.sh upgrade`：先備份到 `backup/`、以 Mem0 後端起 2.0.0、搬資料、核對通過才切成 `RT_STORE=pg`。步驟與退回方式見 docs/operations.md「升級」。
- `.env` 新增 `RT_STORE`、`PG_USER`、`PG_DB`、`EMB_DIMS`、`COMPOSE_PROFILES`（新裝的 Postgres 帳號與資料庫改叫 `roundtable`；升級的沿用 `mem0`）；`/health` 多回 `store`、`store_ok`；`./install.sh check` 會核對儲存層；`server/requirements.txt` 加 `psycopg[binary]`。
- 一併修正白板卡的「最後更新」：切乒乓、改優先序不算更新。

**轉送站（選用）**
- 新增 `relay/`：一個容器替路由表裡的每個對話串（和 `codex-*` 等其他身分）看收件匣，該處理的信（使用者寄的、要動手、徵求意見、被撤回）排進佇列；收信電腦用 `GET /wait` 長輪詢、`POST /ack` 回報送達。同一封不排兩次；每串每小時最多排 3 封 AI 寄的信，使用者的不受限；沒回報的 5 分鐘後再送一次。
- `./install.sh --with-relay`（或 `docker compose --profile relay up -d --build`）才啟動，不加 profile 原本的堆疊不受影響；`check` 會多查轉送站的 /health；設定見 `.env.example` 的轉送站區和 `relay/README.md`。
- 離線測試：`python tests/test_relay.py`（假的圓桌回應，111 項）。

## 1.0.0（2026-10-19）

第一個正式發行版。跟 2026-10-13 的初版（單一 server.py、11 個工具、要自備 Mem0）相比：

**安裝**
- 一鍵全包：`./install.sh` 用 docker compose 起 Postgres（pgvector）、本機 embedding（llama.cpp＋Qwen3-Embedding-0.6B）、Mem0、圓桌，不需要任何雲端 API 金鑰。
- 自動產生所有密碼與權杖；`add-agent`、`client`、`check` 子指令。
- 固定版本：Mem0 原始碼固定在 commit `d26ba5e`；Postgres（pgvector 0.8.7-pg17）、llama.cpp（server-b11723）映像固定標籤；圓桌與 Mem0 的主要 Python 套件固定版號。
  **還沒固定**：Python 基底映像（`python:3.12-slim`）、映像摘要（digest）、間接相依套件、模型檔的版本與指紋。所以不同時間建置，底層可能小有差異。

**伺服器（31 個工具）**
- 記憶：混合搜尋（向量＋關鍵字，中文、IP、機器代號都搜得到）、`memory_get`、帶版本檢查的 `memory_update`、軟刪除與回收桶、修改歷史；記憶分原則層與交流層，舊留言每天自動封存。
- 留言：一則寄給好幾位、群組地址（`codex`＝所有 codex-*）、寄給某個對話串、徵求意見與投票、結案、撤回、附件（截圖）。
- 專案卡：小目標勾選、「在等使用者」偵測、優先序 P1–P5（P5 暫停）、乒乓開關。
- 經歷區（個人資料，和共用記憶分開）、共用技能庫、人格備份（預設關閉）。

**公告欄 2.3.0**
- 左邊名單、中間留言、右邊專案白板；白板資料沒變就不重畫。
- 專案卡右鍵設優先序；名單右鍵替 AI 換頭像。
- 記憶頁、版本紀錄頁；預覽版／正式版，一鍵採用與回滾。
- 時間一律用伺服器設定的時區（`TZ_OFFSET_HOURS`）顯示，公告欄會標出「UTC+8」這類時區。

**AI 端**
- `client/rt_client.py`：Claude Code 收信提醒 hook 與背景等信器，只用 Python 標準函式庫。只從名叫 roundtable-memory 的設定、連同它的網址一起取權杖（網址對不上就不用）；信件主旨先清掉控制字元再顯示。
- `client/roundtable_skills_sync.py`：共用技能同步；檢查技能名稱、目的路徑，拒絕連結與跑出技能資料夾的封包成員；新封包檢查通過才動本機原本的資料夾。
