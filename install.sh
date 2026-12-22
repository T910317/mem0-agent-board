#!/usr/bin/env bash
# 圓桌一鍵安裝與小工具。說明見 README.md。
#   ./install.sh                 第一次安裝：產生 .env（隨機密碼與權杖）、建資料夾、建置並啟動、跑一次自我檢查
#   ./install.sh add-agent 名字   多加一個 AI 身分（產生權杖、重啟圓桌）
#   ./install.sh client 名字      印出這個身分接 Claude Code、Codex 要貼的設定（含權杖，只印在你自己的終端機）
#   ./install.sh check           自我檢查：各服務狀態、儲存層連不連得上、MCP 能不能讀寫、embedding 能不能用
#   ./install.sh migrate [參數]   把 Mem0 裡的記憶搬進圓桌自己的表（rt_memories）並逐區核對；不會自動切換後端（參數見 tools/migrate_store.py）
#   ./install.sh upgrade         1.0.0 升 2.0.0：備份 → 補 .env → 用 Mem0 後端起新版 → 搬資料 → 核對過才把 RT_STORE 切成 pg
#   ./install.sh update          自動更新：遠端有新提交才拉下來、重建、驗收，沒過就退回原版；成功失敗都記到圓桌 versions 專案（排程用法見 docs/operations.md）
#   ./install.sh --with-mem0     安裝時一起裝 Mem0 並用它當儲存層（RT_STORE=mem0，行為同 1.0.0）；已裝好的再跑一次只會補上 Mem0 容器
#   ./install.sh --lan           新裝時讓區網其他電腦也連得到（RT_BIND=0.0.0.0）；不加只給本機與本機的反向代理連
#   ./install.sh --with-relay    安裝時一起啟用轉送站（選用；已裝好的再跑一次也可以補上，見 relay/README.md）
# 可用環境變數（不想互動時）：RT_AGENTS=claude,codex  RT_PORT=8890  RT_PUBLIC_URL=https://圓桌網址  RT_PROFILES=mem0,relay
set -euo pipefail
cd "$(dirname "$0")"
# 建置時把提交編號帶進映像（帶權杖的 /health 回 commit），對得回確切的程式；不是 git 下載的就是 unknown
export RT_COMMIT="${RT_COMMIT:-$(git rev-parse --short=12 HEAD 2>/dev/null || echo unknown)}"

say() { printf '%s\n' "$*"; }
die() { printf '錯誤：%s\n' "$*" >&2; exit 1; }
rnd() { openssl rand -hex "$1" 2>/dev/null || head -c "$1" /dev/urandom | od -An -tx1 | tr -d ' \n'; }
probe_host() { local b; b=$(envget "${1:-RT_BIND}"); case "${b:-127.0.0.1}" in 0.0.0.0|::|'[::]') printf 127.0.0.1 ;; \[*) printf '%s' "$b" ;; *:*) printf '[%s]' "$b" ;; *) printf '%s' "${b:-127.0.0.1}" ;; esac; }  # 自我檢查連哪個位址：只綁某個 IP 時 127.0.0.1 連不到
envget() { grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- | sed -E "s/^'([^']*)'([[:space:]]+#.*)?\$/\1/;t;s/[[:space:]]+#.*\$//;s/[[:space:]]+\$//" || true; }   # 沒這個鍵就印空字串；不加 || true 的話 pipefail 會讓 p=$(envget …) 這種賦值把整個腳本停掉（1.0.0 的 .env 沒有 COMPOSE_PROFILES，upgrade 就在這裡默默結束）
envset() { sed -i "/^$1=/d" .env; [ -z "$(tail -c1 .env)" ] || echo >> .env; printf '%s=%s\n' "$1" "$2" >> .env; }        # 改一個值（沒有就加在最後）
envdefault() { grep -qE "^$1=.+" .env || envset "$1" "$2"; }                    # 沒設（或是空的）才補預設值
valid_name() { [[ "$1" =~ ^[a-z][a-z0-9]*(-[a-z0-9]+)*$ ]] && [ "${#1}" -le 40 ] && [[ ! "$1" =~ ^(user|all)$ ]]; }
var_of() { printf 'MCP_TOKEN_%s' "$(printf '%s' "$1" | tr 'a-z-' 'A-Z_')"; }
port() { local p; p=$(envget RT_PORT); printf '%s' "${p:-8890}"; }
base_url() {  # 有 RT_PUBLIC_URL 用它；只綁本機（預設）就給 127.0.0.1，綁全部介面才給區網 IP
  local u b; u=$(envget RT_PUBLIC_URL); b=$(envget RT_BIND)
  if [ -n "$u" ]; then printf '%s' "$u"
  elif [ "${b:-127.0.0.1}" = 0.0.0.0 ]; then printf 'http://%s:%s' "$(hostname -I 2>/dev/null | awk '{print $1}')" "$(port)"
  else printf 'http://%s:%s' "$(probe_host)" "$(port)"; fi
}
store_kind() { local s; s=$(envget RT_STORE); printf '%s' "${s:-pg}"; }        # pg（預設）、pg-split（3.5 按種類拆表）或 mem0
pg_user() { local u; u=$(envget PG_USER); printf '%s' "${u:-roundtable}"; }
pg_db() { local d; d=$(envget PG_DB); printf '%s' "${d:-roundtable}"; }
has_profile() { case ",$(envget COMPOSE_PROFILES)," in *,"$1",*) return 0 ;; *) return 1 ;; esac; }
add_profile() { has_profile "$1" || { local p; p=$(envget COMPOSE_PROFILES); envset COMPOSE_PROFILES "${p:+$p,}$1"; }; }
mem0_enabled() { has_profile mem0; }

need_docker() {
  command -v docker >/dev/null || die "找不到 docker。請先裝 Docker Engine（https://docs.docker.com/engine/install/）。"
  docker compose version >/dev/null 2>&1 || die "找不到 docker compose（v2）。請裝 docker-compose-plugin。"
  docker info >/dev/null 2>&1 || die "目前的帳號不能用 docker。請用 sudo 執行，或把帳號加進 docker 群組後重新登入。"
}

mcp_call() {  # mcp_call 權杖 工具名 JSON參數 → 印出回應
  curl -s -m 60 -H "Authorization: Bearer $1" -H "Content-Type: application/json" \
    -H "Accept: application/json, text/event-stream" -H "X-RT-Digest: 0" \
    -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"$2\",\"arguments\":$3}}" \
    "http://$(probe_host):$(port)/mcp"
}

write_env() {
  local agents="${RT_AGENTS:-}"
  if [ -z "$agents" ] && [ -t 0 ]; then
    say "要接上圓桌的 AI 各取一個名字（小寫英數、可用連字號，例如 claude、codex-laptop、hermes）。"
    read -rp "名字，用逗號隔開 [claude,codex]: " agents
  fi
  agents="${agents:-claude,codex}"
  local old_umask; old_umask=$(umask)
  umask 077  # .env 只給自己讀
  {
    say "# 圓桌設定。由 install.sh 產生，裡面都是密碼和權杖：不要提交、不要貼到別處。"
    say "POSTGRES_PASSWORD=$(rnd 24)"
    say "# 儲存層：pg＝圓桌直接寫 Postgres 的 rt_memories 表（2.0.0 預設）；mem0＝沿用 Mem0 當儲存層（./install.sh --with-mem0）。"
    say "RT_STORE=$([ "$WITH_MEM0" = 1 ] && printf mem0 || printf pg)"
    say "PG_USER=roundtable"
    say "PG_DB=roundtable"
    say "EMB_DIMS=1024"
    say "# Mem0 的管理金鑰：只有 RT_STORE=mem0 會用到，先產生好，之後要加裝 Mem0 不用再改。"
    say "MEM0_API_KEY=$(rnd 32)"
    say "MEM0_JWT_SECRET=$(rnd 48)"
    say "# 公告欄網頁登入（/board）。登入後可在網頁上改密碼。"
    say "BOARD_USER=roundtable"
    say "BOARD_PASSWORD=$(rnd 12)"
    say "# 每個 AI（或每台裝置）一把權杖：MCP_TOKEN_<名字>，名字大寫、連字號寫成底線。"
  } > .env
  IFS=',' read -ra arr <<< "$agents"
  for a in "${arr[@]}"; do
    a=$(printf '%s' "$a" | tr -d ' ' | tr 'A-Z' 'a-z')
    [ -z "$a" ] && continue
    valid_name "$a" || { rm -f .env; die "名字「$a」不行：只能小寫英數和連字號、英文字母開頭，也不能叫 user 或 all。"; }
    say "$(var_of "$a")=$(rnd 24)" >> .env
  done
  {
    say "# 其他設定（可不改）"
    say "RT_PORT=${RT_PORT:-8890}"
    say "# 預設只讓本機（和本機的 HTTPS 反向代理）連；別台電腦要直連就改 0.0.0.0（只限信任的內網，權杖會以明碼傳送）"
    say "RT_BIND=${RT_BIND:-$([ "$WITH_LAN" = 1 ] && printf 0.0.0.0 || printf 127.0.0.1)}"
    say "RT_PUBLIC_URL=${RT_PUBLIC_URL:-}"
    say "TZ_OFFSET_HOURS=${TZ_OFFSET_HOURS:-8}"
    say "MCP_ALIASES="
    say "PERSONA_NAMES="
    say "PERSONA_OWNERS="
    say "# 選配的容器（mem0、relay），由 --with-mem0、--with-relay 填；docker compose up -d 會自動帶上"
    say "COMPOSE_PROFILES="
  } >> .env
  chmod 600 .env
  umask "$old_umask"
  say "已產生 .env（權限 600）。身分：$agents；儲存層：$(store_kind)"
}

prepare_dirs() {
  mkdir -p data/postgres data/models data/mem0-history data/uploads data/reviews data/board-auth data/metrics \
           data/ui/stable data/ui/preview data/skills/skills data/skills/tools data/skill-inbox
  for f in board.html memory.html versions.html monitor.html usage.html; do
    [ -f "data/ui/stable/$f" ] || cp "ui/$f" "data/ui/stable/$f"
    [ -f "data/ui/preview/$f" ] || cp "ui/$f" "data/ui/preview/$f"
  done
  cp ui/page-runtime.js data/ui/page-runtime.js  # 五頁共用的預載與換頁程式，是程式不是頁面：每次都換成這一版
  if [ ! -f data/ui/preview/publish-record.json ]; then  # 登記預覽五頁的指紋：之後有人直接改預覽檔，伺服器會擋下「採用」
    {
      printf '{\n "revision": 1,\n "version": "%s",\n "by": "install",\n "at": "%s",\n "sha256": {\n' \
        "$(grep -o 'name="board-version" content="[^"]*"' data/ui/preview/board.html | head -1 | cut -d'"' -f4)" "$(date -Iseconds)"
      printf '  "board.html": "%s",\n' "$(sha256sum data/ui/preview/board.html | cut -d' ' -f1)"
      printf '  "memory.html": "%s",\n' "$(sha256sum data/ui/preview/memory.html | cut -d' ' -f1)"
      printf '  "versions.html": "%s",\n' "$(sha256sum data/ui/preview/versions.html | cut -d' ' -f1)"
      printf '  "monitor.html": "%s",\n' "$(sha256sum data/ui/preview/monitor.html | cut -d' ' -f1)"
      printf '  "usage.html": "%s"\n }\n}\n' "$(sha256sum data/ui/preview/usage.html | cut -d' ' -f1)"
    } > data/ui/preview/publish-record.json
  fi
  [ -f data/skills/manifest.json ] || printf '{\n "generated": "",\n "skills": []\n}\n' > data/skills/manifest.json
  cp client/roundtable_skills_sync.py data/skills/tools/roundtable_skills_sync.py ||
    say "注意：data/skills 改不動（交給 rt-skills 帳號管了？），技能同步程式沒更新；要更新請用 sudo 再跑一次"
  # 容器用 root 寫過之後這個資料夾就是 root 的，一般帳號改不動；已經是 700 就不用改，不要讓重跑安裝停在這裡
  [ "$(stat -c %a data/board-auth 2>/dev/null)" = 700 ] || chmod 700 data/board-auth || say "注意：data/board-auth 的權限改不動，請用 sudo chmod 700 data/board-auth"
}

wait_ready() {
  say "等各服務就緒（第一次要下載 embedding 模型約 640MB、建置映像，可能要 5～15 分鐘）…"
  local i
  for i in $(seq 1 180); do
    if curl -fsS -m 3 "http://$(probe_host):$(port)/health" >/dev/null 2>&1; then say "圓桌已啟動。"; return 0; fi
    if [ $((i % 6)) -eq 0 ]; then
      say "  還在等（$((i * 10 / 60)) 分鐘）：$(docker compose ps --format '{{.Service}}={{.Status}}' 2>/dev/null | tr '\n' ' ')"
    fi
    sleep 10
  done
  docker compose ps
  die "30 分鐘內沒有就緒。看紀錄：docker compose logs --tail 50 embed mem0 roundtable"
}

health_of() { local cid; cid=$(docker compose ps -q "$1" 2>/dev/null); [ -n "$cid" ] && docker inspect -f '{{.State.Health.Status}}' "$cid" 2>/dev/null || printf 'none'; }

wait_healthy() {  # wait_healthy 服務 分鐘：等那個容器的 healthcheck 變 healthy
  say "等 $1 就緒（最多 $2 分鐘）…"
  local i
  for i in $(seq 1 $(( $2 * 6 ))); do
    [ "$(health_of "$1")" = healthy ] && { say "$1 已就緒。"; return 0; }
    if [ $((i % 6)) -eq 0 ]; then say "  還在等（$((i / 6)) 分鐘）：$1=$(health_of "$1")"; fi
    sleep 10
  done
  docker compose ps
  die "$1 在 $2 分鐘內沒有就緒。看紀錄：docker compose logs --tail 50 $1"
}

ok_call() { printf '%s' "$1" | grep -q '"isError":false'; }

# embedding 模型檔的指紋（V4.3 審查 E12）：第一次檢查時把 SHA-256 記進 .env 的 EMB_MODEL_SHA256，之後每次比對；
# 對不上就是檔案被換過或壞了。要換模型、或要用官方公布的指紋，直接改 .env 的 EMB_MODEL_SHA256。
model_check() {
  local mf sum want
  mf=$(find -L data/models -type f -name '*Qwen3-Embedding-0.6B-Q8_0.gguf' 2>/dev/null | head -1)
  if [ -z "$mf" ]; then say "  模型檔還沒下載（data/models 裡找不到），略過指紋檢查"; return 0; fi
  sum=$( { sha256sum "$mf" 2>/dev/null || shasum -a 256 "$mf" 2>/dev/null; } | awk '{print $1}')
  if [ -z "$sum" ]; then say "✗ 讀不到模型檔算指紋：$mf（權限？）"; return 1; fi
  want=$(envget EMB_MODEL_SHA256)
  if [ -z "$want" ]; then envset EMB_MODEL_SHA256 "$sum"; say "✓ 模型檔指紋第一次記下（.env 的 EMB_MODEL_SHA256）：${sum:0:16}…"
  elif [ "$sum" = "$want" ]; then say "✓ 模型檔指紋跟 .env 記的一致"
  else say "✗ 模型檔指紋跟 .env 記的不一致：檔案被換過或壞了。刪掉 $mf 讓它重新下載，或確認來源後改 .env 的 EMB_MODEL_SHA256"; return 1; fi
}

check() {
  [ -f .env ] || die "還沒安裝（找不到 .env）。"
  local tok resp ok=1 jar code kind n rel cmt
  tok=$(grep -E '^MCP_TOKEN_' .env | head -1 | cut -d= -f2-)
  kind=$(store_kind)
  docker compose ps --format '  {{.Service}}：{{.Status}}'
  resp=$(curl -fsS -m 5 -H "Authorization: Bearer $tok" "http://$(probe_host):$(port)/health" || true)
  if [ -n "$resp" ]; then say "✓ /health 正常"; else say "✗ /health 連不上"; ok=0; fi
  rel=$(printf '%s' "$resp" | grep -o '"release": *"[^"]*"' | cut -d'"' -f4 || true)
  cmt=$(printf '%s' "$resp" | grep -o '"commit": *"[^"]*"' | cut -d'"' -f4 || true)
  [ -n "$rel" ] && say "  執行中的版本：$rel（提交 ${cmt:-unknown}）"
  if printf '%s' "$resp" | grep -q "\"store\": *\"$kind\""; then say "✓ 儲存層是 $kind（跟 .env 的 RT_STORE 一致）"
  else say "✗ /health 回的儲存層跟 .env 的 RT_STORE=$kind 不一致（改過 .env 要 docker compose up -d roundtable）：${resp:0:200}"; ok=0; fi
  if printf '%s' "$resp" | grep -q '"store_ok": *true'; then say "✓ 儲存層連得上（store_ok）"; else say "✗ 儲存層連不上（store_ok 不是 true）"; ok=0; fi
  case "$kind" in
    pg|pg-split)
      tbl=$([ "$kind" = pg-split ] && printf rt_mem || printf rt_memories)
      if n=$(docker compose exec -T postgres psql -U "$(pg_user)" -d "$(pg_db)" -Atc "select count(*) from $tbl" 2>/dev/null); then
        say "✓ Postgres 可以查 $tbl（$n 筆）"
      else say "✗ Postgres 查不到 $tbl（PG_USER=$(pg_user)、PG_DB=$(pg_db)；看 docker compose logs --tail 30 postgres roundtable）"; ok=0; fi
      ;;
    mem0)
      if docker compose exec -T mem0 python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/docs', timeout=4)" >/dev/null 2>&1; then
        say "✓ Mem0 /docs 正常"
      else say "✗ Mem0 /docs 連不上（看 docker compose logs --tail 30 mem0）"; ok=0; fi
      ;;
    *) say "✗ RT_STORE 只能是 pg、pg-split 或 mem0，現在是 $kind"; ok=0 ;;
  esac
  resp=$(mcp_call "$tok" inbox '{}' || true)
  if ok_call "$resp"; then say "✓ MCP 讀取正常（inbox）"; else say "✗ MCP 讀取失敗：${resp:0:300}"; ok=0; fi
  resp=$(mcp_call "$tok" claim_create '{"project":"selfcheck","target":"install-selfcheck","summary":"安裝自我檢查，馬上放掉"}' || true)
  if ok_call "$resp" && ok_call "$(mcp_call "$tok" claim_release '{"project":"selfcheck","target":"install-selfcheck"}' || true)"; then
    say "✓ MCP 寫入正常（登記認領再放掉）"
  else say "✗ MCP 寫入失敗：${resp:0:300}"; ok=0; fi
  resp=$(mcp_call "$tok" memory_search '{"query":"安裝自我檢查"}' || true)
  if ok_call "$resp"; then say "✓ 搜尋正常（儲存層與 embedding 都通）"; else say "✗ 搜尋失敗：${resp:0:300}"; ok=0; fi
  jar=$(mktemp)
  code=$(printf "%s" "$(envget BOARD_PASSWORD)" | curl -s -m 10 -o /dev/null -w '%{http_code}' -c "$jar" --data-urlencode "u=$(envget BOARD_USER)"            --data-urlencode "p@-" "http://$(probe_host):$(port)/board/login" || true)
  if [ "$code" = 303 ] && curl -fsS -m 10 -b "$jar" -o "$jar.html" "http://$(probe_host):$(port)/board" && grep -q 'name="board-version"' "$jar.html"; then
    say "✓ 公告欄可以登入"
  elif [ "$code" = 401 ] && docker compose exec -T roundtable test -f /board-auth/credential.json 2>/dev/null; then
    say "－ 公告欄密碼在網頁上改過，.env 那組登不進去是正常的，略過這項"
  else say "✗ 公告欄登入失敗（HTTP $code）。"; ok=0; fi
  rm -f "$jar" "$jar.html"
  model_check || ok=0
  if relay_enabled; then
    local rp; rp=$(envget RELAY_PORT); rp="${rp:-8891}"
    if curl -fsS -m 5 "http://$(probe_host RELAY_BIND):$rp/health" >/dev/null 2>&1; then say "✓ 轉送站 /health 正常"; else say "✗ 轉送站 /health 連不上（看 docker compose logs --tail 30 relay）"; ok=0; fi
  fi
  [ "$ok" = 1 ] && say "自我檢查全部通過。" || die "自我檢查有項目失敗，見上面。"
}

# ── 自動更新（./install.sh update）──────────────────────────────────────────
# 給排程（systemd timer／cron）每幾分鐘叫一次：遠端分支沒新提交就安靜結束；有就拉下來、重建、驗收，
# 驗收沒過自動退回原本的提交再重建一次。成功、退回、擋下都以 .env 第一個權杖的身分記一筆到圓桌 versions 專案。
# 設定（放 .env 或環境變數）：RT_UPDATE_REMOTE（預設 origin）、RT_UPDATE_BRANCH（預設 main）、
#   RT_UPDATE_NAME（登記用的服務名，預設「圓桌@主機名」）、RT_UPDATE_MAJOR=1（允許大版號跳號，預設擋下等人處理）
rel_of() { git show "$1:server/server.py" 2>/dev/null | grep -m1 -E '^RT_RELEASE = ' | cut -d'"' -f2 || true; }

note_blocked() {  # note_blocked 提交 內文：同一個提交、同一個原因只記一次，不然排程每 10 分鐘洗一筆
  [ "$(cat .update.blocked 2>/dev/null)" = "$1 $2" ] && return 0
  note_version "$2"
  printf '%s' "$1 $2" > .update.blocked
}

note_version() {  # note_version 內文：記到圓桌 versions（失敗只印一行，不擋更新）
  local tok body resp
  tok=$(grep -E '^MCP_TOKEN_' .env | head -1 | cut -d= -f2-)
  body=$(printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g')
  resp=$(mcp_call "$tok" memory_add "{\"type\":\"note\",\"project\":\"versions\",\"content\":\"$body\",\"session\":\"auto-update\"}" || true)
  ok_call "$resp" && say "已登記到圓桌 versions。" || say "（登記到圓桌失敗：${resp:0:200}）"
}

update_gate() {  # 新版驗收：/health 帶權杖、提交編號對得上、儲存層通、MCP 讀與搜尋都正常；不碰公告欄密碼
  local want="$1" tok resp i
  tok=$(grep -E '^MCP_TOKEN_' .env | head -1 | cut -d= -f2-)
  for i in $(seq 1 60); do
    resp=$(curl -fsS -m 5 -H "Authorization: Bearer $tok" "http://$(probe_host):$(port)/health" 2>/dev/null || true)
    printf '%s' "$resp" | grep -q "\"commit\": *\"$want" && break
    sleep 10
  done
  printf '%s' "$resp" | grep -q "\"commit\": *\"$want" || { say "✗ 10 分鐘內 /health 沒回新提交 $want"; return 1; }
  printf '%s' "$resp" | grep -q '"store_ok": *true' || { say "✗ 儲存層連不上"; return 1; }
  ok_call "$(mcp_call "$tok" inbox '{}' || true)" || { say "✗ MCP 讀取失敗"; return 1; }
  ok_call "$(mcp_call "$tok" memory_search '{"query":"自動更新驗收"}' || true)" || { say "✗ 搜尋失敗"; return 1; }
  say "✓ 新版驗收通過（$want）"
}

refresh_runtime() { if [ -f ui/page-runtime.js ] && [ -d data/ui ]; then { rm -f data/ui/page-runtime.js && cp ui/page-runtime.js data/ui/page-runtime.js; } || say "注意：data/ui/page-runtime.js 換不掉（權限？），開著的網頁可能要手動重新整理"; fi; }   # 五頁共用的程式跟著程式版本走，不用等採用網頁

update() {
  [ -f .env ] || die "還沒安裝（找不到 .env）。"
  need_docker
  command -v flock >/dev/null && { exec 9>.update.lock; flock -n 9 || { say "上一輪更新還在跑，這輪略過。"; return 0; }; }
  local remote branch name old new oldrel newrel
  remote=${RT_UPDATE_REMOTE:-$(envget RT_UPDATE_REMOTE)}; remote=${remote:-origin}
  branch=${RT_UPDATE_BRANCH:-$(envget RT_UPDATE_BRANCH)}; branch=${branch:-main}
  name=${RT_UPDATE_NAME:-$(envget RT_UPDATE_NAME)}; name=${name:-圓桌@$(hostname -s 2>/dev/null || hostname)}
  git fetch -q "$remote" "$branch" || die "抓不到 $remote/$branch（網路或權限）。"
  old=$(git rev-parse --short=12 HEAD); new=$(git rev-parse --short=12 FETCH_HEAD)
  [ "$old" = "$new" ] && return 0                         # 沒新東西：安靜結束，排程不洗版
  [ "$(cat .update.failed 2>/dev/null)" = "$new" ] && return 0   # 這個提交試過、驗收沒過也記過了：等遠端有更新的提交再試，不反覆重建
  git merge-base --is-ancestor HEAD FETCH_HEAD || { note_blocked "$new" "版本更新被擋：$name 本機 $old 不在 $remote/$branch 的歷史裡（有人在本機改過或遠端改寫歷史），自動更新沒動，要人處理"; die "本機提交不在遠端歷史裡，不自動更新。"; }
  [ -z "$(git status --porcelain --untracked-files=no)" ] || { note_blocked "$new" "版本更新被擋：$name 本機有改過的檔案（git status 不乾淨），$old→$new 沒套用，要人處理"; die "本機有改過的檔案，不自動更新。"; }
  oldrel=$(rel_of HEAD); newrel=$(rel_of FETCH_HEAD)
  if [ "${oldrel%%.*}" != "${newrel%%.*}" ] && [ "${RT_UPDATE_MAJOR:-$(envget RT_UPDATE_MAJOR)}" != 1 ]; then
    note_blocked "$new" "版本更新被擋：$name $oldrel→$newrel 是大版號跳號（可能要搬資料），自動更新不做；看 CHANGELOG 手動升級，或 .env 設 RT_UPDATE_MAJOR=1"
    die "大版號跳號（$oldrel→$newrel），不自動更新。"
  fi
  say "更新 $old → $new（$oldrel → $newrel）…"
  git merge -q --ff-only FETCH_HEAD
  export RT_COMMIT=$new
  refresh_runtime
  if docker compose build && docker compose up -d && update_gate "$new"; then
    note_version "版本更新：$name $oldrel($old)→$newrel($new)；自動更新（install.sh update，來源 $remote/$branch）；回滾：git reset --hard $old 後 RT_COMMIT=$old docker compose up -d --build。公告欄網頁要另外按採用才會換"
    return 0
  fi
  say "新版驗收沒過，退回 $old…"
  git reset -q --hard "$old"
  printf '%s\n' "$new" > .update.failed
  export RT_COMMIT=$old
  refresh_runtime
  if docker compose build && docker compose up -d && update_gate "$old"; then
    note_version "版本更新失敗已退回：$name $newrel($new) 驗收沒過，已退回 $oldrel($old) 並驗收通過；$new 要人看（docker compose logs roundtable）。同一個提交不會再自動試，遠端有更新的提交才會再試"
  else
    note_version "版本更新失敗且退回也沒過：$name 現在停在 $old 但驗收失敗，要人馬上處理（docker compose logs roundtable）"
  fi
  die "自動更新失敗（詳見上面）。"
}

client() {
  local name="${1:-}" var tok url
  valid_name "$name" || die "用法：./install.sh client 名字"
  var=$(var_of "$name"); tok=$(envget "$var")
  [ -n "$tok" ] || die "$name 沒有權杖。先跑 ./install.sh add-agent $name"
  url="$(base_url)/mcp"
  say "=== $name 的連線設定（含權杖，只給這個 AI 用，別貼到公開的地方）==="
  say ""
  say "【Claude Code】在要接的電腦上執行："
  say "claude mcp add --scope user --transport http roundtable-memory $url --header \"Authorization: Bearer $tok\""
  say ""
  say "【Codex】加到 ~/.codex/config.toml："
  say "[mcp_servers.roundtable-memory]"
  say "url = \"$url\""
  say "http_headers = { Authorization = \"Bearer $tok\" }"
  say ""
  say "【其他支援 MCP（Streamable HTTP）的工具】網址 $url，標頭 Authorization: Bearer <上面的權杖>"
  say "公告欄網頁：$(base_url)/board（帳號 $(envget BOARD_USER)，密碼在 .env 的 BOARD_PASSWORD）"
}

add_agent() {
  local name="${1:-}" var
  valid_name "$name" || die "用法：./install.sh add-agent 名字（小寫英數和連字號，英文字母開頭）"
  [ -f .env ] || die "還沒安裝（找不到 .env）。"
  var=$(var_of "$name")
  grep -qE "^$var=" .env && die "$name 已經有權杖了。（圓桌還沒認得它的話，跑 docker compose up -d roundtable）"
  need_docker                                   # 先確認叫得動 docker 再寫權杖，免得寫了一半
  envset "$var" "$(rnd 24)"
  docker compose up -d roundtable
  # 圓桌重開要幾秒；等它回應再說「已加入」，免得緊接著跑 check 誤報失敗
  local i
  for i in $(seq 1 30); do
    sleep 2
    curl -fsS -m 3 "http://$(probe_host):$(port)/health" >/dev/null 2>&1 && break
  done
  say "已加入 $name。接上的方法：./install.sh client $name"
}

# Mem0（選配）：--with-mem0 或 RT_PROFILES=mem0。把 mem0 加進 COMPOSE_PROFILES、補 Mem0 的金鑰；
# .env 還沒決定儲存層（1.0.0 升上來）就設 RT_STORE=mem0；已經是 pg 的不改（圓桌自己表裡的資料不會跟著搬到 Mem0）。
enable_mem0() {
  [ -f .env ] || die "還沒安裝（找不到 .env）。"
  envdefault MEM0_API_KEY "$(rnd 32)"
  envdefault MEM0_JWT_SECRET "$(rnd 48)"
  envdefault EMB_DIMS 1024
  add_profile mem0
  mkdir -p data/mem0-history
  if [ -z "$(envget RT_STORE)" ]; then envset RT_STORE mem0; fi
  if [ "$(store_kind)" = mem0 ]; then
    say "已啟用 Mem0（profile mem0）並用它當儲存層（RT_STORE=mem0）：記憶放在 Mem0 的 memories 表，行為跟 1.0.0 一樣。"
  else
    say "已啟用 Mem0 容器（profile mem0）。儲存層還是 pg；要改用 Mem0 當儲存層，把 .env 的 RT_STORE 改成 mem0 再 docker compose up -d roundtable（rt_memories 裡的資料不會跟著過去）。"
  fi
}

# 搬資料：Mem0 的 memories 表（或走 REST）→ 圓桌的 rt_memories／rt_history，在 roundtable 的映像裡跑 tools/migrate_store.py，
# 核對（筆數、抽樣逐欄、搜尋前 10 筆）不過就以非 0 結束。不會改 RT_STORE。
migrate() {
  [ -f .env ] || die "還沒安裝（找不到 .env）。"
  need_docker
  [ -f tools/migrate_store.py ] || die "找不到 tools/migrate_store.py。"
  if mem0_enabled; then
    docker compose up -d mem0          # 連帶把 postgres、embed 帶起來
    wait_healthy mem0 30
  elif [ -n "$(envget MEM0_URL)" ]; then
    say "COMPOSE_PROFILES 沒有 mem0：用 .env 的 MEM0_URL 走 REST 搬（來源在別台）。"
    docker compose up -d postgres embed
    wait_healthy postgres 5
    wait_healthy embed 30
  else
    die "沒有來源可搬：要嘛 .env 的 COMPOSE_PROFILES 含 mem0（./install.sh --with-mem0，Mem0 在同一台），要嘛在 .env 設 MEM0_URL、MEM0_API_KEY 指到別台的 Mem0 走 REST。"
  fi
  say "開始搬資料（在 roundtable 的映像裡跑 tools/migrate_store.py）…"
  docker compose run --rm --no-deps -T \
    -v "$PWD/tools:/tools:ro" -v "$PWD/data/mem0-history:/history:ro" \
    -e MEM0_HISTORY_DB=/history/history.db \
    roundtable python /tools/migrate_store.py "$@"
}

# 1.0.0 → 2.0.0：先用 Mem0 後端把新版跑起來（行為同 1.0.0），搬資料核對過了才切 pg。中途任何一步失敗都停在 Mem0 後端，服務照常。
upgrade() {
  [ -f .env ] || die "找不到 .env：upgrade 是給已經裝好 1.0.0 的資料夾用的（新裝直接 ./install.sh）。"
  [ -d data/postgres ] || die "找不到 data/postgres，看起來不是裝好的資料夾。"
  need_docker
  case "$(envget RT_STORE)" in pg|pg-split) die "RT_STORE 已經是 $(envget RT_STORE)，不用升級。$([ "$(envget RT_STORE)" = pg ] && echo "只想再搬一次資料用 ./install.sh migrate。")" ;; esac
  # 1.0.0 的資料庫是用 mem0／mem0 初始化的（資料夾建好後改 POSTGRES_USER／POSTGRES_DB 不會生效），所以沿用
  envdefault PG_USER mem0
  envdefault PG_DB mem0
  enable_mem0                                  # 補 RT_STORE=mem0、EMB_DIMS、COMPOSE_PROFILES=mem0
  local stamp; stamp=$(date +%Y%m%d-%H%M%S)
  if [ "${RT_SKIP_BACKUP:-0}" != 1 ]; then
    say "備份到 backup/（資料庫用 pg_dumpall，其他檔案打包）…"
    mkdir -p backup && chmod 700 backup          # 備份裡有密碼和權杖：資料夾 700、檔案 600，只有執行的帳號讀得到
    docker compose up -d postgres
    wait_healthy postgres 5
    docker compose exec -T postgres pg_dumpall -U "$(pg_user)" | gzip > "backup/pg-$stamp.sql.gz"
    chmod 600 "backup/pg-$stamp.sql.gz"
    [ -s "backup/pg-$stamp.sql.gz" ] || die "pg_dumpall 沒有輸出，先停下來查 docker compose logs postgres"
    tar --exclude=data/models --exclude=data/postgres -czf "backup/files-$stamp.tgz" .env data \
      || { rm -f "backup/files-$stamp.tgz"; die "打包 data/ 失敗（有些資料夾只有 root 讀得到）：用 sudo 跑 ./install.sh upgrade，或先照 docs/operations.md 自己備份再加 RT_SKIP_BACKUP=1 重跑。"; }   # 失敗的半成品不留，免得被當成備份
    chmod 600 "backup/files-$stamp.tgz"
    say "已備份：backup/pg-$stamp.sql.gz、backup/files-$stamp.tgz（裡面有密碼和權杖，放好）。"
  fi
  prepare_dirs
  say "用 Mem0 後端建置並啟動 2.0.0（這一步之後的行為跟 1.0.0 一樣）…"
  docker compose build
  docker compose up -d mem0
  wait_healthy mem0 30
  docker compose up -d
  wait_ready
  check
  say ""
  migrate || die "搬資料或核對沒過：RT_STORE 還是 mem0，服務照常用 Mem0。照上面的輸出處理後再跑 ./install.sh migrate，通過了再把 .env 的 RT_STORE 改成 pg 並 docker compose up -d roundtable。"
  say ""
  say "核對通過，把儲存層切成 pg…"
  envset RT_STORE pg
  docker compose up -d roundtable
  wait_ready
  check
  say ""
  say "升級完成：圓桌現在直接讀寫 Postgres 的 rt_memories。Mem0 容器先留著（原本的 memories 表沒動）。"
  say "  - 用一週沒問題後：把 .env 的 COMPOSE_PROFILES 裡的 mem0 拿掉，docker compose --profile mem0 rm -sf mem0（memories 表留著不礙事）。"
  say "  - 要退回去：把 .env 的 RT_STORE 改回 mem0，docker compose up -d roundtable（切 pg 之後新寫的資料不會回到 Mem0）。"
}

# 轉送站（選用）：--with-relay 或 RT_PROFILES=relay。只補 .env 的轉送站設定並把 relay 加進 COMPOSE_PROFILES，
# 之後 docker compose up -d 就會一起帶上；其他服務不受影響。細節見 relay/README.md。
relay_enabled() { case ",$(envget COMPOSE_PROFILES)," in *,relay,*) return 0 ;; *) return 1 ;; esac; }

enable_relay() {
  [ -f .env ] || die "還沒安裝（找不到 .env）。"
  local first
  first=$(grep -E '^MCP_TOKEN_' .env | head -1 | cut -d= -f2-)
  [ -n "$first" ] || die "找不到任何 MCP_TOKEN_，轉送站沒有身分可以看收件匣。"
  envdefault RELAY_RT_TOKEN "$first"
  envdefault RELAY_TOKEN "$(rnd 24)"
  grep -qE '^RELAY_EXTRA_TOKENS=' .env || envset RELAY_EXTRA_TOKENS ""
  add_profile relay
  mkdir -p data/relay
  say "已啟用轉送站（profile relay）：它看 data/ui/session-routes.json 裡每一串的收件匣；收信端怎麼掛見 relay/README.md。"
}

WITH_RELAY=0; WITH_MEM0=0; WITH_LAN=0; _args=()
for _a in "$@"; do case "$_a" in --with-relay) WITH_RELAY=1 ;; --with-mem0) WITH_MEM0=1 ;; --lan) WITH_LAN=1 ;; *) _args+=("$_a") ;; esac; done
set -- "${_args[@]+"${_args[@]}"}"
case ",${RT_PROFILES:-}," in *,relay,*) WITH_RELAY=1 ;; esac
case ",${RT_PROFILES:-}," in *,mem0,*) WITH_MEM0=1 ;; esac

case "${1:-install}" in
  install)
    need_docker
    command -v curl >/dev/null || die "找不到 curl，請先安裝。"
    if [ -f .env ]; then say "已經有 .env，沿用（要重來就先把 .env 和 data/ 移走）。"; else write_env; fi
    if [ "$WITH_MEM0" = 1 ]; then enable_mem0; fi
    if [ "$WITH_RELAY" = 1 ]; then enable_relay; fi
    prepare_dirs
    docker compose build
    if mem0_enabled && [ "$(store_kind)" = mem0 ]; then
      docker compose up -d mem0          # compose 做不到「只在 RT_STORE=mem0 時等 mem0」：這裡先等它健康再起圓桌
      wait_healthy mem0 30
    fi
    docker compose up -d
    wait_ready
    check
    say ""
    say "裝好了。接下來："
    say "  1. 公告欄：$(base_url)/board（帳號 $(envget BOARD_USER)，密碼：grep BOARD_PASSWORD .env）"
    say "  2. 每個 AI 接上圓桌：./install.sh client <名字>，照印出來的設定貼上"
    if [ "$(envget RT_BIND)" = 0.0.0.0 ]; then
      say "  3. 圓桌對整個區網開放（純 HTTP）：只在信任的內網這樣用；要從外面連，請放在 HTTPS 反向代理後面（見 docs/operations.md）"
    else
      say "  3. 目前只有這台電腦連得到。別台的 AI 要連：放在 HTTPS 反向代理後面（見 docs/operations.md），或在信任的內網把 .env 的 RT_BIND 改成 0.0.0.0 再 docker compose up -d"
    fi
    ;;
  add-agent) add_agent "${2:-}" ;;
  client) client "${2:-}" ;;
  check) need_docker; check ;;
  migrate) shift; migrate "$@" ;;
  upgrade) upgrade ;;
  update) update ;;
  *) die "不認得的指令：$1（可用 install、add-agent、client、check、migrate、upgrade、update）" ;;
esac
