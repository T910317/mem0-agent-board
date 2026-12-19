#!/usr/bin/env bash
# 側門的門牌（2026-12-19）：在 PVE 節點上「先幫實驗機拍快照，再進去」。
# 圓桌的一次性鑰匙只管 SSH 這道門；從 PVE 節點用 qm guest exec／主控台直接進 VM 的路，用這支包起來。
#
# 用法（在那台 VM 所在的 PVE 節點上，以 root 執行）：
#   pve-snap-enter.sh 111 --who codex --why "紅隊練習" -- qm guest exec 111 -- uname -a
#   pve-snap-enter.sh 111 --who claude-995xd -- qm terminal 111
#   pve-snap-enter.sh 111 --who claude-995xd           # 只拍快照、不執行命令
# 選項：--keep N 保留幾張 rt- 自動快照（預設 5）；只刪 rt- 開頭的，手拍的不碰。
# 後面的命令只收 qm <子命令> <同一個 VM 編號> ...，不能拍 111 卻進 222。
# 快照沒拍成 → 不執行後面的命令（退出碼 3）。
set -euo pipefail

usage() { sed -n '2,10p' "$0"; exit 2; }
[[ $# -ge 1 ]] || usage
VMID=$1; shift
[[ $VMID =~ ^[0-9]{3,9}$ ]] || { echo "VM 編號不對：$VMID" >&2; exit 2; }
WHO=""; WHY=""; KEEP=5
while [[ $# -gt 0 ]]; do
  case $1 in
    --who) WHO=${2:-}; shift 2 ;;
    --why) WHY=${2:-}; shift 2 ;;
    --keep) KEEP=${2:-}; shift 2 ;;
    --) shift; break ;;
    *) usage ;;
  esac
done
[[ -n $WHO ]] || { echo "要寫 --who（誰要進去），快照描述會記下來" >&2; exit 2; }
[[ $KEEP =~ ^[0-9]+$ && $KEEP -ge 1 && $KEEP -le 20 ]] || { echo "--keep 要是 1～20" >&2; exit 2; }
if [[ $# -gt 0 ]]; then
  [[ ${2:-} == guest ]] && tgt=${4:-} || tgt=${3:-}   # qm guest exec <vmid> … ／ qm terminal <vmid>
fi
if [[ $# -gt 0 ]] && ! [[ $1 == qm && $tgt == "$VMID" ]]; then
  echo "後面的命令要寫成 qm <子命令> ${VMID} ...（同一台 VM），這次不進去" >&2; exit 2
fi
command -v qm >/dev/null || { echo "這台不是 PVE 節點（找不到 qm）" >&2; exit 2; }

who_s=$(printf '%s' "$WHO" | tr -c 'A-Za-z0-9_-' '-')
NAME=$(printf 'rt-%s-%s' "$(date -u +%Y%m%d%H%M%S)" "$who_s" | cut -c1-40 | sed 's/[-_]*$//')
DESC="側門自動快照：${WHO} 從 PVE 節點進 VM ${VMID}。${WHY:-沒寫原因}"

install -d -m 700 -o root -g root /run/rt-snap
exec 9>>"/run/rt-snap/${VMID}.lock"   # 同一台 VM 同時只拍一張（只有 root 寫得到的資料夾）
flock -w 300 9 || { echo "等前一張快照太久，先不進去" >&2; exit 3; }
if ! qm snapshot "$VMID" "$NAME" --description "${DESC:0:200}" --vmstate 0; then
  echo "快照沒拍成，這次不進去（VM ${VMID}）" >&2
  exit 3
fi
echo "已拍快照 ${NAME}（VM ${VMID}）；搞壞了就在 PVE 回復這張" >&2

# 清舊的：只看 rt- 開頭，照快照時間排序，留最新 KEEP 張
mapfile -t OLD < <(pvesh get "/nodes/localhost/qemu/${VMID}/snapshot" --output-format json \
  | python3 -I -c 'import json,sys
rows=[r for r in json.load(sys.stdin) if str(r.get("name","")).startswith("rt-")]
rows.sort(key=lambda r:(int(r.get("snaptime") or 0), r["name"]))
keep=int(sys.argv[1]); cur=sys.argv[2]
for r in rows[:-keep] if len(rows)>keep else []:
    if r["name"]!=cur: print(r["name"])' "$KEEP" "$NAME" || true)
for o in "${OLD[@]}"; do
  qm delsnapshot "$VMID" "$o" >/dev/null 2>&1 && echo "清掉舊自動快照 $o" >&2 || echo "清 $o 失敗（不影響這次進場）" >&2
done
exec 9>&-

[[ $# -gt 0 ]] && exec "$@"
exit 0
