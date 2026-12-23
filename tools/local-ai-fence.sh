#!/usr/bin/env bash
# 本地模型的圍欄：同一個系統帳號裡，讓某個程式看不到別的 AI 的鑰匙與登入，其餘照常使用。
# 比喻：同一間屋子，把別人的抽屜鎖起來；客廳和自己房間隨便用，要聊什麼、寫什麼都不管。
#
# 用法：
#   local-ai-fence.sh run   <真正的程式> [參數…]     在圍欄裡跑（標準輸入輸出原樣接通，可以當成同名的替身放進 PATH）
#   local-ai-fence.sh check                          不跑程式，只在圍欄裡逐項確認鑰匙看不到、名單上的資料夾看得到
#
# 名單檔（FENCE_CONF，預設 ~/.config/local-ai-fence.conf），一行一項，路徑可用 ~/ 開頭，不能有空白：
#   rw  <路徑>            看得到也改得到（專案資料夾、它自己的對話資料）
#   ro  <路徑>            只看得到（程式本體、技能庫）
#   map <來源> <看到的位置>  把某個檔放到另一個位置給它看（例如給它一份沒有別人鑰匙的設定）
#   env <名稱>            多帶一個環境變數
# 家目錄預設整個是空的，名單沒寫的一律看不到：以後多了新的鑰匙檔，也不用記得回來補。
# 圍欄起不來就不跑，絕不改成「沒有圍欄照跑」。需要 bubblewrap；Ubuntu 24.04 另要放行它（見 docs/local-ai-fence.md）。
set -u
die() { echo "[圍欄] $*" >&2; exit 3; }
MODE="${1:-}"; shift || true
case "$MODE" in run) [ $# -ge 1 ] || die "run 後面要接程式" ;; check) ;; *) die "用法：run <程式> [參數…]｜check" ;; esac
[ "$(id -u)" != 0 ] || die "不要用 root 跑"
command -v bwrap >/dev/null || die "這台沒有 bubblewrap"
HOME="$(cd "${HOME:?}" && pwd -P)" || die "家目錄不對"
CONF="${FENCE_CONF:-$HOME/.config/local-ai-fence.conf}"
[ -r "$CONF" ] || die "讀不到名單檔 $CONF"

# 名單寫錯也不准放進來的東西：鑰匙、別家的登入、Orca 的控制口
SECRET=(.ssh .gnupg .claude .claude.json .codex .gemini .grok .config/gh .config/orca .config/systemd
        .config/roundtable .local-ai-fence .netrc .git-credentials .aws .docker .kube)
full() { case "$1" in "~/"*) printf '%s' "$HOME/${1#\~/}" ;; /*) printf '%s' "$1" ;; *) die "路徑要用 / 或 ~/ 開頭：$1" ;; esac; }
guard() {  # $1＝真正的位置：不能是鑰匙、不能在鑰匙裡面、也不能是包著鑰匙的上層
  local s
  case "$HOME/" in "${1%/}/"*) die "名單不能放整個家目錄或它的上層：$1" ;; esac
  for s in "${SECRET[@]}" ; do
    s="$HOME/$s"
    case "$1/" in "$s/"*) die "名單不能放別的 AI 的鑰匙或登入：$1" ;; esac
    case "$s/" in "$1/"*) [ ! -e "$s" ] || die "這個資料夾裡面有鑰匙或登入（$s），請改列更裡面的資料夾" ;; esac
  done
  case "$1/" in /run/*|/var/run/*|/proc/*|/dev/*|/sys/*|/root/*) die "名單不能放系統的控制口：$1" ;; esac
}
BIND=(); ENVS=(); LAST=(); SEEN=()
while read -r kind a b extra || [ -n "${kind:-}" ]; do
  case "${kind:-}" in ''|'#'*) continue ;; esac
  [ -n "${a:-}" ] && [ -z "${extra:-}" ] || die "名單有一行看不懂：$kind ${a:-}"
  case "$kind" in
    env) [[ "$a" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && [ -z "${b:-}" ] || die "env 後面只能接一個變數名"; ENVS+=("$a"); continue ;;
    rw|ro) [ -z "${b:-}" ] || die "$kind 後面只能接一個路徑（不能有空白）：$a"; dst="$(full "$a")" || exit 3 ;;
    map) [ -n "${b:-}" ] || die "map 要寫來源和看到的位置"; dst="$(full "$b")" || exit 3 ;;
    *) die "名單有不認得的項目：$kind" ;;
  esac
  src="$(full "$a")" || exit 3
  real="$(realpath -e -- "$src" 2>/dev/null)" || die "名單上的路徑不存在：$src"
  guard "$real"; dst="${dst%/}"
  case "/$dst/" in */../*|*/./*) die "看到的位置不能有 .. ：$dst" ;; esac
  if [ "$kind" = rw ]; then BIND+=(--bind "$real" "$dst"); else BIND+=(--ro-bind "$real" "$dst"); fi
  SEEN+=("$dst")
  # git 的掛鉤和設定會被「別人」執行：可寫的專案裡這兩樣改成唯讀，不讓它在裡面埋東西等 Claude 來踩
  if [ "$kind" = rw ]; then for g in hooks config; do [ ! -e "$real/.git/$g" ] || LAST+=(--ro-bind "$real/.git/$g" "$dst/.git/$g"); done; fi
done < "$CONF"

ARGS=(--unshare-user --unshare-pid --unshare-ipc --unshare-uts --die-with-parent --cap-drop ALL
      --ro-bind / / --dev /dev --proc /proc --tmpfs /tmp --tmpfs /var/tmp --tmpfs /run --tmpfs /home)
for d in /var/snap /var/lib/lxd /var/lib/incus; do [ ! -d "$d" ] || ARGS+=(--tmpfs "$d"); done   # lxd 群組的控制口在這裡，碰得到就等於 root
[ ! -d /run/systemd/resolve ] || ARGS+=(--ro-bind /run/systemd/resolve /run/systemd/resolve)   # 查網址要用
case "$HOME/" in /home/*) ;; *) ARGS+=(--tmpfs "$HOME") ;; esac
ARGS+=(--dir "$HOME" ${BIND[@]+"${BIND[@]}"} ${LAST[@]+"${LAST[@]}"})
CLEAN=()   # 環境變數要在 bwrap 之前就清：留在 bwrap 身上的話，裡面讀 /proc/1/environ 就看得到
for v in HOME PATH USER LOGNAME SHELL TERM COLORTERM LANG LC_ALL TZ ${ENVS[@]+"${ENVS[@]}"}; do
  [ -z "${!v+x}" ] || CLEAN+=("$v=${!v}")
done
# 老核心可以替自己的終端機「打字」，離開圍欄後那些字會被外面的殼執行；擋不掉的話就換一個新的工作階段
if [ ! -t 0 ] && [ ! -t 1 ] || [ "$(cat /proc/sys/dev/tty/legacy_tiocsti 2>/dev/null || echo 1)" != 0 ]; then ARGS+=(--new-session); fi

BWRAP=(/usr/bin/env -i "${CLEAN[@]}" "$(command -v bwrap)")
if [ "$MODE" = check ]; then
  bad=0
  for s in "${SECRET[@]}"; do
    [ -e "$HOME/$s" ] || continue
    if "${BWRAP[@]}" "${ARGS[@]}" --chdir / -- /usr/bin/test ! -e "$HOME/$s"; then echo "看不到（正確）：~/$s"; else echo "✗ 還看得到，或圍欄起不來：~/$s"; bad=1; fi
  done
  for d in ${SEEN[@]+"${SEEN[@]}"}; do
    if "${BWRAP[@]}" "${ARGS[@]}" --chdir / -- /usr/bin/test -e "$d"; then echo "看得到（正確）：$d"; else echo "✗ 看不到，或圍欄起不來：$d"; bad=1; fi
  done
  n="$("${BWRAP[@]}" "${ARGS[@]}" --chdir / -- /bin/sh -c 'ls -d /proc/[0-9]* | wc -l')" || bad=1
  if [ "${n:-99}" -le 6 ]; then echo "看不到別人的程序（正確）"; else echo "✗ 看得到別人的程序：${n:-不明}"; bad=1; fi
  exit $bad
fi
here="$(pwd -P)"; ok=0
for d in ${SEEN[@]+"${SEEN[@]}"}; do case "$here/" in "$d/"*) ok=1 ;; esac; done
[ $ok = 1 ] || die "現在的資料夾 $here 不在名單裡；要讓它在這裡做事，請在 $CONF 加一行 rw"
exec "${BWRAP[@]}" "${ARGS[@]}" --chdir "$here" -- "$@"
