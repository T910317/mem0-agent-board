#!/bin/sh
# 轉送站不用 root 跑（12/13 資安審查），做法跟 server/entrypoint.sh 一樣：
# 以 root 啟動只為了把掛進來的資料夾（RELAY_DATA）擁有者改對，改完立刻降成 uid 10001 再啟動轉送站。
# 自己在 compose 設了 user: 的話直接啟動。
RUN_AS=10001
if [ "$(id -u)" != 0 ]; then
  exec python /app/relay.py
fi
d="${RELAY_DATA:-/data/relay}"
if [ -d "$d" ]; then
  find "$d" \( ! -user "$RUN_AS" -o ! -group "$RUN_AS" \) -exec chown -h "$RUN_AS:$RUN_AS" {} + \
    || echo "[entrypoint] 改不了 $d 的擁有者（唯讀掛載？），轉送站可能寫不進去"
fi
exec python -c 'import os, sys
uid = int(sys.argv[1])
os.setgroups([])
os.setgid(uid)
os.setuid(uid)
os.environ["HOME"] = "/tmp"
os.execv(sys.executable, [sys.executable] + sys.argv[2:])' "$RUN_AS" /app/relay.py
