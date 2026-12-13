#!/bin/sh
# 圓桌伺服器不用 root 跑（12/13 資安審查）：程式萬一被打穿，拿到的只是一個沒有特權的帳號（uid 10001）。
#
# 容器還是以 root 啟動，因為資料夾是從主機掛進來的：主機上建的時候屬於別的帳號，舊版留下的檔案屬於 root，
# 要先把擁有者改過來，伺服器才寫得進去。改完立刻降成 10001 再啟動伺服器，伺服器本身從頭到尾不是 root。
# 自己在 compose 設了 user:（一開始就不是 root）的話，這裡什麼都不改、直接啟動，資料夾權限要自己顧。
#
# 存密碼的資料夾另外要求屬於伺服器的帳號、別人不能讀（見 BoardPasswordStore.available），所以設 700。
RUN_AS=10001
auth=$(dirname "${BOARD_AUTH_FILE:-/board-auth/credential.json}")
if [ "$(id -u)" != 0 ]; then
  if [ -d "$auth" ]; then chown "$(id -u):$(id -g)" "$auth" 2>/dev/null && chmod 700 "$auth"; fi
  exec python /app/server.py
fi
for d in "${UI_DIR:-/ui}" "${UPLOAD_DIR:-/uploads}" "${REVIEW_DIR:-/reviews}" "${MONITOR_DIR:-/metrics}" "$auth"; do
  [ -d "$d" ] || continue
  # 只改擁有者不對的檔案：第一次升級會全部改一輪，之後每次啟動幾乎不用動
  find "$d" \( ! -user "$RUN_AS" -o ! -group "$RUN_AS" \) -exec chown -h "$RUN_AS:$RUN_AS" {} + \
    || echo "[entrypoint] 改不了 $d 的擁有者（唯讀掛載？），伺服器可能寫不進去"
done
if [ -d "$auth" ]; then chmod 700 "$auth"; fi
exec python -c 'import os, sys
uid = int(sys.argv[1])
os.setgroups([])
os.setgid(uid)
os.setuid(uid)
os.environ["HOME"] = "/tmp"
os.execv(sys.executable, [sys.executable] + sys.argv[2:])' "$RUN_AS" /app/server.py
