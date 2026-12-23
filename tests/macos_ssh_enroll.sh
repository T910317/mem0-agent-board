#!/bin/bash
# 在拋棄式的真 Mac（GitHub runner）上演練 tools/ssh-ca-enroll-macos.sh：真的 sshd、真的憑證、真的登入。
# 會改這台的 /etc/ssh，只能在拋棄式機器上跑。
set -uo pipefail
[[ ${GITHUB_ACTIONS:-} == true ]] || { echo "只在 GitHub runner 上跑"; exit 2; }
S=$PWD/tools/ssh-ca-enroll-macos.sh; W=$(mktemp -d); ME=$(id -un); BAD=0
ok() { if [[ $2 -eq 0 ]]; then echo "PASS $1"; else echo "FAIL $1"; BAD=1; fi; }
no() { if [[ $2 -ne 0 ]]; then echo "PASS $1"; else echo "FAIL $1"; BAD=1; fi; }
E() { sudo /bin/bash "$S" "$@"; }
cd "$W" || exit 1
for k in ca ca2 user long; do ssh-keygen -q -t ed25519 -N "" -C "$k" -f "$k"; done
FP=$(ssh-keygen -lf ca.pub | awk '{print $2}')
PORT=2222
cat "$W/long.pub" >> ~/.ssh/authorized_keys 2>/dev/null || { mkdir -m 700 -p ~/.ssh; cat "$W/long.pub" >> ~/.ssh/authorized_keys; }
chmod 700 ~/.ssh; chmod 600 ~/.ssh/authorized_keys; chmod go-w ~   # runner 的權限太寬，sshd 會連舊鑰匙都不收
sudo ssh-keygen -A >/dev/null
sudo /usr/sbin/sshd -f /etc/ssh/sshd_config -p $PORT -E "$W/sshd.log" -o PidFile="$W/pid" -o PerSourcePenalties=no
restart() { sudo kill "$(sudo cat "$W/pid")"; sleep 1; sudo /usr/sbin/sshd -f /etc/ssh/sshd_config -p $PORT -E "$W/sshd.log" -o PidFile="$W/pid" -o PerSourcePenalties=no; sleep 1; }   # 測試用的常駐 sshd 才需要
L() { ssh -p $PORT -o BatchMode=yes -o IdentitiesOnly=yes -o IdentityAgent=none -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR "$@" "$ME@127.0.0.1" id -un; }
sign() { rm -f user-cert.pub; ssh-keygen -q -s "$1" -I t -n "$2" -V "${3:--1m:+5m}" user.pub; }
C() { L -i user -o CertificateFile=user-cert.pub; }
sleep 1
L -i long >/dev/null; ok "前提：舊鑰匙登得進去" $?
sign ca "$ME@mini"; C; no "接入前：證進不去" $?
before=$(sudo /usr/sbin/sshd -T | shasum)

E install --name mini --account "$ME" --ca ca; no "拿私鑰當章：拒絕" $?
E install --name mini --account nobody-here --ca ca.pub; no "沒有的帳號：拒絕" $?
E install --name mini --account root --ca ca.pub; no "root：拒絕" $?
[[ $(sudo /usr/sbin/sshd -T | shasum) == "$before" ]]; ok "被拒絕時什麼都沒改" $?

E install --name mini --account "$ME" --ca ca.pub; ok "接入" $?
restart
sign ca "$ME@mini"; [[ $(C) == "$ME" ]]; ok "對的證：登得進去" $?
sign ca "$ME@max"; C; no "別台的證：拒絕" $?
sign ca "root@mini"; C; no "別的帳號的證：拒絕" $?
sign ca "$ME@mini" "-10m:-5m"; C; no "過期的證：拒絕" $?
sign ca2 "$ME@mini"; C; no "別顆章：拒絕" $?
L -i long >/dev/null; ok "舊鑰匙照舊" $?
out=$(E install --name mini --account "$ME" --ca ca.pub 2>&1) && [[ $out != *"unbound variable"* && $(grep -c . /etc/ssh/roundtable_ca.pub) -eq 1 ]]; ok "重跑不會越疊越多" $?

E add-ca --ca ca2.pub; ok "加第二顆章" $?
sign ca2 "$ME@mini"; C; ok "新章也認" $?
E drop-ca --fingerprint "$FP"; ok "拿掉舊章" $?
sign ca "$ME@mini"; C; no "舊章：拒絕" $?
sign ca2 "$ME@mini"; C; ok "新章還在" $?
E drop-ca --fingerprint "$(ssh-keygen -lf ca2.pub | awk '{print $2}')"; no "最後一顆不給拿" $?

E rollback; ok "退回" $?
[[ $(sudo /usr/sbin/sshd -T | shasum) == "$before" ]]; ok "退回後設定跟接入前相同" $?
restart
sign ca2 "$ME@mini"; C; no "退回後：證進不去" $?
L -i long >/dev/null; ok "退回後：舊鑰匙照舊" $?

echo "BogusDirective yes" | sudo tee /etc/ssh/sshd_config.d/900-bad.conf >/dev/null
E install --name mini --account "$ME" --ca ca.pub; no "原本的設定就壞的：停手" $?
[[ ! -e /etc/ssh/roundtable_ca.pub ]]; ok "停手時沒留東西" $?
sudo rm -f /etc/ssh/sshd_config.d/900-bad.conf
echo "TrustedUserCAKeys /etc/ssh/other.pub" | sudo tee /etc/ssh/sshd_config.d/010-other.conf >/dev/null
sudo cp ca2.pub /etc/ssh/other.pub
out=$(E install --name mini --account "$ME" --ca ca.pub 2>&1); no "已經有別顆章：不去蓋" $?
[[ $out == *✗* && $out != *"unbound variable"* ]]; ok "停手時講得出原因" $?; echo "$out"
sudo rm -f /etc/ssh/sshd_config.d/010-other.conf /etc/ssh/other.pub
sudo kill "$(sudo cat "$W/pid")"
[[ $BAD -eq 0 ]] && echo "全部通過" || { sudo tail -30 "$W/sshd.log"; exit 1; }
