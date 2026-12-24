#!/bin/bash
# 本地模型的圍欄：同一個系統帳號裡，讓某個程式看不到別的 AI 的鑰匙與登入，其餘照常使用。
# 比喻：同一間屋子，把別人的抽屜鎖起來；客廳和自己房間隨便用，要聊什麼、寫什麼都不管。
#
# 用法：
#   local-ai-fence.sh run   <真正的程式> [參數…]     在圍欄裡跑（標準輸入輸出原樣接通，可以當成同名的替身放進 PATH）
#   local-ai-fence.sh check                          不跑程式，只在圍欄裡逐項確認鑰匙看不到、名單上的資料夾看得到
#
# 名單檔（FENCE_CONF，預設 ~/.config/local-ai-fence.conf），一行一項，路徑可用 ~/ 開頭，不能有空白：
#   rw  <路徑>            看得到也改得到。只給它自己專用的資料夾：別人也會用的專案不要放，給它另外複製一份
#   ro  <路徑>            只看得到（程式本體、技能庫）
#   map <來源> <看到的位置>  把某個檔放到另一個位置給它看（例如給它一份沒有別人鑰匙的設定）
#   env <名稱>            多帶一個環境變數（名稱像鑰匙、權杖、密碼的不收，要給就用 map 給檔案）
# 各項不能互相包住（例如 rw ~/a 又 ro ~/a/b）：順序和換包都不用猜。
# 路徑要寫真正的位置，中間不能經過連結：它可能把連結改指到別處。
# rw 的資料夾整個當成「它的地盤」：裡面的東西別在圍欄外執行，也別讓別的 AI 在裡面開工。
# 家目錄預設整個是空的，名單沒寫的一律看不到：以後多了新的鑰匙檔，也不用記得回來補。
# 圍欄起不來就不跑，絕不改成「沒有圍欄照跑」。需要 bubblewrap；Ubuntu 24.04 另要放行它（見 docs/local-ai-fence.md）。
set -u
IN_PATH="${PATH:-/usr/bin:/bin}"; PATH=/usr/sbin:/usr/bin:/sbin:/bin   # 自己只用系統的程式：它在可寫的資料夾放一個假 bwrap 也騙不到
die() { echo "[圍欄] $*" >&2; exit 3; }
MODE="${1:-}"; shift || true
case "$MODE" in run) [ $# -ge 1 ] || die "run 後面要接程式" ;; check) ;; *) die "用法：run <程式> [參數…]｜check" ;; esac
[ "$(id -u)" != 0 ] || die "不要用 root 跑"
[ -x /usr/bin/bwrap ] || die "這台沒有 bubblewrap（/usr/bin/bwrap）"
unset CDPATH
HOME="$(cd -- "${HOME:?}" && pwd -P)" || die "家目錄不對"
CONF="${FENCE_CONF:-$HOME/.config/local-ai-fence.conf}"
[ -f "$CONF" ] && [ -r "$CONF" ] || die "讀不到名單檔 $CONF"

# 名單寫錯也不准放進來的東西：鑰匙、別家的登入、Orca 的控制口
REAL_SELF="$(realpath -e -- "${BASH_SOURCE[0]}")" || die "找不到腳本自己的位置"
SECRET=(.ssh .gnupg .claude .claude.json .codex .gemini .grok .config/gh .config/orca .config/systemd
        .config/roundtable .config/local-ai-keys .config/git .config/autostart .config/gcloud .local-ai-fence .netrc .git-credentials .gitconfig
        .aws .docker .kube .npmrc .pypirc .bashrc .bash_profile .bash_login .profile .zshrc .zshenv .zprofile .local/bin .local/share/systemd .local/share/keyrings bin
        .config/environment.d .config/lxc snap/lxd .bash_logout .bash_history .zsh_history .config/fish .config/zsh .pgpass .my.cnf .azure
        .cargo .Xauthority .xprofile .xinitrc .zlogin .pki .password-store .cache/huggingface)
REAL_CONF="$(realpath -e -- "$CONF")" || die "讀不到名單檔 $CONF"
[ "$REAL_CONF" = "$(realpath -ms -- "$CONF")" ] || die "名單檔的路徑不能經過連結：$CONF"
full() { case "$1" in "~/"*) printf '%s' "$HOME/${1#\~/}" ;; /*) printf '%s' "$1" ;; *) die "路徑要用 / 或 ~/ 開頭：$1" ;; esac; }
guard() {  # $1＝真正的位置，$2＝map 就放行「從 .config/local-ai-keys 拿一份給它」：不能是鑰匙、不能在鑰匙裡面、也不能是包著鑰匙的上層
  local s t
  case "$HOME/" in "${1%/}/"*) die "名單不能放整個家目錄或它的上層：$1" ;; esac
  case "$REAL_CONF/" in "$1/"*) die "名單不能包住名單檔自己：$1" ;; esac
  case "$REAL_SELF/" in "$1/"*) [ "${2:-}" != rw ] || die "名單不能讓它改到圍欄腳本自己：$1" ;; esac
  for s in "${SECRET[@]}"; do
    [ "$s" = .config/local-ai-keys ] && [ "${2:-}" = map ] && [ -f "$1" ] && continue
    for t in "$HOME/$s" "$(realpath -m -- "$HOME/$s")"; do   # 鑰匙的資料夾本身也可能是連結
      case "$1/" in "$t/"*) die "名單不能放別的 AI 的鑰匙或登入：$1" ;; esac
      case "$t/" in "$1/"*) die "這個資料夾是放鑰匙或登入的上層（$t），請改列更裡面的資料夾" ;; esac   # 現在沒有也不行：以後會有
    done
  done
  case "$1/" in "$HOME/"*) return ;; esac
  case "$1" in /mnt|/media|/srv) die "名單不能放整個 $1，請列更裡面的資料夾" ;; esac
  for s in /run /proc /dev /sys /root /var /tmp /home; do
    case "$1/" in "$s/"*) die "名單不能放系統的控制口或暫存區：$1" ;; esac
  done
}
BIND=(); ENVS=(); SEEN=(); ALL=()
while read -r kind a b extra || [ -n "${kind:-}" ]; do
  case "${kind:-}" in ''|'#'*) continue ;; esac
  [ -n "${a:-}" ] && [ -z "${extra:-}" ] || die "名單有一行看不懂：$kind ${a:-}"
  case "$kind" in
    env) [[ "$a" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && [ -z "${b:-}" ] || die "env 後面只能接一個變數名"
         case "${a^^}" in LD_*|BASH_ENV|ENV|*_SOCK|*KEY*|*TOKEN*|*SECRET*|*PASS*|*CRED*|*AUTH*|*COOKIE*|*JWT*|*BEARER*|PAT|*_PAT|DBUS_*|GPG_*|KUBECONFIG|DOCKER_HOST|DISPLAY|WAYLAND_DISPLAY|XAUTHORITY|*_PROXY|*_URL|*_URI|*_DSN|NETRC|GCONV_PATH|NODE_OPTIONS) die "這個環境變數不能帶進圍欄：$a" ;; esac
         ENVS+=("$a"); continue ;;
    rw|ro) [ -z "${b:-}" ] || die "$kind 後面只能接一個路徑（不能有空白）：$a"; dst="$(full "$a")" || exit 3 ;;
    map) [ -n "${b:-}" ] || die "map 要寫來源和看到的位置"; dst="$(full "$b")" || exit 3 ;;
    *) die "名單有不認得的項目：$kind" ;;
  esac
  src="$(full "$a")" || exit 3
  src="$(realpath -ms -- "$src")"; dst="$(realpath -ms -- "$dst")"   # 只整理寫法（.. 和多餘的斜線），不跟著連結走
  real="$(realpath -e -- "$src" 2>/dev/null)" || die "名單上的路徑不存在：$src"
  [ "$real" = "$src" ] || die "名單的路徑不能經過連結，請寫真正的位置：$real"
  [ "$dst" != / ] || die "看到的位置不能是 /"
  guard "$real" "$kind"
  for o in ${ALL[@]+"${ALL[@]}"}; do for n in "$src" "$dst"; do
    case "$n/" in "$o/"*) die "名單上的項目不能互相包住：$n 和 $o" ;; esac
    case "$o/" in "$n/"*) die "名單上的項目不能互相包住：$n 和 $o" ;; esac
  done; done
  ALL+=("$src" "$dst"); SEEN+=("$dst")
  if [ "$kind" = rw ]; then BIND+=(--bind "$real" "$dst"); else BIND+=(--ro-bind "$real" "$dst"); fi
done < "$CONF"

ARGS=(--unshare-user --unshare-pid --unshare-ipc --unshare-uts --die-with-parent --cap-drop ALL
      --ro-bind / / --dev /dev --proc /proc --tmpfs /tmp --tmpfs /var/tmp --tmpfs /run)
[ -L /home ] || ARGS+=(--tmpfs /home)
for d in /var/snap /var/lib/lxd /var/lib/incus /var/log /var/spool /mnt /media /srv; do [ ! -d "$d" ] || ARGS+=(--tmpfs "$d"); done   # lxd 群組的控制口在這裡，碰得到就等於 root；紀錄檔和外掛的碟也不給看
r="$(realpath -e /etc/resolv.conf 2>/dev/null)"; case "$r" in /run/*) ARGS+=(--ro-bind "$r" "$r") ;; esac   # 查網址要用，只給這一個檔
case "$HOME/" in /home/*) ;; *) ARGS+=(--tmpfs "$HOME") ;; esac
ARGS+=(--dir "$HOME" ${BIND[@]+"${BIND[@]}"})
CLEAN=()   # 環境變數要在 bwrap 之前就清：留在 bwrap 身上的話，裡面讀 /proc/1/environ 就看得到
for v in HOME PATH USER LOGNAME SHELL TERM COLORTERM LANG LC_ALL TZ ${ENVS[@]+"${ENVS[@]}"}; do
  if [ "$v" = PATH ]; then CLEAN+=("PATH=$IN_PATH"); elif [ -n "${!v+x}" ]; then CLEAN+=("$v=${!v}"); fi
done
# 老核心可以替自己的終端機「打字」，離開圍欄後那些字會被外面的殼執行；擋不掉的話就換一個新的工作階段
if [ ! -t 0 ] && [ ! -t 1 ] || [ "$(cat /proc/sys/dev/tty/legacy_tiocsti 2>/dev/null || echo 1)" != 0 ]; then ARGS+=(--new-session); fi

BWRAP=(/usr/bin/env -i "${CLEAN[@]}" /usr/bin/bwrap)
if [ "$MODE" = check ]; then
  bad=0
  "${BWRAP[@]}" "${ARGS[@]}" --chdir / -- /usr/bin/true || die "圍欄起不來"
  for s in "${SECRET[@]}"; do
    [ -e "$HOME/$s" ] || continue
    if "${BWRAP[@]}" "${ARGS[@]}" --chdir / -- /usr/bin/test ! -e "$HOME/$s"; then echo "看不到（正確）：~/$s"; else echo "✗ 還看得到，或圍欄起不來：~/$s"; bad=1; fi
  done
  for d in ${SEEN[@]+"${SEEN[@]}"}; do
    if "${BWRAP[@]}" "${ARGS[@]}" --chdir / -- /usr/bin/test -e "$d"; then echo "看得到（正確）：$d"; else echo "✗ 看不到，或圍欄起不來：$d"; bad=1; fi
  done
  n="$("${BWRAP[@]}" "${ARGS[@]}" --chdir / -- /bin/sh -c 'set -- /proc/[0-9]*; echo $#')" || bad=1
  if [ "${n:-99}" -ge 1 ] && [ "${n:-99}" -le 6 ]; then echo "看不到別人的程序（正確）"; else echo "✗ 看得到別人的程序：${n:-不明}"; bad=1; fi
  while read -r kind a _ || [ -n "${kind:-}" ]; do [ "$kind" = rw ] && [ -e "$(full "$a")/.git" ] && echo "提醒：$a 是 git 專案，它改得到掛鉤和設定。別人也在這裡開工的話，請給它另外複製一份"; done < "$CONF"
  exit $bad
fi
here="$(pwd -P)"; ok=0
for d in ${SEEN[@]+"${SEEN[@]}"}; do case "$here/" in "$d/"*) ok=1 ;; esac; done
[ $ok = 1 ] || die "現在的資料夾 $here 不在名單裡；要讓它在這裡做事，請先 cd 到名單上的資料夾，或在 $CONF 加一行 rw"
for f in /proc/$$/fd/*; do f="${f##*/}"; case "$f" in 0|1|2|255) ;; *) eval "exec $f>&-" ;; esac; done   # 外面開著的檔不帶進去
exec "${BWRAP[@]}" "${ARGS[@]}" --chdir "$here" -- "$@"
