#!/usr/bin/env bash
# 讓一台 Linux 機器「只認圓桌的章」（2026-12-23）：把 docs/ssh-certs.md 第二節那一長串手動步驟包成一支。
# 比喻：幫這台機器裝一個只認櫃台印章的門禁，再開兩個訪客帳號（唯讀、可寫）；原本住戶的鑰匙一把都不動。
#
# 在「被連的那台機器」上以 root 執行。只用公開的東西（CA 公鑰），不需要、也不會碰任何私鑰。
#
#   ssh-ca-enroll.sh check                          只看不改：這台現在認哪顆章、兩個帳號設好沒、還剩幾把長期鑰匙
#   ssh-ca-enroll.sh install --name w680 --ca ca_key.pub
#                                                   接入：--name 是權限表（acl.json）上這台的名字
#   ssh-ca-enroll.sh add-ca --ca new_ca.pub         換章第一步：新舊兩顆都認
#   ssh-ca-enroll.sh drop-ca --fingerprint SHA256:… 換章第二步：新章測通後，把舊章拿掉
#   ssh-ca-enroll.sh add-account --name w680 --account hermes   讓既有帳號也能用圓桌的證登入（收回：drop-account）
#   ssh-ca-enroll.sh add-admin --name r740          開放管理員等級：圓桌的 5 分鐘管理員證可以用 root 登入（收回：drop-admin）
#   ssh-ca-enroll.sh rollback                       退回 install 之前的 sshd 設定（帳號留著但鎖住）
#
# install 的選項：--modes ro,rw（預設兩個都開；只要唯讀就寫 ro）、--max-session 20（連線最多活幾分鐘，預設 20）、
#                --no-reload（只寫設定、不重新載入 sshd，自己檢查完再載入）
#
# 保證：
# - 不動任何人的 authorized_keys；現有連線不會斷（只 reload，不 restart）。
# - 改 sshd 設定前先備份到 /root/backup-rt-ssh-ca-<時間>/；改完先 sshd -t，檢查不過就自動還原、不載入。
# - 可以重複執行：每次都把自己管的那兩段整段換掉，不會越疊越多。
# - 這台已經在用別的 CA（TrustedUserCAKeys 設了別的檔）就停手，不去蓋別人的設定。
# - install 中途任何一步失敗，sshd 設定、章、主體檔都放回動手前的樣子。
# - 定期清場用 systemd 計時器（沒有 systemd 才用 cron）；兩個都沒有就不接入。
# 不支援 macOS（用 ssh-ca-enroll-macos.sh）、Windows（用 ssh-ca-enroll.ps1）、群暉（照 docs/ssh-certs.md 手動做）。
set -euo pipefail

ROOT=${RT_ENROLL_ROOT:-}          # 測試用：設了就把所有檔案寫到這個假的根目錄下，而且不建帳號、不叫 systemd、不載入 sshd
SSHD_CONFIG=$ROOT/etc/ssh/sshd_config
CA_FILE_REAL=/etc/ssh/roundtable_ca.pub      # 寫進 sshd 設定的路徑（不帶假根）
PRINC_DIR_REAL=/etc/ssh/principals
CA_FILE=$ROOT$CA_FILE_REAL
PRINC_DIR=$ROOT$PRINC_DIR_REAL
CLEANUP=$ROOT/usr/local/sbin/roundtable-ssh-cleanup
CRON=$ROOT/etc/cron.d/roundtable-ssh-cleanup
UNIT_DIR=$ROOT/etc/systemd/system
TIMER=roundtable-ssh-cleanup.timer
LOGIND=$ROOT/etc/systemd/logind.conf.d/50-roundtable-ssh.conf
POLKIT_RULE=$ROOT/etc/polkit-1/rules.d/50-roundtable-no-linger.rules
POLKIT_PKLA=$ROOT/etc/polkit-1/localauthority/50-local.d/50-roundtable-no-linger.pkla
BACKUP_BASE=$ROOT/root
TOP_BEGIN="# >>> roundtable-ssh-ca 全域（ssh-ca-enroll.sh 管理，整段會被換掉，不要手改） >>>"
TOP_END="# <<< roundtable-ssh-ca 全域 <<<"
MATCH_BEGIN="# >>> roundtable-ssh-ca 帳號（ssh-ca-enroll.sh 管理，整段會被換掉，不要手改） >>>"
MATCH_END="# <<< roundtable-ssh-ca 帳號 <<<"
BAD_GROUPS="root sudo wheel admin docker lxd adm disk libvirt kvm shadow"
declare -A USER_OF=([ro]=claude-ro [rw]=claude-rw)

die() { echo "✗ $*" >&2; exit 1; }
say() { echo "$*"; }
usage() { sed -n '2,17p' "$0"; exit 2; }
fake() { [[ -n $ROOT ]]; }
val() { [[ $# -ge 2 && -n $2 ]] || die "$1 後面要接一個值"; printf '%s' "$2"; }  # 選項的值；沒給就講清楚，不要默默結束

need_root() {
  fake && return 0
  [[ $(id -u) -eq 0 ]] || die "要用 root 執行（sudo bash $0 …）"
}

need_linux() {
  [[ $(uname -s) == Linux ]] || die "這支只支援 Linux；macOS／Windows／群暉請照 docs/ssh-certs.md 手動做"
  command -v sshd >/dev/null || fake || die "這台沒有 sshd"
  [[ -f $SSHD_CONFIG ]] || die "找不到 $SSHD_CONFIG"
}

# OpenSSH 版號 → 兩個整數（主、次）。假根模式可用 RT_ENROLL_SSH_VERSION=8.4 指定。
ssh_version() {
  local v=${RT_ENROLL_SSH_VERSION:-}
  [[ -n $v ]] || v=$(sshd -V 2>&1 | grep -oE 'OpenSSH_[0-9]+\.[0-9]+' | head -1 | cut -d_ -f2 || true)
  [[ $v =~ ^([0-9]+)\.([0-9]+)$ ]] || die "看不出 OpenSSH 版本"
  echo "${BASH_REMATCH[1]} ${BASH_REMATCH[2]}"
}

ver_ge() { local maj min; read -r maj min < <(ssh_version); (( maj > $1 || (maj == $1 && min >= $2) )); }

# 公鑰檔檢查：只收「一行公鑰」。看起來像私鑰的直接拒絕，而且不把內容印出來。
read_ca() {
  local f=$1 line
  [[ -f $f ]] || die "找不到 CA 公鑰檔（--ca 要給 ca_key.pub 的路徑）"
  if grep -qE 'PRIVATE KEY|b3BlbnNzaC1rZXktdjE' "$f"; then
    die "這看起來是私鑰！只能放 CA 的公鑰（ca_key.pub）。私鑰絕對不要帶到別台機器上（內容沒有印出來）"
  fi
  line=$(tr -d '\r' < "$f" | grep -vE '^[[:space:]]*(#|$)' || true)
  [[ $(printf '%s\n' "$line" | wc -l) -eq 1 && -n $line ]] || die "CA 公鑰檔要剛好一行"
  [[ $line =~ ^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521))[[:space:]]+[A-Za-z0-9+/=]+([[:space:]].*)?$ ]] \
    || die "CA 公鑰檔的內容不是一行 SSH 公鑰"
  local t; t=$(mktemp); printf '%s\n' "$line" > "$t"
  if ! ssh-keygen -lf "$t" >/dev/null 2>&1; then rm -f "$t"; die "ssh-keygen 讀不懂這個 CA 公鑰檔"; fi
  rm -f "$t"
  printf '%s\n' "$line"
}

fp_of_line() { local t; t=$(mktemp); printf '%s\n' "$1" > "$t"; ssh-keygen -lf "$t" | awk '{print $2}'; rm -f "$t"; }

ca_fingerprints() {
  [[ -f $CA_FILE ]] || return 0
  local line
  while IFS= read -r line || [[ -n $line ]]; do  # 最後一行沒有換行也要讀到
    [[ -z $line || $line == \#* ]] && continue
    fp_of_line "$line"
  done < "$CA_FILE"
}

# 檔尾沒有換行就補一個：不然接著寫的那一行會黏在別人的最後一行後面
end_newline() { [[ ! -s $1 ]] || [[ -z $(tail -c1 "$1") ]] || echo >> "$1"; }

# 我們管的兩段標記要嘛都沒有、要嘛頭尾各一個。少了一邊就停手：照樣往下做會把後面整份設定當成「我們那一段」刪掉。
markers_ok() {
  local b e pair bad="sshd 設定裡 roundtable-ssh-ca 的標記行不成對或順序不對（有人手動改過）。請先把那幾行標記和中間的內容手動整理好再跑，這支不敢猜"
  for pair in "$TOP_BEGIN|$TOP_END" "$MATCH_BEGIN|$MATCH_END"; do
    b=$(tr -d '\r' < "$SSHD_CONFIG" | grep -nxF -- "${pair%%|*}" | cut -d: -f1 || true)
    e=$(tr -d '\r' < "$SSHD_CONFIG" | grep -nxF -- "${pair##*|}" | cut -d: -f1 || true)
    [[ -z $b && -z $e ]] && continue
    [[ $b =~ ^[0-9]+$ && $e =~ ^[0-9]+$ && $b -lt $e ]] || die "$bad"   # 各要剛好一行，而且頭在尾前面
  done
}

# 主設定檔 Include 進來的檔案裡如果有 Match 區塊，它們會比我們的訪客區塊先被讀到（先讀到的算數），
# 可能對某些來源位址放寬訪客帳號。sshd -T 一次只能問一個位址，問不完，所以看到就停手，請人先看過。
# 唯一放行的寫法：「Match User 某帳號[,某帳號…]」，名字全部寫死、沒有訪客帳號。那種區塊不管來源是哪裡都套不到訪客身上。
included_match() { scan_includes "$SSHD_CONFIG" 0; }

# 檔案裡有沒有「可能套到訪客帳號」的 Match。萬用字元、排除（!）、引號、多個條件、行尾註解一律當作有。
risky_match() {
  local line n names
  while IFS= read -r line; do
    [[ $line =~ ^[[:space:]]*[Mm][Aa][Tt][Cc][Hh][[:space:]]+[Uu][Ss][Ee][Rr][[:space:]]+([A-Za-z0-9_][A-Za-z0-9._-]*(,[A-Za-z0-9_][A-Za-z0-9._-]*)*)[[:space:]]*$ ]] || return 0
    IFS=, read -ra names <<< "${BASH_REMATCH[1]}"
    for n in "${names[@]}"; do
      [[ ${n,,} != "${USER_OF[ro]}" && ${n,,} != "${USER_OF[rw]}" ]] || return 0
    done
  done < <(tr -d '\r' < "$1" | grep -iE '^[[:space:]]*"?match"?[[:space:]=]' || true)
  return 1
}

# 一層一層跟著 Include 往下看（片段裡還能再 Include 別的片段）；超過 8 層就當作看不完，一樣停手。
scan_includes() {
  local file=$1 depth=$2 pat f
  if (( depth > 8 )); then echo "$file（Include 超過 8 層，看不完）"; return 0; fi
  while read -r pat; do
    [[ $pat == /* ]] || pat=/etc/ssh/$pat
    for f in $ROOT$pat; do   # 這裡要展開萬用字元
      [[ -f $f ]] || continue
      if risky_match "$f"; then echo "$f"; return 0; fi
      if scan_includes "$f" $((depth + 1)); then return 0; fi
    done
  done < <(tr -d '\r' < "$file" | awk 'tolower($1)=="include"{for(i=2;i<=NF;i++){gsub(/"/,"",$i);print $i}} tolower($1)~/^include=/{sub(/^[^=]*=/,"",$1);gsub(/"/,"",$1);print $1}')
  return 1
}

# 把檔案裡我們管的那一段（含頭尾標記）拿掉，印出剩下的。
strip_block() { awk -v b="$2" -v e="$3" '{ t = $0; sub(/\r$/, "", t) } t==b{skip=1;next} t==e{skip=0;next} !skip' "$1"; }

# 寫回原檔（保留 inode、權限；有些系統的 sshd_config 是連結，不能用 mv 換掉）。
write_in_place() { local dst=$1 tmp=$2; cat "$tmp" > "$dst"; rm -f "$tmp"; }

effective() {  # 這個帳號實際生效的 sshd 設定
  sshd -T -f "$SSHD_CONFIG" -C "user=$1,host=x,addr=127.0.0.1" 2>/dev/null \
    | grep -iE '^(trustedusercakeys|authorizedprincipalsfile|authorizedkeysfile|passwordauthentication|kbdinteractiveauthentication|pubkeyauthentication) ' || true
}

# 動手前要抄走、失敗時要放回去的檔案：「原檔|備份裡的檔名」。清場腳本和排程也算，重跑失敗不能偷改掉原本的時間上限。
saved_files() {
  printf '%s\n' "$CA_FILE|roundtable_ca.pub" "$PRINC_DIR/${USER_OF[ro]}|principals-ro" "$PRINC_DIR/${USER_OF[rw]}|principals-rw" \
    "$CLEANUP|cleanup.sh" "$CRON|cleanup.cron" "$UNIT_DIR/$TIMER|cleanup.timer" "$UNIT_DIR/${TIMER%.timer}.service|cleanup.service" \
    "$LOGIND|logind.conf" "$POLKIT_RULE|polkit.rules" "$POLKIT_PKLA|polkit.pkla" "$ROOT/etc/cron.deny|cron.deny" "$ROOT/etc/at.deny|at.deny"
}

backup() {
  local d
  mkdir -p "$BACKUP_BASE"
  d=$(mktemp -d "$BACKUP_BASE/backup-rt-ssh-ca-$(date +%Y%m%d-%H%M%S)-XXXXXX") || return 1   # 同一秒跑兩次也不會互相蓋掉
  # 這個函式是在 $( ) 裡被叫的，那裡面「出錯就停」不生效，所以每一步都自己檢查；抄到一半失敗就整包丟掉，不留半套
  if backup_into "$d"; then echo "$d"; else rm -rf "$d"; return 1; fi
}

backup_into() {
  local d=$1 pair src
  chmod 700 "$d" || return 1
  cp -L --preserve=mode,timestamps "$SSHD_CONFIG" "$d/sshd_config" || return 1   # -L：sshd_config 是連結時要抄內容，不是抄連結
  [[ ! -L $d/sshd_config ]] && cmp -s "$SSHD_CONFIG" "$d/sshd_config" || return 1
  while read -r pair; do
    src=${pair%%|*}
    if [[ -f $src ]]; then
      cp -L --preserve=mode,timestamps "$src" "$d/${pair##*|}" && cmp -s "$src" "$d/${pair##*|}" || return 1
    fi
  done < <(saved_files)
  : > "$d/.complete" || return 1   # 有這個記號才算一份完整的備份
}

# install 做到一半失敗（任何一步）：把 sshd 設定、章、主體檔放回動手前的樣子。接入前沒有的檔案就刪掉。
UNDO=""
RELOAD_KILLS=0     # 這台的 sshd 一收到重新載入就會結束：知道之後就直接重啟，不再叫它重新載入
RELOAD_TRIED=""   # 叫過哪個服務重新載入（ssh 或 sshd）；空的＝還沒叫過
undo_partial() {
  local rc=$? pair src saved u note="sshd 沒有重新載入"
  [[ -n $UNDO && $rc -ne 0 ]] || return 0
  # 計時器是這次才裝的：先停掉再刪檔，不然 systemd 裡會留一個指向空檔案的計時器
  if ! fake && [[ -d /run/systemd/system && ! -f $UNDO/cleanup.timer ]]; then systemctl disable --now "$TIMER" >/dev/null 2>&1 || true; fi
  cat "$UNDO/sshd_config" > "$SSHD_CONFIG"
  while read -r pair; do
    src=${pair%%|*}; saved=$UNDO/${pair##*|}
    if [[ -f $saved ]]; then cp --preserve=mode,timestamps "$saved" "$src"; else rm -f "$src"; fi
  done < <(saved_files)
  rmdir "$PRINC_DIR" 2>/dev/null || true
  if ! fake; then
    if [[ -d /run/systemd/system ]]; then systemctl daemon-reload >/dev/null 2>&1 || true; fi
    # 動手前沒接入過：這次建的（或解開的）訪客帳號設回過期，跟 rollback 之後一樣
    if [[ ! -f $UNDO/principals-ro && ! -f $UNDO/principals-rw ]]; then
      for u in "${USER_OF[ro]}" "${USER_OF[rw]}"; do
        if id "$u" >/dev/null 2>&1; then { passwd -l "$u"; usermod --expiredate 1 "$u"; } >/dev/null 2>&1 || true; fi
      done
    fi
  fi
  if [[ -n $RELOAD_TRIED ]]; then   # 已經叫 sshd 讀過新設定了，要再叫它讀回舊的；死掉的直接拉起來
    systemctl is-active --quiet "$RELOAD_TRIED" || { systemctl reset-failed "$RELOAD_TRIED"; systemctl start "$RELOAD_TRIED"; } >/dev/null 2>&1 || true
    if (reload_sshd) >/dev/null 2>&1 && systemctl is-active --quiet "$RELOAD_TRIED"; then note="sshd 已重新讀回原本的設定"; else note="但 sshd 沒有成功讀回原本的設定，請馬上看 systemctl status ssh，別關掉現有連線"; fi
  fi
  echo "✗ 接入沒有完成：sshd 設定、章、主體檔、清場腳本與排程都已放回動手前的樣子，$note" >&2
}
trap undo_partial EXIT

# 清場要靠排程器定時跑。有 systemd 就用它的計時器；沒有就要有正在跑的 cron；兩個都沒有就不接入。
scheduler() {
  if fake; then echo "${RT_ENROLL_SCHED:-cron}"; return 0; fi
  if [[ -d /run/systemd/system ]]; then echo systemd; return 0; fi
  if pgrep -x cron >/dev/null 2>&1 || pgrep -x crond >/dev/null 2>&1; then echo cron; return 0; fi
  echo none
}

latest_backup() {   # 只認抄完整的（有 .complete 記號）
  local d
  while read -r d; do
    if [[ -f $d/.complete ]]; then echo "$d"; return 0; fi
  done < <(find "$BACKUP_BASE" -maxdepth 1 -type d -name 'backup-rt-ssh-ca-*' -printf '%T@ %p\n' 2>/dev/null | sort -rn | cut -d' ' -f2-)
}

sshd_test() {
  fake && [[ -z ${RT_ENROLL_SSHD_TEST:-} ]] && return 0
  local out
  out=$(sshd -t -f "$SSHD_CONFIG" ${RT_ENROLL_SSHD_TEST:+-h "$RT_ENROLL_SSHD_TEST"} 2>&1) && return 0
  # sshd 服務停下來時 systemd 會把 /run/sshd 一起收走，這時檢查一定不過，但設定沒有問題：補回那個空資料夾再問一次
  if ! fake && [[ $out == *"Missing privilege separation directory: /run/sshd"* ]]; then
    install -d -m 0755 /run/sshd
    out=$(sshd -t -f "$SSHD_CONFIG" 2>&1) && return 0
  fi
  echo "$out" >&2
  return 1
}

reload_sshd() {
  fake && return 0
  if [[ -d /run/systemd/system ]]; then
    local unit=""
    if systemctl is-active --quiet ssh 2>/dev/null; then unit=ssh; elif systemctl is-active --quiet sshd 2>/dev/null; then unit=sshd; fi
    # 新版 Ubuntu 的 sshd 平常不常駐，有人連進來才啟動：沒在跑就不用載入，下一條連線自然讀新設定
    if [[ -z $unit ]]; then say "✓ sshd 目前沒有常駐程序，下一條連線就會用新設定"; return 0; fi
    RELOAD_TRIED=$unit
    if (( ! RELOAD_KILLS )) && systemctl reload "$unit" 2>/dev/null; then
      sleep "${RT_ENROLL_SETTLE:-1}"
      if systemctl is-active --quiet "$unit"; then say "✓ sshd 已重新載入（現有連線不受影響）"; return 0; fi
    fi
    RELOAD_KILLS=1
    # 22 埠由 ssh.socket 代管的機器，有些 sshd 收到重新載入會因為綁不到埠而結束；重啟服務才會從 socket 接回那個埠。
    # KillMode=process 時重啟只換掉主程序，已經連上的不會斷；不是這個模式就不敢自己重啟。
    [[ $(systemctl show -p KillMode --value "$unit" 2>/dev/null) == process ]] \
      || die "sshd 重新載入失敗，而且這台重啟 sshd 會切斷現有連線，沒有自動重啟。請先留好退路再手動 systemctl restart $unit"
    sshd_test || die "sshd 重新載入失敗，設定檢查也不過"
    systemctl reset-failed "$unit" 2>/dev/null || true
    systemctl restart "$unit" || die "sshd 重新載入和重啟都失敗，請馬上看 systemctl status $unit"
    sleep "${RT_ENROLL_SETTLE:-1}"
    systemctl is-active --quiet "$unit" || die "sshd 重啟後沒有在跑，請馬上看 systemctl status $unit"
    say "✓ sshd 不接受重新載入，已改用重啟（現有連線不受影響）"; return 0
  elif [[ -f /run/sshd.pid ]]; then
    kill -HUP "$(cat /run/sshd.pid)"
  else
    say "！找不到正在跑的 sshd，設定已寫好，下次啟動生效"; return 0
  fi
  say "✓ sshd 已重新載入（現有連線不受影響）"
}

# ── check：只看不改 ──
cmd_check() {
  need_linux
  local maj min u mode n f
  read -r maj min < <(ssh_version)
  say "openssh=$maj.$min"
  if [[ -f $CA_FILE ]]; then
    say "ca_trusted=$(ca_fingerprints | paste -sd, -)"
  else
    say "ca_trusted="
  fi
  for mode in ro rw; do
    u=${USER_OF[$mode]}
    if [[ -f $PRINC_DIR/$u ]]; then say "principals_$mode=$(paste -sd, "$PRINC_DIR/$u")"; else say "principals_$mode="; fi
    fake && continue
    if id "$u" >/dev/null 2>&1; then
      say "account_$mode=$u groups=$(id -nG "$u" | tr ' ' ',')"
      effective "$u" | sed "s/^/effective_$mode: /"
    else
      say "account_$mode="
    fi
  done
  for f in "$PRINC_DIR"/*; do
    [[ -f $f ]] || continue
    if [[ $(basename "$f") == root ]] && head -1 "$f" | grep -qxF -- "$ACCT_MARK"; then say "admin=on principals=$(grep -v '^#' "$f" | paste -sd, -)（圓桌的管理員證可以用 root 登入）"; continue; fi
    if [[ $(basename "$f") == root ]]; then say "！$PRINC_DIR_REAL/root 不是這支放的：有別的憑證主體可以用 root 登入這台（$(grep -v '^#' "$f" | paste -sd, -)），請確認是誰放的"; continue; fi
    if head -1 "$f" | grep -qxF -- "$ACCT_MARK"; then say "account_as=$(basename "$f") principals=$(grep -v '^#' "$f" | paste -sd, -)（它自己的長期鑰匙數看下面 longlived_keys）"; fi
  done
  fake && return 0
  # 還剩幾把長期鑰匙：只數行數，不印內容。這個數字降到 0（或只剩緊急那把）才算真的改成中心發放。
  n=0
  local c home
  while IFS=: read -r u _ _ _ _ home _; do
    for f in "$home/.ssh/authorized_keys" "$home/.ssh/authorized_keys2"; do
      [[ -f $f ]] || continue
      c=$(grep -cvE '^[[:space:]]*(#|$)' "$f" || true)
      if (( c > 0 )); then say "longlived_keys: $u $c"; n=$((n + c)); fi
    done
  done < /etc/passwd
  if [[ -f /etc/pve/priv/authorized_keys ]]; then say "note: 這是 PVE 節點，root 的名單是整個叢集共用的 /etc/pve/priv/authorized_keys"; fi
  say "longlived_total=$n"
}

# ── install ──
cmd_install() {
  local name="" ca="" modes="ro,rw" maxsess=20 reload=1
  while [[ $# -gt 0 ]]; do
    case $1 in
      --name) name=$(val "$@"); shift 2 ;;
      --ca) ca=$(val "$@"); shift 2 ;;
      --modes) modes=$(val "$@"); shift 2 ;;
      --max-session) maxsess=$(val "$@"); shift 2 ;;
      --no-reload) reload=0; shift ;;
      *) usage ;;
    esac
  done
  need_root; need_linux
  [[ $name =~ ^[a-z0-9][a-z0-9.-]{0,62}$ ]] || die "--name 要是權限表上這台的名字（小寫英數、點、減號）"
  [[ $modes =~ ^(ro|rw|ro,rw)$ ]] || die "--modes 只能是 ro、rw 或 ro,rw"
  [[ $maxsess =~ ^[0-9]+$ && $maxsess -ge 5 && $maxsess -le 120 ]] || die "--max-session 要是 5～120（分鐘）"
  local ca_line; ca_line=$(read_ca "$ca")
  local mode u g j users=() mode_list
  IFS=, read -ra mode_list <<< "$modes"
  for mode in "${mode_list[@]}"; do users+=("${USER_OF[$mode]}"); done

  if ! fake; then
    # 這台已經信任別的 CA：不去蓋。
    local cur all
    all=$(sshd -T -f "$SSHD_CONFIG" 2>&1) || die "sshd -T 跑不過，先處理再接入（$(tail -1 <<< "$all")）。若是缺 /run/sshd：這台的 sshd 平常不常駐，先 mkdir -p /run/sshd 再跑一次。這支什麼都還沒改"
    cur=$(awk 'tolower($1)=="trustedusercakeys"{print $2}' <<< "$all")
    [[ -z $cur || $cur == none || $cur == "$CA_FILE_REAL" ]] \
      || die "這台的 sshd 已經設了別的 TrustedUserCAKeys（$cur）。兩顆章要並存請先人工確認，這支不會去蓋它"
    cur=$(awk 'tolower($1)=="authorizedprincipalsfile"{print $2}' <<< "$all")
    [[ -z $cur || $cur == none || $cur == "$PRINC_DIR_REAL/%u" ]] \
      || die "這台的 sshd 已經設了別的 AuthorizedPrincipalsFile（$cur），這支不會去蓋它"
    # 帳號已存在就檢查：在高權限群組裡等於拿到 root，不能當訪客帳號。
    for u in "${USER_OF[ro]}" "${USER_OF[rw]}"; do   # 兩個都查：就算這次只開唯讀，清場腳本兩個帳號都會掃
      id "$u" >/dev/null 2>&1 || continue
      for g in $(id -nG "$u"); do
        [[ " $BAD_GROUPS " == *" $g "* ]] && die "帳號 $u 在高權限群組 $g 裡（等於拿到 root），先把它移出來再跑"
      done
      [[ $(id -u "$u") -ne 0 ]] || die "帳號 $u 的 UID 是 0"
    done
  fi

  markers_ok
  local inc
  if inc=$(included_match); then
    die "這台的 sshd 另外有一份帶 Match 區塊、而且可能套到訪客帳號的設定片段（$inc）。它會比訪客帳號的限制先被讀到，這支沒辦法保證限制不被它放寬。請先把那個 Match 搬進主設定檔（放在後面）或確認後移除，再跑一次。什麼都還沒改"
  fi
  local sched; sched=$(scheduler)
  [[ $sched != none ]] || die "這台沒有 systemd，也沒有正在跑的 cron：定期清場沒人執行，連線時間上限就是假的。先裝好並啟動 cron 再接入。什麼都還沒改"
  local bk; bk=$(backup) || die "備份沒有做成（磁碟滿了？），什麼都還沒改"
  say "✓ 備份在 $bk"
  UNDO=$bk   # 從這裡到最後一行，中途失敗都會自動放回去

  # 1. CA 公鑰（已經有別顆在裡面就保留：換章期間兩顆並存）
  mkdir -p "$(dirname "$CA_FILE")" "$PRINC_DIR"
  local fp; fp=$(fp_of_line "$ca_line")
  if ! ca_fingerprints | grep -qxF "$fp"; then touch "$CA_FILE"; end_newline "$CA_FILE"; printf '%s\n' "$ca_line" >> "$CA_FILE"; fi
  chmod 644 "$CA_FILE"

  # 2. 帳號與主體
  for mode in "${mode_list[@]}"; do
    u=${USER_OF[$mode]}
    if ! fake; then
      id "$u" >/dev/null 2>&1 || useradd --create-home --shell /bin/bash --comment "roundtable $mode (cert only)" "$u"
      # 密碼欄設成 *：沒有任何密碼能登入，但不算「鎖住」。用「鎖帳號」的做法的話，沒開 PAM 的 sshd 連憑證登入也一起擋掉
      usermod -p '*' "$u"
      chage -E -1 "$u"   # rollback 會把帳號設成過期；重新接入要解開
      # 帳號如果早就存在：它以前排的工作不會因為進了 cron.deny 就停，要清掉
      if command -v crontab >/dev/null; then crontab -r -u "$u" 2>/dev/null || true; fi
      if command -v atq >/dev/null && command -v atrm >/dev/null; then
        for j in $(atq 2>/dev/null | awk -v who="$u" '$NF == who {print $1}'); do atrm "$j" 2>/dev/null || true; done
      fi
    fi
    printf '%s-%s\n' "$name" "$mode" > "$PRINC_DIR/$u"
    chmod 644 "$PRINC_DIR/$u"
  done
  # 這次沒開的模式：主體檔拿掉，舊憑證就登不進來
  for mode in ro rw; do
    [[ ",$modes," == *",$mode,"* ]] || rm -f "$PRINC_DIR/${USER_OF[$mode]}"
  done
  chmod 755 "$PRINC_DIR"

  # 3. sshd 設定。sshd 的規則是「同一個設定，先讀到的算數」：
  #    全域兩行放檔案最前面；帳號那段插在第一個既有 Match 之前（才不會被別人的 Match 搶先），沒有 Match 就放檔尾。
  local tmp rest block userlist; tmp=$(mktemp); rest=$(mktemp); block=$(mktemp)
  userlist="${USER_OF[ro]},${USER_OF[rw]}"
  strip_block "$SSHD_CONFIG" "$TOP_BEGIN" "$TOP_END" | strip_block /dev/stdin "$MATCH_BEGIN" "$MATCH_END" | tr -d '\r' > "$rest"
  end_newline "$rest"
  {
    echo "$MATCH_BEGIN"
    echo "Match User $userlist"
    echo "    AuthorizedKeysFile none"
    echo "    AuthorizedKeysCommand none"          # 有些機器另外用程式查鑰匙（例如接目錄服務），那條路也要關
    echo "    AuthorizedPrincipalsCommand none"
    echo "    PasswordAuthentication no"
    if ver_ge 8 7; then echo "    KbdInteractiveAuthentication no"; else echo "    ChallengeResponseAuthentication no"; fi
    echo "    AllowTcpForwarding no"
    echo "    AllowStreamLocalForwarding no"
    echo "    AllowAgentForwarding no"
    echo "    X11Forwarding no"
    echo "    PermitTunnel no"
    if ver_ge 9 2; then
      echo "    ChannelTimeout session*=30m"
      echo "    UnusedConnectionTimeout 5m"
    fi
    echo "Match all"   # 把這一段關起來：之後有人往檔尾加設定，才不會掉進「只對訪客帳號生效」的區塊
    echo "$MATCH_END"
  } > "$block"
  {
    echo "$TOP_BEGIN"
    echo "TrustedUserCAKeys $CA_FILE_REAL"
    echo "AuthorizedPrincipalsFile $PRINC_DIR_REAL/%u"
    echo "$TOP_END"
    awk -v blk="$block" '
      !done && tolower($0) ~ /^[ \t]*"?match"?[ \t=]/ { while ((getline l < blk) > 0) print l; done = 1 }
      { print }
      END { if (!done) while ((getline l < blk) > 0) print l }' "$rest"
  } > "$tmp"
  rm -f "$rest" "$block"
  write_in_place "$SSHD_CONFIG" "$tmp"

  if ! sshd_test; then
    die "sshd 設定檢查不過，自動還原成原本的設定、沒有載入。這台的 sshd 沒有受影響"
  fi
  # 載入之前先看「實際會生效的值」：別的片段（sshd_config.d、更前面的 Match）先設了同一項，我們這段就輸了
  if ! fake; then
    local eff want
    for u in "${USER_OF[ro]}" "${USER_OF[rw]}"; do
      eff=$(sshd -T -f "$SSHD_CONFIG" -C "user=$u,host=x,addr=127.0.0.1" 2>/dev/null | tr '[:upper:]' '[:lower:]')
      for want in "authorizedkeysfile none" "authorizedkeyscommand none" "authorizedprincipalscommand none" "passwordauthentication no" "allowtcpforwarding no" "allowagentforwarding no" \
                  "allowstreamlocalforwarding no" "x11forwarding no" "permittunnel no" \
                  "trustedusercakeys $CA_FILE_REAL" "authorizedprincipalsfile $PRINC_DIR_REAL/%u"; do
        if ! grep -qxF "$want" <<< "$eff"; then
          die "帳號 $u 實際生效的設定不是「$want」（這台有別的 sshd 片段先設了同一項）。自動還原、沒有載入；請先看 /etc/ssh/sshd_config.d/ 和主設定檔最前面"
        fi
      done
    done
  fi

  # 4. 關掉「留後門」的路：排程、登出後常駐、開 linger
  local f c
  for f in "$ROOT/etc/cron.deny" "$ROOT/etc/at.deny"; do
    mkdir -p "$(dirname "$f")"; touch "$f"; end_newline "$f"
    for u in "${USER_OF[ro]}" "${USER_OF[rw]}"; do grep -qxF "$u" "$f" || echo "$u" >> "$f"; done
  done
  mkdir -p "$(dirname "$LOGIND")"
  printf '[Login]\nKillUserProcesses=yes\nKillOnlyUsers=%s %s\n' "${USER_OF[ro]}" "${USER_OF[rw]}" > "$LOGIND"
  local pk=${RT_ENROLL_POLKIT_VERSION:-}
  [[ -n $pk ]] || pk=$(pkaction --version 2>/dev/null | grep -oE '[0-9]+(\.[0-9]+)?' | head -1 || true)
  if [[ -n $pk ]]; then
    if [[ $pk == 0.105 || $pk == 0.10[0-4] ]]; then  # 舊版 polkit 讀不懂 .rules，會默默忽略
      mkdir -p "$(dirname "$POLKIT_PKLA")"
      printf '[no linger for roundtable accounts]\nIdentity=unix-user:%s;unix-user:%s\nAction=org.freedesktop.login1.set-self-linger\nResultAny=no\nResultInactive=no\nResultActive=no\n' \
        "${USER_OF[ro]}" "${USER_OF[rw]}" > "$POLKIT_PKLA"
    else
      mkdir -p "$(dirname "$POLKIT_RULE")"
      cat > "$POLKIT_RULE" <<EOF
polkit.addRule(function(action, subject) {
  if (action.id == "org.freedesktop.login1.set-self-linger" &&
      (subject.user == "${USER_OF[ro]}" || subject.user == "${USER_OF[rw]}")) { return polkit.Result.NO; }
});
EOF
    fi
  fi

  # 5. 定期清場：連線活超過 --max-session 分鐘就整個帳號清掉（憑證過期只擋新登入，擋不住已經連上的）
  mkdir -p "$(dirname "$CLEANUP")" "$(dirname "$CRON")"
  cat > "$CLEANUP" <<EOF
#!/bin/sh
# ssh-ca-enroll.sh 產生。訪客帳號出現下面任一種情況，就把那個帳號的程序全部清掉：
#   1. 有程序活超過 ${maxsess} 分鐘（連線本身也是一個程序，所以一條連線最多活這麼久）
#   2. 已經沒有任何 SSH 連線，卻還有程序在跑（登出後留下來的；一直換新程序躲年齡檢查的也算）
MAX=\$(( ${maxsess} * 60 ))
for u in ${USER_OF[ro]} ${USER_OF[rw]}; do
  uid=\$(id -u "\$u" 2>/dev/null) || continue
  [ "\$uid" -ne 0 ] || continue   # 萬一這個名字被設成 UID 0，絕不清（那會清到 root 的程序）
  loginctl disable-linger "\$u" 2>/dev/null
  procs=\$(ps -o etimes= -u "\$u" 2>/dev/null) || continue
  [ -n "\$procs" ] || continue
  old=\$(printf '%s\\n' "\$procs" | awk -v m="\$MAX" '\$1 > m {n++} END {print n + 0}')
  # 「還有連線」只認：訪客名下、名字是 sshd（OpenSSH 9.8 起叫 sshd-session）、而且上一層是 root 的同名程式。
  # 訪客自己把程式改名叫 sshd 騙不過：它的上一層不會是 root 的 sshd。
  live=0
  for pp in \$(ps -o ppid=,comm= -u "\$u" 2>/dev/null | awk '\$2 == "sshd" || \$2 == "sshd-session" {print \$1}'); do
    case "\$(ps -o user=,comm= -p "\$pp" 2>/dev/null | awk '{print \$1 ":" \$2}')" in
      root:sshd|root:sshd-session) live=\$((live + 1)) ;;
    esac
  done
  [ "\$old" -gt 0 ] || [ "\$live" -eq 0 ] || continue
  systemctl kill -s KILL "user-\$uid.slice" 2>/dev/null
  pkill -KILL -u "\$u"
done
exit 0
EOF
  chmod 755 "$CLEANUP"
  if [[ $sched == systemd ]]; then
    mkdir -p "$UNIT_DIR"
    printf '[Unit]\nDescription=roundtable ssh guest cleanup\n\n[Service]\nType=oneshot\nExecStart=/usr/local/sbin/roundtable-ssh-cleanup\n' > "$UNIT_DIR/${TIMER%.timer}.service"
    printf '[Unit]\nDescription=roundtable ssh guest cleanup every 5 minutes\n\n[Timer]\nOnBootSec=2min\nOnUnitActiveSec=5min\nAccuracySec=30s\n\n[Install]\nWantedBy=timers.target\n' > "$UNIT_DIR/$TIMER"
    rm -f "$CRON"
    if ! fake; then
      systemctl daemon-reload
      systemctl enable --now "$TIMER" >/dev/null 2>&1
      systemctl is-active --quiet "$TIMER" || die "清場的計時器沒有啟動成功（systemctl status $TIMER）"
    fi
  else
    printf '# ssh-ca-enroll.sh 產生\n*/5 * * * * root /usr/local/sbin/roundtable-ssh-cleanup\n' > "$CRON"
    chmod 644 "$CRON"
  fi

  if (( reload )); then reload_sshd; else say "！--no-reload：設定已寫好、還沒載入"; fi
  if ! fake; then
    if [[ -d /run/systemd/system ]]; then say "！登出後清程序（KillUserProcesses）要下次開機才生效；在那之前靠每 5 分鐘的清場"; fi
  fi
  # 重跑 install 換了 --name：add-account 放的主體檔跟著改名，不留舊名字
  local af
  for af in "$PRINC_DIR"/*; do
    [[ -f $af && ! -L $af ]] || continue
    if head -1 "$af" | grep -qxF -- "$ACCT_MARK"; then printf '%s\n%s\n' "$ACCT_MARK" "$(basename "$af")@$name" > "$af"; fi
  done
  UNDO=""   # 到這裡都成功了，不用放回去
  say "✓ 這台現在認的章：$(ca_fingerprints | paste -sd, -)"
  say "✓ 接入完成。接下來請使用者在圓桌主機的 acl.json 加上這台："
  say "    grants 裡給誰：\"$name\": [\"${modes//,/\", \"}\"]"
  say "  AI 登入用的帳號：$(for mode in "${mode_list[@]}"; do printf '%s（%s-%s） ' "${USER_OF[$mode]}" "$name" "$mode"; done)"
  say "  驗收：領一張憑證實際登入一次；再拿一把沒簽過的鑰匙試，應該被拒。原本的長期鑰匙這支沒動，驗收過了再另外收。"
}

# ── add-ca／drop-ca：換章（先兩顆都認，新的測通再拿掉舊的） ──
cmd_add_ca() {
  local ca=""
  while [[ $# -gt 0 ]]; do case $1 in --ca) ca=$(val "$@"); shift 2 ;; *) usage ;; esac; done
  need_root; need_linux
  [[ -f $CA_FILE ]] || die "這台還沒接入（沒有 $CA_FILE_REAL），先跑 install"
  local line fp; line=$(read_ca "$ca"); fp=$(fp_of_line "$line")
  if ca_fingerprints | grep -qxF "$fp"; then say "這顆章已經在名單裡：$fp"; return 0; fi
  local bk; bk=$(backup) || die "備份沒有做成（磁碟滿了？），什麼都還沒改"
  end_newline "$CA_FILE"
  printf '%s\n' "$line" >> "$CA_FILE"
  say "✓ 已加入 $fp（備份在 $bk）。現在認的章：$(ca_fingerprints | paste -sd, -)"
  say "  sshd 每次登入都重讀這個檔，不用重新載入。用新章簽一張測通之後，再跑 drop-ca 拿掉舊的。"
}

# 讓這台「既有的某個帳號」也能用圓桌的證登入（權限表上的模式是 as-帳號）。只多放一個主體檔：
# 那個帳號原本的鑰匙、密碼、sshd 設定一樣都不動；它也不受訪客帳號那些限制（那是它本來就有的權限）。
ACCT_MARK="# roundtable-ssh-ca account"
acct_ok() {
  [[ $1 =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || die "帳號名寫法不對：$1"
  case $1 in root|toor|admin|"${USER_OF[ro]}"|"${USER_OF[rw]}") die "這個帳號不能用這條路：$1（root 不開放；訪客帳號用 install）" ;; esac
}

# add-account、add-admin 共用：核對 --name，寫 /etc/ssh/principals/<帳號>（內容 帳號@名字）。
write_principal() {
  local name=$1 acct=$2
  # --name 要跟 install 時用的一樣：寫錯的話，別台的「同名帳號」通行證就進得了這台
  grep -qxF -- "$name-ro" "$PRINC_DIR/${USER_OF[ro]}" 2>/dev/null || grep -qxF -- "$name-rw" "$PRINC_DIR/${USER_OF[rw]}" 2>/dev/null \
    || die "--name $name 跟這台 install 時用的名字不一樣（看 check 的 principals_ro／principals_rw），不寫"
  local f=$PRINC_DIR/$acct
  [[ ! -L $f ]] || die "$PRINC_DIR_REAL/$acct 是一個連結，這支不碰"
  if [[ -e $f ]] && ! head -1 "$f" | grep -qxF -- "$ACCT_MARK"; then die "$PRINC_DIR_REAL/$acct 已經有別人放的檔案，這支不去蓋它"; fi
  mkdir -p "$PRINC_DIR"
  printf '%s\n%s\n' "$ACCT_MARK" "$acct@$name" > "$f"
  chmod 644 "$f"
}
# 管理員等級：讓圓桌的管理員證（主體 root@名字，一張最多 5 分鐘）用 root 登入這台。root 原本的鑰匙和密碼不動。
cmd_add_admin() {
  local name=""
  while [[ $# -gt 0 ]]; do case $1 in --name) name=$(val "$@"); shift 2 ;; *) usage ;; esac; done
  need_root; need_linux
  [[ $name =~ ^[a-z0-9][a-z0-9.-]{0,62}$ ]] || die "--name 要寫權限表上這台的名字（小寫英數、點、減號）"
  [[ -f $CA_FILE ]] || die "這台還沒接入（沒有 $CA_FILE_REAL），先跑 install"
  grep -qxF -- "$TOP_BEGIN" <(tr -d '\r' < "$SSHD_CONFIG") || die "sshd 設定裡沒有圓桌那一段，先跑 install"
  local prl
  prl=$(root_login) || true   # sshd -T 跑不過＝讀不到，照下面那句停手
  case $prl in
    yes|prohibit-password|without-password) ;;
    *) die "這台的 sshd 不讓 root 用鑰匙登入（PermitRootLogin 是 ${prl:-讀不到}）。這支不去改它：要開管理員等級，先由人把它改成 prohibit-password 再來" ;;
  esac
  write_principal "$name" root
  say "✓ 這台開放管理員等級了：圓桌的管理員證（主體 root@$name）可以用 root 登入。sshd 每次登入都重讀，不用重新載入。"
  say "  ！拿到的是完整的 root：持證的人可以改這台任何東西，包括自己加長期鑰匙。只在權限表上給信得過的身分。"
  say "  權限表要兩邊都寫：hosts 的 \"$name\": {\"admin\": true}，grants 給 \"$name\": [\"admin\"]。root 原本的鑰匙和密碼沒動；要收回：drop-admin"
}
root_login() {  # root 實際生效的 PermitRootLogin；假環境由測試指定
  if fake; then printf '%s' "${RT_ENROLL_ROOTLOGIN-prohibit-password}"; return 0; fi
  sshd -T -f "$SSHD_CONFIG" -C "user=root,host=x,addr=127.0.0.1" 2>/dev/null | awk 'tolower($1)=="permitrootlogin"{print tolower($2)}'
}
cmd_drop_admin() {
  [[ $# -eq 0 ]] || usage
  need_root; need_linux
  local f=$PRINC_DIR/root
  [[ -f $f ]] || { say "管理員等級本來就沒有開"; return 0; }
  head -1 "$f" | grep -qxF -- "$ACCT_MARK" || die "$PRINC_DIR_REAL/root 不是這支放的，不刪"
  rm -f "$f"
  say "✓ 已收回：圓桌的管理員證不能再用 root 登入這台（已經連著的連線不會斷）。"
}
cmd_add_account() {
  local name="" acct=""
  while [[ $# -gt 0 ]]; do case $1 in --name) name=$(val "$@"); shift 2 ;; --account) acct=$(val "$@"); shift 2 ;; *) usage ;; esac; done
  need_root; need_linux
  [[ $name =~ ^[a-z0-9][a-z0-9.-]{0,62}$ ]] || die "--name 要寫權限表上這台的名字（小寫英數、點、減號）"
  acct_ok "$acct"
  [[ -f $CA_FILE ]] || die "這台還沒接入（沒有 $CA_FILE_REAL），先跑 install"
  grep -qxF -- "$TOP_BEGIN" <(tr -d '\r' < "$SSHD_CONFIG") || die "sshd 設定裡沒有圓桌那一段，先跑 install"
  if ! fake; then
    id "$acct" >/dev/null 2>&1 || die "這台沒有 $acct 這個帳號（這支不會幫忙建）"
    [[ $(id -u "$acct") -ne 0 ]] || die "帳號 $acct 的 UID 是 0，等於 root，不開放"
  fi
  write_principal "$name" "$acct"
  say "✓ $acct 現在可以用圓桌的證登入這台（主體 $acct@$name）。sshd 每次登入都重讀，不用重新載入。"
  say "  ！這張證拿到的是 $acct 原本的權限：持證的人可以自己往 $acct 的 authorized_keys 加鑰匙，那就不受過期和收回管了。只給信得過的身分。"
  say "  權限表 grants 要給：\"$name\": [\"as-$acct\"]。$acct 原本的鑰匙和密碼沒動；要收回：drop-account --account $acct"
}

cmd_drop_account() {
  local acct=""
  while [[ $# -gt 0 ]]; do case $1 in --account) acct=$(val "$@"); shift 2 ;; *) usage ;; esac; done
  need_root; need_linux
  acct_ok "$acct"
  local f=$PRINC_DIR/$acct
  [[ -f $f ]] || { say "$acct 本來就沒有開"; return 0; }
  head -1 "$f" | grep -qxF -- "$ACCT_MARK" || die "$PRINC_DIR_REAL/$acct 不是這支放的，不刪"
  rm -f "$f"
  say "✓ 已收回：$acct 不能再用圓桌的證登入這台（已經連著的連線不會斷）。"
}

# rollback 時一併收掉 add-account 放的主體檔。
drop_all_accounts() {
  local f
  for f in "$PRINC_DIR"/*; do
    [[ -f $f ]] || continue
    if head -1 "$f" | grep -qxF -- "$ACCT_MARK"; then rm -f "$f"; fi
  done
}

cmd_drop_ca() {
  local want=""
  while [[ $# -gt 0 ]]; do case $1 in --fingerprint) want=$(val "$@"); shift 2 ;; *) usage ;; esac; done
  need_root; need_linux
  [[ $want =~ ^SHA256:[A-Za-z0-9+/]{43}$ ]] || die "--fingerprint 要給完整的 SHA256:…（check 印出來的那串）"
  [[ -f $CA_FILE ]] || die "這台還沒接入"
  ca_fingerprints | grep -qxF "$want" || die "名單裡沒有這顆章"
  [[ $(ca_fingerprints | sort -u | wc -l) -ge 2 ]] || die "這是最後一顆章，拿掉就沒有任何憑證進得來。先 add-ca 加新的"
  local bk tmp line; bk=$(backup) || die "備份沒有做成（磁碟滿了？），什麼都還沒改"; tmp=$(mktemp)
  while IFS= read -r line || [[ -n $line ]]; do
    if [[ -n $line && $line != \#* && $(fp_of_line "$line") == "$want" ]]; then continue; fi
    printf '%s\n' "$line"
  done < "$CA_FILE" > "$tmp"
  write_in_place "$CA_FILE" "$tmp"
  say "✓ 已拿掉 $want（備份在 $bk）。現在認的章：$(ca_fingerprints | paste -sd, -)"
  say "  舊章簽的憑證從現在起登不進來；已經連上的連線要等清場（最多幾分鐘）。"
}

# ── rollback ──
cmd_rollback() {
  need_root; need_linux
  local bk; bk=$(latest_backup)
  [[ -n $bk && -f $bk/sshd_config ]] || die "找不到備份（$BACKUP_BASE/backup-rt-ssh-ca-*）"
  markers_ok
  local tmp; tmp=$(mktemp)
  # 只拿掉我們加的兩段，不整檔蓋回去：備份之後別人改的 sshd 設定要留著
  strip_block "$SSHD_CONFIG" "$TOP_BEGIN" "$TOP_END" | strip_block /dev/stdin "$MATCH_BEGIN" "$MATCH_END" > "$tmp"
  cp -L --preserve=mode,timestamps "$SSHD_CONFIG" "$bk/sshd_config.before-rollback"
  write_in_place "$SSHD_CONFIG" "$tmp"
  if ! sshd_test; then
    cat "$bk/sshd_config.before-rollback" > "$SSHD_CONFIG"
    die "退回後的設定檢查不過，已放回剛才的設定、沒有載入"
  fi
  if ! fake && [[ -d /run/systemd/system ]]; then systemctl disable --now "$TIMER" >/dev/null 2>&1 || true; fi
  rm -f "$CA_FILE" "$PRINC_DIR/${USER_OF[ro]}" "$PRINC_DIR/${USER_OF[rw]}" "$CRON" "$CLEANUP" "$LOGIND" "$POLKIT_RULE" "$POLKIT_PKLA" \
        "$UNIT_DIR/$TIMER" "$UNIT_DIR/${TIMER%.timer}.service"
  if ! fake && [[ -d /run/systemd/system ]]; then systemctl daemon-reload || true; fi
  drop_all_accounts
  rmdir "$PRINC_DIR" 2>/dev/null || true
  if ! fake; then
    local u home
    for u in "${USER_OF[ro]}" "${USER_OF[rw]}"; do
      id "$u" >/dev/null 2>&1 || continue
      # 我們那段 Match 拿掉後，sshd 又會去讀訪客家目錄的 authorized_keys；鎖密碼擋不住鑰匙登入。
      # 所以把帳號設成「已過期」（sshd 會拒絕），並清掉它家目錄裡可能被塞的鑰匙。
      passwd -l "$u" >/dev/null; usermod --expiredate 1 "$u"
      home=$(getent passwd "$u" | cut -d: -f6)
      if [[ -n $home && $home != / && -d $home/.ssh ]]; then rm -rf "${home:?}/.ssh"; fi
      pkill -KILL -u "$u" 2>/dev/null || true
    done
  fi
  reload_sshd
  say "✓ 已退回：這台不再認圓桌的章。兩個訪客帳號留著但設成過期、沒有任何登入方式（要刪：userdel -r claude-ro claude-rw）。"
  say "  cron.deny／at.deny 裡的兩行留著，無害。原本的長期鑰匙從頭到尾沒動過。"
}

[[ $# -ge 1 ]] || usage
cmd=$1; shift
case $cmd in
  check) cmd_check "$@" ;;
  install) cmd_install "$@" ;;
  add-ca) cmd_add_ca "$@" ;;
  drop-ca) cmd_drop_ca "$@" ;;
  add-account) cmd_add_account "$@" ;;
  drop-account) cmd_drop_account "$@" ;;
  add-admin) cmd_add_admin "$@" ;;
  drop-admin) cmd_drop_admin "$@" ;;
  rollback) cmd_rollback "$@" ;;
  *) usage ;;
esac
