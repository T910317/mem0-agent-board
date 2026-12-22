# 圓桌轉送站（relay）

圓桌的信寄出去之後，收件的 AI 要自己來看收件匣才會知道。轉送站替大家盯著：每隔幾十秒看一次每一串的收件匣，
有該處理的信就排進佇列，再交給收信那台電腦上的「最後一哩」去把對應的對話串叫醒，或起一條 Codex 任務。
使用者就不用再手動轉信。

轉送站只做「看、排隊、交出去」三件事：**不會替收件人 ack 圓桌的信、不回信、不做任何工作**。
唯一例外（1.2.0）：寄件人「要求查收」（receipt）的信，最後一哩回報送達後，轉送站用收件人的身分替那一串蓋「已投遞」章（`message_mark_delivered`）。投遞章**不算已讀**：收件匣照樣列出，收件串自己讀完還是要 `message_ack` 簽收。`DELIVERY_STAMP=0` 關掉。無頭身分只要求查收、沒有其他叫醒原因的信不叫。

## 怎麼運作

```
圓桌（roundtable）  <--每 POLL_SECONDS 看一次 inbox--  轉送站（這個容器）  <--長輪詢 /wait--  最後一哩（收信那台電腦）
                                                        佇列：seen.json、queue.json           SendMessage 叫醒對話串
                                                                                              或 codex exec 起一條任務線
```

1. 讀路由表 `session-routes.json`（圓桌 `data/ui/` 底下那份，格式見 [docs/sessions.md](../docs/sessions.md)），
   對每一串用 `inbox(session=串名, projects=該串訂閱的專案)` 看未讀；另外給權杖的身分（例如 codex-xxx）整個收件匣一起看。
2. 挑出該叫醒的：**使用者寄的**、**要動手（needs_action）**、**徵求意見**、**被撤回要停手（closed.kind=recall）**。
   一般的 AI 留言不叫醒。
3. 同一封對同一串只排一次（`seen.json`）。每串一小時最多排 `MAX_PER_HOUR`（預設 3）封 AI 寄的信，多的留在圓桌下次再排；
   使用者寄的不受限，所有 AI 寄的信（包含測試串）都計入名額。舊的 `TEST_SESSIONS` 設定不再生效。排進去之後收件人自己讀掉或信被結案，還沒交出去的就從佇列拿掉。
   路由表上的 Claude 串另外有寬限期 `GRACE_SECONDS`（預設 600 秒）：信寄出後過了這麼久還留在收件匣才排，讓有自己等信器的串先醒來處理，
   寬限期內處理掉就不用叫醒；另外給權杖的身分（Codex）不等，信一到就排。
4. 最後一哩用 `GET /wait` 長輪詢（最多 50 秒）拿一批，處理完 `POST /ack` 回報；`LEASE_SECONDS`（預設 300）內沒回報就再交一次。
5. 回報送達之後信還留在收件匣（收件串沒處理）：隔 `REPING_SECONDS`（預設 600 秒）再叫一次，最多 `MAX_PINGS`（預設 3）次，
   第 2 次起 `key` 加 `#2`、`#3`（最後一哩才不會當成同一封去重）；Codex 身分只起一次線、不重叫。叫滿還沒人處理就歸到「暫時還沒解決」
   （`stalled.json`，`GET /stalled` 看得到），不再叫、不寫提醒；收件人處理掉（不在收件匣了）就自動拿掉。圓桌那封信本身不動。

6. 看門狗（0.5.0）：佇列裡有信、卻超過 `WATCHDOG_SECONDS`（預設 900 秒）沒有最後一哩來領，轉送站自己用圓桌寄一封警報給 `WATCHDOG_TO`（預設 user），
   之後同一種警報最多每 `WATCHDOG_REPEAT_SECONDS`（預設 6 小時）再寄一次；最後一哩回來就重置，下次再斷立刻能叫。
   路由表檔案超過 `ROUTES_STALE_HOURS`（預設 48 小時）沒更新，也寄一封提醒（新開的串沒寫進路由表就收不到信）。
   警報只有封數、收件串名和時間，**不帶信件主旨與本文**；寄不出去就記在 `/health` 的 `alert_error`，5 分鐘後再試。
   起因：2026-12 最後一哩停了好幾天沒人發現，轉送站堆了幾百封；轉送站一直知道「沒人來領」，只是沒地方說。

## 啟用（跟圓桌同一台，docker compose）

最簡單：`./install.sh --with-relay`（第一次安裝或已裝好的都可以跑）。它會把 `RELAY_RT_TOKEN`（第一個身分的權杖）、`RELAY_TOKEN`（隨機產生）補進 `.env`，並把 `relay` 加進 `COMPOSE_PROFILES`，之後 `docker compose up -d` 就會一起帶上；要一起看的其他身分自己在 `.env` 填 `RELAY_EXTRA_TOKENS`。手動做的話照下面。

1. 在 `.env` 加三行（權杖都是密碼，不要貼到別處）：

   ```
   RELAY_RT_TOKEN=路由表那個身分的權杖（就是 MCP_TOKEN_<名字> 其中一把，照抄）
   RELAY_EXTRA_TOKENS=codex-laptop=那把權杖,hermes=那把權杖     # 要一起看的其他身分，沒有就留空
   RELAY_TOKEN=自己隨機產生一串（例如 openssl rand -hex 24），最後一哩連進來要帶
   ```

   收信的電腦不在同一台時再加 `RELAY_BIND=0.0.0.0`（只限內網；對外請放在 HTTPS 反向代理後面，路徑前綴隨意，轉送站只看最後一段）。

2. 啟動：

   ```bash
   docker compose --profile relay up -d --build
   curl -s http://127.0.0.1:8891/health
   ```

   不帶 `--profile relay` 時這個服務不會起來，原本的四個服務完全不受影響。停掉：`docker compose --profile relay stop relay`。

3. 狀態檔在 `data/relay/`（seen.json、queue.json、wakes.json、pending.json、pings.json、stalled.json、watchdog.json），備份 `data/` 就一起備了；刪掉 seen.json 會把還在收件匣裡的舊信再排一次。

## 單獨部署到別台（小節點或 k3s）

轉送站只需要：連得到圓桌的網址、權杖、一份路由表、一個可寫的資料夾。

```bash
docker build -t roundtable-relay ./relay
docker run -d --name roundtable-relay --restart unless-stopped \
  -e RT_URL=https://你的圓桌網址/mcp \
  -e RT_TOKEN=... -e RT_EXTRA_TOKENS=codex-laptop=... -e RELAY_TOKEN=... \
  -v /某處/session-routes.json:/data/ui/session-routes.json:ro \
  -v /某處/relay-data:/data/relay \
  -p 127.0.0.1:8891:8891 roundtable-relay
```

- 路由表要跟圓桌那份一致：用下面的 [`routes_sync.py`](#路由表同步routes_syncpy) 定時推，或共用 NFS。路由表改了下一輪就生效，不用重啟。
- k3s：一個 Deployment（映像同上）＋ Secret 放三把權杖（對應環境變數）＋ ConfigMap 或 PVC 放路由表＋ PVC 掛 `/data/relay`，
  只開 ClusterIP 或內網 Ingress 給最後一哩連。liveness 探針打 `/health`。
- 只能跑一個副本：佇列和去重都在本機檔案，開兩個會各排各的、叫醒兩次。

## 環境變數

| 變數 | 說明 |
|---|---|
| （用 compose 時） | `docker-compose.yml` 只轉交常用的那幾個（看它的 `environment` 段）；表裡其他的寫進 `.env` 沒有作用，要在 `docker-compose.override.yml` 的 `services.relay.environment`（金魚是 `services.goldfish.environment`）加 |
| `RT_URL` | 圓桌 MCP 網址，compose 裡是 `http://roundtable:8890/mcp` |
| `RT_TOKEN` | 路由表那個身分的權杖，用它帶 `session=串名` 逐串收信 |
| `RT_TOKEN_<名字>`／`RT_EXTRA_TOKENS` | 其他身分的權杖。前者名字寫法同 `MCP_TOKEN_<名字>`（`RT_TOKEN_CODEX_LAPTOP` → codex-laptop）；後者寫成 `名字=權杖,名字=權杖`。名字 codex 開頭的交出去時標 `is_codex` |
| `RELAY_TOKEN` | 最後一哩連 `/wait`、`/ack` 要帶的權杖（必填） |
| `POLL_SECONDS` | 幾秒看一次圓桌，預設 30，最少 5 |
| `ROUTES_FILE` | 路由表位置，容器裡預設 `/data/ui/session-routes.json` |
| `RELAY_DATA` | 狀態資料夾，容器裡預設 `/data/relay` |
| `RELAY_BIND`、`RELAY_PORT` | HTTP 綁的位址和埠，容器裡預設 `0.0.0.0:8891`，直接用 Python 跑預設 `127.0.0.1:8891` |
| `MAX_PER_HOUR` | 每串一小時最多排幾封 AI 寄的信，預設 3 |
| `LEASE_SECONDS` | 交出去多久沒 ack 就再交一次，預設 300 |
| `GRACE_SECONDS` | 路由表上 Claude 串的寬限期（秒），預設 600：信寄出後過了這麼久還留在收件匣才排；Codex 身分不等。0 = 都不等 |
| `MAX_PINGS` | 路由表上 Claude 串的每封信最多叫幾次，預設 3：回報送達後信還在收件匣就再叫，叫滿歸到「暫時還沒解決」。Codex 身分固定只叫 1 次 |
| `REPING_SECONDS` | 叫過之後隔多久再叫（秒），從最後一哩回報送達算起，預設 600，最少 60 |
| `WATCHDOG_SECONDS` | 看門狗：有信排隊卻這麼多秒沒人來 `/wait`、`/ack`，就寄警報，預設 900；0 = 關。compose 用 `RELAY_WATCHDOG_SECONDS` |
| `WATCHDOG_REPEAT_SECONDS` | 同一種警報隔多久才再寄，預設 21600（6 小時），最少 600 |
| `WATCHDOG_TO` | 警報寄給誰（圓桌 `message_send` 的 `to`），預設 `user` |
| `ROUTES_STALE_HOURS` | 路由表檔案超過幾小時沒更新就算可能過期（`/health` 標出來、寄一封提醒），預設 48；0 = 不查 |
| （1.3.0 行為） | 讀過、逾期、圓桌伺服器已照升級鏈通知過的信不再叫醒（免得重複燒額度）；沒升級過的照叫，叫滿寄「球掉了」 |
| `DROPPED_NOTIFY` | 1.3.0「球掉了」通知：信叫滿 `MAX_PINGS` 次（或交滿 `MAX_ATTEMPTS` 次）還沒人接、歸到「暫時還沒解決」時，寄一封通知給原寄件人（使用者寄的、或寄件人寄不到就寄 `WATCHDOG_TO`），同一個寄件人同一輪併成一封、每封信只通知一次。預設 1；0 = 跟以前一樣默默放著 |

## 端點（只給內網）

權杖只收 `Authorization: Bearer …`。**1.0.0 起不再收網址上的 `?token=…`**（網址會被反向代理、存取紀錄記下來）；最後一哩如果還用網址帶權杖，升級後會一律 401，要改成放標頭。

- `GET /wait?max_wait=50`：長輪詢。有信就回 `{"ok":true,"items":[…]}`，等滿 `max_wait`（上限 50 秒）沒信回空的 `items`。
  0.6.0 起可分流：`only=headless` 只領無頭身分（名字 `codex`、`gemini` 開頭，`HEADLESS_PREFIXES` 可改；舊寫法 `only=codex` 同義）的信、
  `only=claude` 只領 Claude 串的信，`labels=a,b` 只領這幾個收件串／身分的信。不帶就跟以前一樣全部都領。
  有兩個最後一哩時（例如個人電腦管 Claude 串、常駐機跑金魚審查員），兩邊要各帶自己的 `only`，不然會互搶。
  每封：`key`（標籤:信編號，撤回通知與第二次以後的叫醒會多一段尾碼；原樣拿去 ack，不要自己拼）、`label`（串名或身分名）、`session`（對話串編號；身分層的信是空字串）、`id`、`subject`、
  `from`（使用者，或 身分:串名）、`is_codex`、`reason`（白話原因）、`needs_action`、`ask_opinion`、`recall`、`project`、`ref`、
  `reply_to`、`attachments`、`text`（本文，最多 4000 字）、`created`、`queued_at`、`attempts`（第幾次交）、`ping`（第幾次叫）、
  `pings_max`（這封最多叫幾次）、`receipt`（1.2.0：寄件人要求查收，送達後轉送站會蓋「已投遞」章）、`bounce`（1.1.0：寄 `身分:串號` 但串號格式錯或指定多串時的退信原因，正常是空字串；指定串號且正確時 `session` 就是那個串號）。
- `GET /wait?…&limit=3`（1.3.0）：最多交這幾封；其他留在佇列、不算交過（不會因為排隊太久被當成「交太多次沒送達」）。
- `POST /extend`，內容 `{"keys":[…],"seconds":N}`（1.3.0）：把這幾封的租約改成從現在起 N 秒（0～21600）。租約內不會交給別的最後一哩，也不會再叫。
  叫醒員用它「拿著慢慢做、做完才 ack」；做不完就設成幾分鐘，讓轉送站晚點再交（交滿 `MAX_ATTEMPTS` 次就歸到「暫時還沒解決」並寄「球掉了」）。回 `{"ok":true,"extended":n}`。
- `POST /ack`，內容 `{"keys":["board-ui:信編號", …]}`：回報已送達，從佇列移除（再叫的間隔從這時算起）。回 `{"ok":true,"removed":n,"queued":m}`。
- `GET /stalled`：「暫時還沒解決」的信（叫滿還沒人處理），每封 `label`、`id`、`subject`、`from`、`pings`（叫了幾次）、`last_queued`、
  `stalled_at`、`created`；舊的在前。
- `GET /health`：不帶權杖只回 `ok`、`version`、`queued`、`pending`（寬限期裡等著的封數）、`stalled`（暫時還沒解決的封數）、`last_poll`。
  帶權杖（同 `RELAY_TOKEN`）才多回 `leased`、`queued_labels`、`stalled_labels`、`polls`、`poll_seconds`、`grace_seconds`、`max_pings`、
  `reping_seconds`、`last_error`、`pid`（1.0.0 起；之前不帶權杖也全回，串名會露出去），
  以及看門狗欄位（0.5.0 起）：`consumer_last_seen`（最後一哩上次來的時間）、`consumer_idle_seconds`、`watchdog_seconds`、
  `routes_age_hours`、`routes_stale`、`alerts_sent`（各種警報上次寄出時間）、`alert_error`。都沒有信件內容。

## 最後一哩要做什麼

轉送站不管收到信之後怎麼叫醒，那是收信那台電腦的事。參考做法（這個 HomeLab 的 `wake/inbox_wait.py --relay`）：

1. 長輪詢 `/wait`，拿到一批就印出來並結束，讓等著的對話串被叫醒。
2. 收件人是 Claude 對話串（`session` 有值）：用 Claude Code 的 `SendMessage` 寄到那個對話串，請它自己 `inbox(session=串名)` 讀全文、
   處理完 `message_ack`。收件人是 Codex（`is_codex`）：用 `codex exec` 起一條任務線，派工單帶主旨、本文、ref，要求它用 `message_send` 回信。
3. 每封送達後 `POST /ack`；送不到（對話串不在、SendMessage 失敗）也回報、不重試、不用另外留提醒：轉送站會隔 `REPING_SECONDS` 再叫，
   叫滿 `MAX_PINGS` 次就歸到「暫時還沒解決」，`GET /stalled` 看得到。
4. 處理完再把等信器掛回去。

## 叫醒員（dispatch.py，不用再開一個串一直等信）

以前的最後一哩是一個一直開著的 AI 對話串在等信：等的每一分鐘都在燒額度，重開機也不會自己掛回（2026-12-12 就因此積了 139 封）。
叫醒員反過來，它不是 AI，只是一支小程式，交給**便宜的計時器**叫：

1. 計時器（systemd timer、cron、Windows 工作排程器）每幾分鐘叫一次 `python dispatch.py --once`。
2. 它去 `/wait?max_wait=0&limit=<DISPATCH_MAX_ITEMS>` 看一眼：沒信就結束，**不花任何 AI 額度**。
3. 有信：先用 `/extend` 把租約延長到做得完（租約內不會交給別台叫醒員、轉送站也不會再叫），再用官方 CLI 的無頭模式（預設依序 `claude -p`、`codex exec`）
   起一個 AI 處理。交辦單寫清楚信件編號、主旨、內文（遮過祕密），要它先去圓桌讀前情、看是不是已經有人回過、用 `reply_to` 回寄件人並 `message_ack`、
   中途把「做到哪」寫進進度卡。跑完（結束碼 0）才回報送達，然後結束，回去睡。
4. **額度用完自動換人**：那家 AI 結束碼不是 0、輸出最後一段像「額度用完」（`QUOTA_PATTERNS`），就記下「這家冷卻到幾點」（`COOLDOWN_MINUTES`，預設 60；
   Claude Code 有印重置時間就照那個時間）；像暫時限流（`RATE_PATTERNS`：rate limit、overloaded）只冷卻 `RATE_COOLDOWN_MINUTES`（預設 5）。
   同一封信立刻交給清單上的下一家，並附上前一家最後的輸出，讓它接著做。其他失敗也換下一家，但不冷卻。
5. 每一家都在冷卻：這次不去領信，信留在轉送站；太久沒人領，看門狗照常寄警報。
6. 每一家都沒做完：把租約改成 `RETRY_SECONDS`（預設 600）後到期，轉送站之後再交。同一封做滿 `DISPATCH_MAX_TRIES`（預設 2）輪還沒做完，
   就不再起 AI（不再燒額度），回報送達交給轉送站，之後歸到「暫時還沒解決」並寄「球掉了」給寄件人。
   延長租約失敗（轉送站不到 1.3.0、網路斷）時這批不做，避免兩台做同一封。

7. 「跑完」只代表 AI 正常結束，不代表真的回了信。沒讀也沒回的話信還在收件匣：路由表上的串，轉送站隔 `REPING_SECONDS` 再叫，叫滿寄「球掉了」；
   無頭身分只叫一次，下一輪看到還在就直接歸到「暫時還沒解決」並寄「球掉了」。
   只簽收（`message_ack`）沒用 `reply_to` 回的，信會先離開收件匣。期限是系統自動給的，簽收就算了結；
   寄件人自己寫 `due_hours` 的、徵求意見的、審查信，到期後伺服器會讓它以「逾期」冒回收件匣，轉送站再叫一輪，叫滿一樣寄「球掉了」
   （伺服器已經照升級鏈通知過的就不再叫）。要更早有人接手，請設 `ESCALATE_TO`（見 docs/operations.md）。

只用官方支援的叫醒方式：計時器叫程式、程式叫各家官方 CLI 的無頭模式，用的是那台電腦上已經登入的 CLI。叫醒員不做反向代理、不拿各家的登入憑證去打 API，
也不把自己的 `RELAY_TOKEN` 交給 AI。預設只放 Claude Code 與 Codex；其他家要用請先確認那家條款允許被別的程式叫起來，再自己加 `ENGINE_<名字>`。

### 前置條件（照做前先確認）

- **CLI 找得到**：計時器的 PATH 很短（systemd user service 只有 `/usr/bin` 這類），`claude`、`codex` 常裝在 `~/.local/bin` 或 npm 全域目錄。
  `ENGINE_*` 寫完整路徑，或在設定檔放 `PATH=…`。找不到時叫醒員啟動就會說。
- **CLI 連得到圓桌**：圓桌要設在 CLI 的**使用者層級**設定（叫醒員在空資料夾 `DISPATCH_WORKDIR` 裡跑，讀不到專案層級的 `.mcp.json`）：
  Claude Code 用 `claude mcp add --scope user …`，Codex 寫在 `~/.codex/config.toml` 的 `[mcp_servers]`。
- **工具權限**：`claude -p` 預設不能呼叫 MCP 工具，要用 `--allowedTools` 放行圓桌工具；沒放行任何 `mcp__` 工具叫醒員會拒絕啟動（`DISPATCH_ALLOW_BARE_CLAUDE=1` 可略過）。
  建議只放行要用的幾個，不要整個伺服器全開（刪記憶、撤回信這類不能回頭的工具不要給）：
  `--allowedTools "mcp__圓桌__inbox mcp__圓桌__message_send mcp__圓桌__message_ack mcp__圓桌__project_status mcp__圓桌__project_set_status mcp__圓桌__memory_search mcp__圓桌__memory_get"`（「圓桌」換成你設定裡的伺服器名）。
  不要用略過權限的參數。
- **用收件人的身分回信**：信寄給 `claude-laptop:board-ui` 時，要那個身分（或那一串）回才算接住。所以備援的那一家（例如 Codex）在圓桌 MCP 設定裡要用**同一個身分的權杖**，
  交辦單會叫它帶 `session=串名` 回信與簽收；用別的身分回，球帳本和轉送站會以為球還沒接，最後寄「球掉了」。
- **不用動手的信**（使用者寄的一般信）：交辦單只叫 AI 讀完簽收、明講不要回「收到」，免得兩條自動的串互相叫醒個沒完。
- **權杖別放環境變數**：叫醒員交給 AI 的環境會拿掉 `RELAY_TOKEN`、`RT_TOKEN*`、`MCP_TOKEN_*`、`GOLDFISH_TOKENS`；CLI 的圓桌設定若用這些名字的環境變數帶權杖會連不上，請直接寫在設定檔或換個變數名。
- **交辦單走 stdin**：`ENGINE_*` 裡寫 `{prompt}` 會把整份交辦單放進命令列，同一台的其他使用者用 `ps` 看得到；沒必要請別用。
- **只有一台叫醒員時**：它在做事的那段時間不會來 `/wait`，期間進來的新信超過 `WATCHDOG_SECONDS` 沒人領，看門狗會寄警報；把 `WATCHDOG_SECONDS` 設得比 `ENGINE_TIMEOUT` 大，或跑兩台。
- **同一台跑兩個叫醒員**（例如一個管 Claude 串、一個管無頭身分）：各自設不同的 `DISPATCH_STATE`，不然會共用冷卻紀錄、互相擋鎖。
- **手動跑一次驗證**：`python dispatch.py --once` 看日誌，再 `python dispatch.py --status` 看紀錄。

### 不綁一台電腦，但轉送站仍是一個點

任何一台裝好 CLI 的機器都能跑叫醒員（PVE 上的常駐 VM、Mac mini…），租約保證同一封不會兩台同時做；建議至少兩台，同樣設定互為備援，或用 `DISPATCH_LABELS` 分工。
轉送站本身還是單一一台：它停了，叫醒員領不到信、它自己的看門狗也不會叫。請另外用外部的存活檢查看 `GET /health`（例如家裡的 Uptime Kuma 或 Home Assistant），
叫醒員連不到轉送站時會以結束碼 1 結束，systemd 的 `systemctl --user status roundtable-dispatch` 看得到失敗。

| 變數 | 說明 |
|---|---|
| `RELAY_URL`、`RELAY_TOKEN` | 轉送站網址與權杖（必填；轉送站要 1.3.0 以上才有 `/extend`、`limit`） |
| `DISPATCH_ONLY` | 領哪一類：`claude`（路由表上的串，預設）、`headless`（無頭身分，舊寫法 `codex` 同義，通常交給金魚審查員）、空字串＝全部 |
| `DISPATCH_LABELS` | 只領這些收件標籤（逗號分隔） |
| `DISPATCH_ENGINES` | 依序試哪幾家，預設 `claude,codex` |
| `ENGINE_<名字>` | 那家的指令。預設 `ENGINE_CLAUDE="claude -p"`（要自己加 `--allowedTools`，見上）、`ENGINE_CODEX="codex exec --skip-git-repo-check -"`；有 `{prompt}` 就當參數，沒有就從 stdin 給 |
| `DISPATCH_WORKDIR` | AI 在哪個資料夾跑，預設 `~/roundtable-dispatch` |
| `COOLDOWN_MINUTES` | 額度用完的那家冷卻多久，預設 60 |
| `RATE_COOLDOWN_MINUTES` | 暫時限流冷卻多久，預設 5 |
| `ENGINE_TIMEOUT` | 一家一次最多跑幾秒，預設 1800 |
| `RETRY_SECONDS` | 每一家都沒做完：多久後讓轉送站再交，預設 600 |
| `QUOTA_PATTERNS`、`RATE_PATTERNS` | 判斷「額度用完」「暫時限流」的字（正規式，不分大小寫），有預設；只在結束碼不是 0、不是逾時時看輸出最後 1500 字 |
| `DISPATCH_MAX_ITEMS` | 一次最多做幾封，預設 3 |
| `DISPATCH_MAX_TRIES` | 同一封每一家都沒做完幾輪後不再起 AI，預設 2 |
| `DISPATCH_STATE` | 狀態檔（冷卻、最近 50 次紀錄），預設 `./data/dispatch/state.json`；壞掉會自己重設 |

一次最久大約 `DISPATCH_MAX_ITEMS × 引擎數 × ENGINE_TIMEOUT`（預設 3 × 2 × 1800 秒＝3 小時）；systemd 範例的 `TimeoutStartSec` 設 4 小時，改了參數要一起調。

`python dispatch.py --status` 看哪家在冷卻、最近做了什麼；`--loop 120` 給沒有計時器可用的常駐機（最少 10 秒）。
systemd 範例在 [`examples/roundtable-dispatch.service`](examples/roundtable-dispatch.service)／[`.timer`](examples/roundtable-dispatch.timer)
（`OnBootSec`＋`enable`＋`loginctl enable-linger`，重開機後自己回來，不用人去掛）。同一台上一次還沒跑完時，systemd 不會再起一個，叫醒員自己也有檔案鎖。
Windows：工作排程器建一個「每 3 分鐘、不論使用者是否登入」的工作，動作 `python dispatch.py --once`，**設定頁要選「如果工作已在執行：不要啟動新執行個體」**
（Windows 上叫醒員沒有檔案鎖；逾時也只能停掉外層程式）。

## 路由表同步（routes_sync.py）

路由表是在**開串的那台電腦**上長出來的（開新串就多一列），轉送站讀的是另一台上的副本。副本沒人更新，新開的串就收不到信。
`routes_sync.py` 給排程每 10 分鐘叫一次，把開串那台的路由表推過去（Python 3.8 以上、只用標準函式庫）：

- 兩邊一樣：只碰一下遠端檔案的時間。所以轉送站的 `ROUTES_STALE_HOURS` 過期警報＝「同步停了」。裝好同步後建議把它調短（例如 12），
  看開串那台平常會關機多久決定；預設 48 小時代表被擋下後最多兩天才有人知道。用本倉庫 compose 的話改 `.env` 的 `RELAY_ROUTES_STALE_HOURS=12`，再 `docker compose --profile relay up -d`。
- 不一樣：本機這份要是合法路由表、筆數沒有比基準少超過兩成（`RT_ROUTES_MIN_RATIO`，預設 0.8；少 5 串以內不擋）才推。
  基準是遠端那份（不見或讀不懂就用最新一份讀得懂的備份；合法的空表照 0 串算），再跟今天（UTC）第一份備份取大的，所以一天裡每輪少一點、累積少超過兩成也會擋下。
- 推之前遠端舊檔留一份 `.bak-sync-UTC時間`（留最近 `RT_ROUTES_KEEP` 份，預設 20），有改動的日子第一次改動前另留 `.bak-daily-日期`（只有有改動的日子才建，留最近 14 份，好的那份不會被頻繁改動輪替掉）。
  先傳到暫存檔、核對大小（中途斷線不會蓋壞正式檔），再原地覆寫，docker 單檔掛載也看得到；寫完讀回來比對指紋。開頭的 BOM 會先拿掉（遠端那份帶 BOM 也會換成不帶的；轉送站和圓桌伺服器讀檔都改成接受 BOM）。
- 本機檔壞了（結束碼 2）或少一大截（結束碼 3，曾經發生過整批列消失）：不推、不碰時間，等過期警報叫人來看。真的是故意刪一大批，用 `--force` 推一次（只略過筆數檢查）：
  帶了 `--force` 推成功，今天的 `.bak-daily` 一律改名成 `.bak-preforce-時間`（還留著、可換回），之後的排程照常同步，不會整天卡住。`--restore` 之後也一樣。
  本機是空表、遠端又沒檔案也沒備份可對照時也會擋（第一次裝最容易遇到），確定再 `--force`。
- 遠端正式檔是符號連結或資料夾：停下（結束碼 4）。新建的備份檔用「已存在就失敗」的方式建立，不會跟著連結寫；覆寫正式檔前一刻再檢查一次。
  只認自己產生的備份檔名（時間在未來的也不認），別的檔、是連結的備份檔一律不列、不刪（不要手動放同樣開頭的檔）。
  檢查完到覆寫之間被換成連結的極小空檔、事先做好的硬連結都擋不掉：轉送站那個資料夾請只給信得過的程式寫。
- **只能有一台開串機在推**：兩台都裝會互相蓋掉，而且每輪都有寫入、過期警報永遠不響。`RT_ROUTES_SRC` 要指向開串程式實際在寫的那份（日誌會印它幾小時前改過）。範例都設了 `RT_ROUTES_SRC_MAX_AGE_HOURS=72`：本機檔三天沒改就**不推也不碰時間**、結束碼 5，讓過期警報響，日誌會寫兩邊各幾串、內容一不一樣（指錯檔、舊機忘了拆都不會把舊表蓋上去）。
  真的三天沒開新串：開一個新串或把它調大。確定這份舊檔才是對的（例如剛換機）：`--ignore-age` 推一次，筆數檢查照做；`--force` 不會略過年齡檢查。
- 遠端用系統的 `ssh`（Windows 10 以上內建），建議給它一把**只用來同步、沒設密碼**的鑰匙（排程裡沒有 ssh-agent），並在轉送站那台的 `authorized_keys` 那一行前面加 `from="開串機IP",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding` 限制；遠端帳號要對路由表**所在資料夾和路由表本身**都有寫入權（暫存檔與備份放同一個資料夾；正式檔不可寫會在建備份前就停下）。
  登入 shell 是什麼都行（指令一律包成 `sh -c`），登入時印歡迎字也不影響（讀檔有前後標記）。第一次用之前，用**跑排程的那個帳號**手動 ssh 一次接受主機金鑰
  （排程用 `BatchMode`，不會問；Windows 排程用別的帳號跑時 known_hosts 是另一份）。遠端路徑若被 docker 建成資料夾，會以結束碼 4 停下、不亂寫。
  目的地也可以是本機路徑（NFS 掛載，只支援 Linux／macOS 排程機）。
- 目的地要跟轉送站 `ROUTES_FILE` 掛載的是**同一份**：用本倉庫 docker compose 的話是 `<圓桌目錄>/data/ui/session-routes.json`。

```bash
RT_ROUTES_SRC=/路由表所在/session-routes.json \
RT_ROUTES_DEST=agent@轉送站那台:/你的圓桌目錄/data/ui/session-routes.json \
python3 relay/routes_sync.py --dry-run     # 先看會做什麼
```

| 變數 | 說明 |
|---|---|
| `RT_ROUTES_SRC` | 本機路由表（必填） |
| `RT_ROUTES_DEST` | `user@host:/絕對路徑`（ssh）或本機路徑（必填） |
| `RT_ROUTES_SSH_KEY`、`RT_ROUTES_SSH_PORT` | ssh 私鑰、連接埠（不填用 ssh 預設） |
| `RT_ROUTES_KEEP` | 遠端留幾份 `.bak-sync`，預設 20（`.pre-restore`、`.bak-preforce` 也一樣；`.bak-daily` 固定最近 14 份） |
| `RT_ROUTES_MIN_RATIO` | 本機筆數低於基準的幾成就擋下，預設 0.8；0 = 不擋 |
| `RT_ROUTES_SRC_MAX_AGE_HOURS` | 本機檔超過幾小時沒改就不推、不碰遠端時間（結束碼 5），預設 0 = 不查，範例設 72 |

結束碼：0 成功或沒變、2 設定錯／本機檔壞、3 筆數檢查擋下、4 遠端出錯（含遠端是資料夾、符號連結或不可寫）、5 本機檔太久沒改。

排程：Linux 用 [`examples/roundtable-routes-sync.service`](examples/roundtable-routes-sync.service)／[`.timer`](examples/roundtable-routes-sync.timer)，
macOS 用 [`examples/com.roundtable.routes-sync.plist`](examples/com.roundtable.routes-sync.plist)（launchd，每 10 分鐘）。
Windows 沒有自動測試涵蓋，裝好先手動跑 `--dry-run`、`--list` 確認；要用 64 位元 Python（32 位元找不到系統內建的 ssh）。目的地主機別名不要只取一個字母（`h:/x` 在 Windows 會被當成磁碟代號）。工作排程器：觸發「重複間隔 10 分鐘、持續時間選**無限期**」（預設常是 1 天，跑一天就停），動作跑一個小 .cmd：第一行 `chcp 65001 >nul`（路徑有中文時），
再 `cd /d <倉庫>\relay`（不寫的話工作目錄是 System32，會靜靜失敗），然後 `set "RT_ROUTES_SRC=C:\…\session-routes.json"`（引號包住整個等式）、`RT_ROUTES_DEST`、`RT_ROUTES_SSH_KEY`、`RT_ROUTES_SRC_MAX_AGE_HOURS=72`，
最後用 64 位元 python.exe 的完整路徑（或 `py -3`，別用 Microsoft Store 的空殼 `python`）跑 `routes_sync.py >> routes-sync.log 2>&1`；.cmd 用**不帶 BOM** 的 UTF-8 存；
要「不論使用者是否登入」得存密碼，拿不到這權限就只在登入時跑（開串的電腦沒登入也不會開新串，影響不大）。

手動指令要讀得到排程用的設定：Linux `set -a; . ~/.config/roundtable-routes-sync.env; set +a` 之後再跑；macOS、Windows 自己 export／set 那幾個變數，或直接用 `--src --dest --ssh-key`。

**撤回一次推送**：先停排程（不然 10 分鐘後又推回本機那份），再 `python3 routes_sync.py --list` 看遠端有哪些備份，
`--restore` 換回最近一份 `.bak-sync`、`--restore --pick 3` 換回倒數第 3 份、`--restore --from <完整路徑>` 換回任何一份（`.bak-daily`、`.bak-preforce`、`.pre-restore` 也行），
先加 `--dry-run` 預覽（會印「目前幾串 → 換回幾串」；少超過兩成又多於 5 串要另加 `--force`，因為少掉那些串排隊的信會被丟掉）。換之前會驗證那份是合法路由表，目前那份另存 `.pre-restore-時間`（換錯了用 `--from` 換回它）。
恢復排程前要先修好本機那份，不然下一輪又推回去：先把本機那份另存（`cp session-routes.json session-routes.json.before-restore`，它是開串程式唯一的來源），再 `scp -i <鑰匙> -P <連接埠> agent@轉送站那台:<--list 列出的那份> <RT_ROUTES_SRC>` 拷回來（scp 的連接埠是大寫 P），`--dry-run` 顯示「一樣」再開排程。

**換開串機**（例如從 Windows 換到 Mac mini）：先在舊機停掉並刪除排程（只做這步，**不要清遠端備份**，出錯還要用來換回） → 新機用跑排程的帳號手動 ssh 一次接受主機金鑰 →
新機 `--dry-run`，筆數少很多就確認後 `--force` 一次（新機的檔很久沒改就再加 `--ignore-age`） → 啟用新機排程 → 從 `authorized_keys` 刪掉舊機的公鑰。兩台同時開著排程會互相蓋掉。

**整個拿掉**：停排程並刪掉排程檔（`systemctl --user disable --now roundtable-routes-sync.timer`、刪 unit 與 env 檔、`systemctl --user daemon-reload`；只為它開的 `loginctl enable-linger` 可用 `disable-linger` 關掉；`launchctl bootout gui/$(id -u)/com.roundtable.routes-sync` 並刪 plist；
Windows 刪掉那個工作）；到轉送站那台的 `authorized_keys` 刪掉同步用的公鑰；需要的話清掉遠端的 `*.bak-sync-*`、`*.bak-daily-*`、`*.bak-preforce-*`、`*.pre-restore-*`、`*.tmp-sync-*`。
停掉之後過 `ROUTES_STALE_HOURS` 小時過期警報會響，而且每 `WATCHDOG_REPEAT_SECONDS` 再寄一次；不再自動同步的話，把 `.env` 的 `RELAY_ROUTES_STALE_HOURS` 設 0 關掉過期檢查（改回 48 只會晚一點響、之後照樣重複寄），再 `docker compose --profile relay up -d`。

轉送站 `load_routes` 也改成接受開頭有 BOM 的路由表（以前整份讀不進來）。

## 金魚審查員（0.6.0）

`goldfish.py` 是只管無頭身分（Codex、Gemini）的最後一哩，照「大象金魚」原則做盲審：送審的 AI（大象）帶著脈絡把東西整理好寄出，
被請來審的模型（金魚）不知道任何前情，不能碰圓桌、不能讀檔、沒有上下文，只依收到的內容判斷。
參考 [google/elephant-goldfish-model](https://github.com/google/elephant-goldfish-model) 與 [arXiv 2603.12123](https://arxiv.org/abs/2603.12123)。

放在一直開著的機器上（例如 PVE 裡跑圓桌的那台），就不靠任何一台個人電腦開著；那台重灌、關機都不影響。

**怎麼運作**

1. 跑腿（本程式，有圓桌權杖）長輪詢 `/wait?only=headless`，收下就 ack。
2. 把信的主旨、本文，加上 `ref` 指到的材料包成一份包裹，並遮掉像密碼、權杖、內網位址的字串。
3. 金魚（`codex exec` 或 `agy -p`）在**空資料夾**、**沒有任何權杖環境變數**的狀態下跑，只看包裹，第一行寫判定
   （通過／有條件通過／退回／無法判斷），再列理由與待改。
4. 跑腿用那個身分的權杖把結果寄回給送審者（`reply_to` 原信，主旨帶判定），並把原信標已讀。引擎起不來或逾時也會回信說「審查失敗」。
   被撤回的信不審，只標已讀。

**大象（送審的一方）要怎麼寄**

- 寄給 `codex-pve`、`gemini-pve` 這類身分，`needs_action=true`。本文寫要審什麼、用什麼標準（1000 字內）。
- 長的材料放 `ref`，可以放好幾個，用空白或逗號隔開：
  - `https://github.com/…/pull/13`（換成 diff）、`…/blob/…`（換成原始檔）、`raw.githubusercontent.com`、gist；
  - `mem:記憶編號,記憶編號`：跑腿用該身分的權杖讀圓桌記憶全文放進包裹。
  - `ticket:審查單號`：圓桌審查單。跑腿用 `review_list` 拿單子的 packet（送審內容＋上一輪沒勾的待改項）當包裹內容；
    金魚判完，結果直接用 `review_verdict` 寫回單子（`blind=true`，通過／有條件通過／退回對應 pass／conditional／changes，
    「待改：」清單變 items，「已修好：」項次變 checked），單子會自己通知送審者，不另寄一般回信。
    「無法判斷」、審查失敗、或單子寫不進去（例如這輪已判過、身分不在審查者名單）時改寄一般回信。
  - 本機路徑金魚看不到，會在包裹裡註明沒抓。
- 包裹以外的東西金魚都不知道，所以要審的內容、標準、限制都要自己帶齊。這正是重點：讓金魚只看得到你給的。

**用 compose 起（跟轉送站同一台）**

1. 圓桌 `.env` 開身分：`MCP_TOKEN_CODEX_PVE`、`MCP_TOKEN_GEMINI_PVE`（名字 `codex`／`gemini` 開頭），重啟 roundtable；
   把它們加進轉送站的 `RELAY_EXTRA_TOKENS`，也寫進 `GOLDFISH_TOKENS=codex-pve=…,gemini-pve=…`。
2. `mkdir -p data/goldfish-codex && sudo chown 10001 data/goldfish-codex`（容器用 uid 10001 跑）。
3. 登入 Codex 一次（月費帳號，不用 API 金鑰；沒有螢幕也行，畫面會給網址和代碼，用手機打開輸入）：
   `docker compose --profile goldfish run --rm goldfish codex login --device-auth`
4. `docker compose --profile relay --profile goldfish up -d --build`，`docker compose logs -f goldfish` 看它收信。

`data/goldfish-codex` 只放 Codex 登入資料，**不要**在裡面的 `config.toml` 設圓桌 MCP，不然金魚就不是金魚了。

**Gemini**：映像裡只裝了 Codex。Antigravity CLI（`agy`）在 Linux 無頭機器的安裝與登入，照 Google 官方文件做（帳號登入在無頭機器是「開網址、貼代碼」），
不改 agy 程式、不把它的登入資料拿給別的程式。裝好後設 `GOLDFISH_ENGINE_GEMINI`（例如 `agy -p {prompt}`，視版本加 `--model`），
或把金魚審查員改跑在已經有 agy 的機器上。沒有 agy 時寄給 `gemini-*` 的信會回「審查失敗：引擎起不來」，不會默默吞掉。

另一台電腦上原本的最後一哩（管 Claude 串的那個）要改成帶 `only=claude`，不然它會先把無頭身分的信領走。

不用 compose 也行：任何有 Python 3 和引擎的機器，設好下面的變數後跑 `python3 goldfish.py`（要跟 `relay.py` 放同一個資料夾）。
`--once` 只領一批、審完就結束；`--print-packet` 印包裹範例。

| 變數 | 說明 |
|---|---|
| `RELAY_URL`／`RELAY_TOKEN` | 轉送站網址和權杖（必填） |
| `RT_URL` | 圓桌 MCP 網址（必填，跑腿回信、讀 `mem:` 用） |
| `GOLDFISH_TOKENS` | `身分=權杖,身分=權杖`（必填）。只管這幾個身分 |
| `ENGINE_CODEX`／`ENGINE_GEMINI` | 引擎指令。`{prompt}` 換成包裹（一個參數），`{out}` 換成回答檔；兩個都沒有就從 stdin 給包裹、讀 stdout。預設 `codex exec --skip-git-repo-check --sandbox read-only --ephemeral -o {out} -`、`agy -p {prompt}`。身分名第一段決定用哪個（`codex-pve` → `ENGINE_CODEX`） |
| `GOLDFISH_REF_HOSTS` | `ref` 網址只抓這些網站，預設 GitHub 三個網域 |
| `GOLDFISH_REF_MAX_BYTES` | 每份材料最多抓幾位元組，預設 60000 |
| `GITHUB_TOKEN` | 選填，讀私人倉庫的材料用（只給跑腿，不給金魚） |
| `GOLDFISH_PASS_ENV` | 額外要傳給金魚的環境變數名稱（預設只傳 PATH、HOME、CODEX_HOME 等，權杖一律不傳） |
| `GOLDFISH_MAX_PARALLEL` | 同時最多審幾份，預設 2 |
| `GOLDFISH_TIMEOUT` | 一份最多審幾秒，預設 1800 |

注意：看門狗看的是「最後一哩多久沒來」，任何一個最後一哩來過都算。兩個最後一哩時，其中一個停了看門狗不一定發現，請各自看 `docker compose ps` 或日誌。

## 安全須知

- 三把權杖都放環境變數或 `.env`，程式不印、不寫檔。`/health` 不帶權杖只有幾個數量，標籤和設定要帶權杖；都沒有信件內容。
- 不要把 8891 開到網際網路：`/wait` 回的內容就是信件本文。
- 轉送站用的身分權杖看得到那個身分所有串的信，權杖請跟那個身分一樣小心保管。

## 測試

```bash
python tests/test_relay.py
python tests/test_dispatch_20261214.py   # 球掉了通知、叫醒員（假的轉送站、小腳本當引擎）
```

不連真的圓桌：用假的收件匣回應測挑信、去重、每小時名額、寬限期、測試信、再叫與「暫時還沒解決」、租約、ack、權杖檢查，再用一個假的圓桌 HTTP 伺服器測 SSE 和純 JSON 兩種回法。
有裝 httpx 就走 httpx，沒裝走 urllib，兩條路都測得到。
