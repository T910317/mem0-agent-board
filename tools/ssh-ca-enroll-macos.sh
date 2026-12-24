#!/bin/bash
# 讓一台 Mac 的「既有帳號」可以用圓桌的短效證登入（權限表的 as-帳號）。macOS 內建的 bash 3.2 就能跑。
# 只多放三個檔，不改主設定檔，不建帳號，不動任何人的 authorized_keys，也不會打開「遠端登入」。
# macOS 的 sshd 每條連線才啟動一次，所以不用重新載入，現有連線不受影響。
#
#   sudo bash ssh-ca-enroll-macos.sh check
#   sudo bash ssh-ca-enroll-macos.sh install --name mini --account alice --ca ca_key.pub
#   sudo bash ssh-ca-enroll-macos.sh add-ca --ca new_ca.pub            換章第一步：新舊兩顆都認
#   sudo bash ssh-ca-enroll-macos.sh drop-ca --fingerprint SHA256:…    換章第二步：拿掉舊的
#   sudo bash ssh-ca-enroll-macos.sh rollback                          拿掉這支放的檔案
#
# 持證的人拿到的就是那個帳號原本的權限；要知道的限制跟 docs/ssh-certs.md 的「as-帳號」一節相同。
set -euo pipefail

CONF=/etc/ssh/sshd_config
FRAG=/etc/ssh/sshd_config.d/050-roundtable-ssh-ca.conf   # 排在系統的 100-macos.conf 前面：先讀到的算數
CA_FILE=/etc/ssh/roundtable_ca.pub
PRINC_DIR=/etc/ssh/roundtable_principals
MARK="# ssh-ca-enroll-macos.sh 產生，不要手改"
SSHD=/usr/sbin/sshd

say() { echo "$*"; }
die() { echo "✗ $*" >&2; exit 1; }
usage() { sed -n '2,14p' "$0"; exit 2; }
val() { [[ $# -ge 2 && -n $2 ]] || die "$1 後面要接一個值"; printf '%s' "$2"; }

TMP=$(mktemp -d)
UNDO=0
on_exit() {
  local rc=$?
  if [[ $UNDO -eq 1 && $rc -ne 0 ]]; then
    restore
    echo "✗ 沒有完成，已放回動手前的樣子" >&2
  fi
  rm -rf "$TMP"
}
trap on_exit EXIT

# 動手前把自己管的三樣東西抄一份；失敗就整份放回去
snapshot() {
  mkdir "$TMP/old"
  if [[ -f $FRAG ]]; then cp -p "$FRAG" "$TMP/old/frag"; fi
  if [[ -f $CA_FILE ]]; then cp -p "$CA_FILE" "$TMP/old/ca"; fi
  if [[ -d $PRINC_DIR ]]; then cp -Rp "$PRINC_DIR" "$TMP/old/princ"; fi
  UNDO=1
}
restore() {
  rm -f "$FRAG" "$CA_FILE"
  rm -rf "$PRINC_DIR"
  if [[ -f $TMP/old/frag ]]; then cp -p "$TMP/old/frag" "$FRAG"; fi
  if [[ -f $TMP/old/ca ]]; then cp -p "$TMP/old/ca" "$CA_FILE"; fi
  if [[ -d $TMP/old/princ ]]; then cp -Rp "$TMP/old/princ" "$PRINC_DIR"; fi
}

need_mac_root() {
  [[ $(uname -s) == Darwin ]] || die "這支只給 macOS 用；Linux 用 ssh-ca-enroll.sh"
  [[ $(id -u) -eq 0 ]] || die "要用 sudo 執行"
  [[ -f $CONF ]] || die "找不到 $CONF"
}

effective() { "$SSHD" -T -f "$CONF" -C "user=$1,host=x,addr=127.0.0.1" 2>/dev/null; }
setting() { effective "$1" | awk -v k="$2" 'tolower($1)==k {print $2; exit}'; }

fp_of_line() { printf '%s\n' "$1" > "$TMP/line"; ssh-keygen -lf "$TMP/line" | awk '{print $2}'; }
ca_fingerprints() {
  [[ -f $CA_FILE ]] || return 0
  local line
  while IFS= read -r line || [[ -n $line ]]; do
    [[ -z $line || $line == \#* ]] || fp_of_line "$line"
  done < "$CA_FILE"
}

read_ca() {   # 只收一行公鑰；像私鑰的直接拒絕，不印內容
  [[ -f $1 ]] || die "找不到 CA 公鑰檔（--ca 要給 ca_key.pub 的路徑）"
  if grep -qE 'PRIVATE KEY|b3BlbnNzaC1rZXktdjE' "$1"; then die "這看起來是私鑰！只能放 CA 的公鑰（內容沒有印出來）"; fi
  local line
  line=$(tr -d '\r' < "$1" | grep -vE '^[[:space:]]*(#|$)' || true)
  [[ $line =~ ^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521))[[:space:]]+[A-Za-z0-9+/=]+([[:space:]][^$'\n']*)?$ ]] || die "CA 公鑰檔要剛好是一行 SSH 公鑰"
  fp_of_line "$line" >/dev/null 2>&1 || die "ssh-keygen 讀不懂這個 CA 公鑰檔"
  printf '%s\n' "$line"
}

add_ca_line() {
  local fp
  fp=$(fp_of_line "$1")
  if ca_fingerprints | grep -qxF "$fp"; then say "這顆章已經在裡面：$fp"; return 0; fi
  printf '%s\n' "$1" >> "$CA_FILE"
  chown root:wheel "$CA_FILE"; chmod 644 "$CA_FILE"
}

cmd_install() {
  local name="" account="" ca="" line cur
  while [[ $# -gt 0 ]]; do
    case $1 in
      --name) name=$(val "$@"); shift 2 ;;
      --account) account=$(val "$@"); shift 2 ;;
      --ca) ca=$(val "$@"); shift 2 ;;
      *) usage ;;
    esac
  done
  [[ $name =~ ^[a-z0-9][a-z0-9.-]{0,62}$ ]] || die "--name 要是權限表上這台的名字（小寫英數、點、減號）"
  [[ $account =~ ^[A-Za-z0-9_][A-Za-z0-9._-]*$ ]] || die "--account 要是這台既有的帳號"
  id "$account" >/dev/null 2>&1 || die "這台沒有 $account 這個帳號"
  [[ $(id -u "$account") -ne 0 ]] || die "不開放 root"
  line=$(read_ca "$ca")
  "$SSHD" -t -f "$CONF" 2>/dev/null || die "這台現在的 sshd 設定檢查就不過，先修好再接入。什麼都還沒改"
  cur=$(setting "$account" trustedusercakeys)
  [[ -z $cur || $cur == none || $cur == "$CA_FILE" ]] || die "這台已經設了別的 TrustedUserCAKeys（${cur}），不去蓋它"
  cur=$(setting "$account" authorizedprincipalsfile)
  [[ -z $cur || $cur == none || $cur == "$PRINC_DIR/%u" ]] || die "這台已經設了別的 AuthorizedPrincipalsFile（${cur}），不去蓋它"
  if [[ -e $FRAG ]] && ! head -1 "$FRAG" | grep -qxF -- "$MARK"; then die "$FRAG 不是這支放的，不去蓋它"; fi

  snapshot
  mkdir -p "$PRINC_DIR" "$(dirname "$FRAG")"
  chown root:wheel "$PRINC_DIR"; chmod 755 "$PRINC_DIR"
  add_ca_line "$line"
  printf '%s@%s\n' "$account" "$name" > "$PRINC_DIR/$account"
  chown root:wheel "$PRINC_DIR/$account"; chmod 644 "$PRINC_DIR/$account"
  printf '%s\nTrustedUserCAKeys %s\nAuthorizedPrincipalsFile %s/%%u\n' "$MARK" "$CA_FILE" "$PRINC_DIR" > "$FRAG"
  chown root:wheel "$FRAG"; chmod 644 "$FRAG"
  "$SSHD" -t -f "$CONF" || die "加上去之後 sshd 設定檢查不過"
  [[ $(setting "$account" trustedusercakeys) == "$CA_FILE" && $(setting "$account" authorizedprincipalsfile) == "$PRINC_DIR/%u" ]] \
    || die "設定沒有生效（主設定檔可能沒有 Include sshd_config.d，或前面有別的設定先讀到）"
  UNDO=0
  say "✓ $account 可以用圓桌的證登入了（主體 $account@${name}）。下一條連線就生效，原本的鑰匙照舊"
  cmd_check
}

cmd_add_ca() {
  [[ ${1:-} == --ca && $# -eq 2 ]] || usage
  [[ -f $FRAG ]] || die "這台還沒接入，先跑 install"
  local line
  line=$(read_ca "$2")
  snapshot
  add_ca_line "$line"
  UNDO=0
  cmd_check
}

cmd_drop_ca() {
  [[ ${1:-} == --fingerprint && $# -eq 2 ]] || usage
  local line n=0 hit=0
  [[ -f $CA_FILE ]] || die "這台還沒接入"
  : > "$TMP/keep"
  while IFS= read -r line || [[ -n $line ]]; do
    [[ -z $line || $line == \#* ]] && continue
    if [[ $(fp_of_line "$line") == "$2" ]]; then hit=1; else printf '%s\n' "$line" >> "$TMP/keep"; n=$((n + 1)); fi
  done < "$CA_FILE"
  [[ $hit -eq 1 ]] || die "沒有這顆章：$2"
  [[ $n -gt 0 ]] || die "這是最後一顆章，不給拿；要整個收掉用 rollback"
  snapshot
  cat "$TMP/keep" > "$CA_FILE"
  UNDO=0
  cmd_check
}

cmd_rollback() {
  if [[ -e $FRAG ]] && ! head -1 "$FRAG" | grep -qxF -- "$MARK"; then die "$FRAG 不是這支放的，不動它"; fi
  rm -f "$FRAG" "$CA_FILE"
  rm -rf "$PRINC_DIR"
  "$SSHD" -t -f "$CONF" || die "退回了，但 sshd 設定檢查不過，請看 $CONF"
  say "✓ 已退回：這台不再認圓桌的章。原本的鑰匙沒動過"
}

cmd_check() {
  local f fps
  fps=$(ca_fingerprints | paste -sd, -)
  say "ca=${fps:-無}"
  if [[ -d $PRINC_DIR ]]; then
    for f in "$PRINC_DIR"/*; do
      [[ -f $f ]] || continue
      say "account_as=$(basename "$f") principals=$(paste -sd, - < "$f")"
      [[ $(setting "$(basename "$f")" trustedusercakeys) == "$CA_FILE" ]] || say "！設定沒有生效"
    done
  fi
}

[[ $# -ge 1 ]] || usage
cmd=$1; shift
case $cmd in
  check|install|add-ca|drop-ca|rollback) need_mac_root; "cmd_${cmd//-/_}" "$@" ;;
  *) usage ;;
esac
