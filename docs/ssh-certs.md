# 一次性 SSH 鑰匙（`ssh_cert_request`）

AI 要連某台機器做事前，先向圓桌領一張「只開這一台、幾分鐘就過期」的 SSH 憑證。
比喻：圓桌是櫃台，憑證是蓋了章的臨時通行證；每台機器只要認得櫃台的章就好，不用再一把一把發鑰匙。

- AI 手上的私鑰是自己臨時產生的，**從不交給圓桌**；圓桌只拿公鑰去簽。
- CA 私鑰只放在圓桌主機上，AI 碰不到。
- 誰能進哪台、唯讀還是可寫，寫在權限表 `acl.json`，**只有使用者能改**；AI 沒有任何工具能改它。
- 每次簽發在圓桌留一筆紀錄（`type=sshcert`，專案 `permissions`）：誰、哪台、ro/rw、幾分鐘、序號、原因。

兩個檔案（CA 私鑰、權限表）任一個不存在，功能就是關著，工具會回「還沒啟用」。

## 一、圓桌主機：建 CA 與權限表

```bash
mkdir -p data/ssh-ca && cd data/ssh-ca
ssh-keygen -t ed25519 -N "" -C roundtable-ssh-ca -f ca_key   # ca_key 是 CA 私鑰，絕不外流；ca_key.pub 要發給每台機器
chmod 600 ca_key
```

`docker-compose.yml` 已把 `./data/ssh-ca` 唯讀掛進容器的 `/ssh-ca`。路徑可用 `.env` 的 `RT_SSH_CA_KEY`、`RT_SSH_ACL` 改。

`data/ssh-ca/acl.json`（每次簽發都重讀，改完不用重開）：

```json
{
  "max_minutes": 15,
  "hosts": {
    "w680": {"from": "192.168.100.99/32"}
  },
  "grants": {
    "codex-vm228": {"w680": ["ro", "rw"]},
    "claude-chat": {"w680": ["ro"]}
  }
}
```

- `grants`：身分 → 主機 → 允許的模式（`ro` 唯讀、`rw` 可寫）。沒列的一律拒。
- `hosts.<主機>.from`：選填，這台的憑證只准從哪些位址使用（例如只准控制站 VM228 連）。最寬只收 /16（IPv6 /48）。同一台機器若在 grants 裡同時用名字和 IP 授權，兩個名字的 `from` 都要寫。
- `max_minutes`：時效上限（預設 10，最多 60）。AI 要求更久會被截斷。
- 主機名就是憑證上的「主體」前半段：`w680` 的唯讀憑證主體是 `w680-ro`。

## 二、每台被連的機器：認櫃台的章

把 `ca_key.pub` 放上去，再讓 sshd 只認「這台的主體」。唯讀／可寫靠**兩個不同的帳號**分開（唯讀帳號本身沒有寫入權限）。

Linux（`/etc/ssh/sshd_config` 加兩行，**一定要放在所有 `Match` 區塊之前**，然後 `sudo sshd -t && systemctl reload ssh`）：

```
TrustedUserCAKeys /etc/ssh/roundtable_ca.pub
AuthorizedPrincipalsFile /etc/ssh/principals/%u
```

```bash
sudo mkdir -p /etc/ssh/principals
echo "w680-ro" | sudo tee /etc/ssh/principals/claude-ro   # 唯讀帳號只認 w680-ro
echo "w680-rw" | sudo tee /etc/ssh/principals/claude-rw   # 可寫帳號只認 w680-rw
```

Windows OpenSSH（`C:\ProgramData\ssh\sshd_config`，同樣兩行，路徑換成 `__PROGRAMDATA__/ssh/...`，改完 `Restart-Service sshd`）。預設設定檔結尾有 `Match Group administrators`，兩行要加在它**前面**，加在檔尾就只對管理員生效。
注意：Windows 管理員群組的帳號會走 `administrators_authorized_keys`，憑證登入請用非管理員帳號當唯讀帳號。

**這兩個帳號一定要關掉「自己加鑰匙」這條後門**：不然 AI 登入後把自己的公鑰寫進 `~/.ssh/authorized_keys`，之後就能一直登入，「幾分鐘過期」和撤銷全部失效。在 `sshd_config` 檔尾加：

```
Match User claude-ro,claude-rw
    AuthorizedKeysFile none
    PasswordAuthentication no
    ChannelTimeout session=30m
    UnusedConnectionTimeout 5m
```

（`ChannelTimeout`、`UnusedConnectionTimeout` 要 OpenSSH 9.2 以上；Windows 內建的 OpenSSH 8.x 不認得這兩行，會讓 sshd 起不來，Windows 請拿掉這兩行。這兩個帳號不能是管理員。）
改完一定先檢查：`sudo sshd -t`，再用 `sudo sshd -T -C user=claude-ro,host=x,addr=127.0.0.1 | grep -iE 'authorizedkeysfile|trustedusercakeys|authorizedprincipalsfile'` 確認實際生效的值（Ubuntu 的 `sshd_config.d/` 片段先讀到的會蓋掉主檔，同一設定項以先讀到的為準）。

除了 authorized_keys，還有別的「留後門」方式，這兩個帳號也要關：
- Linux：鎖密碼 `sudo passwd -l claude-ro`（rw 同）；把兩個帳號寫進 `/etc/cron.deny`、`/etc/at.deny`；`sudo loginctl disable-linger claude-ro`（rw 同），不讓它們留 `systemd --user` 常駐。
- Windows：不給這兩個帳號建立排程工作的權限，「啟動」資料夾設成它們不能寫。
- 不放心時，在被連端排程每 10 分鐘 `pkill -u claude-ro; pkill -u claude-rw`，清掉憑證過期後還留著的程序。principals 檔與資料夾要歸 root（Windows 是 SYSTEM／Administrators）所有，這兩個帳號本身不能寫。

其他帳號原本的 `authorized_keys` 不受影響；確認憑證登入可用之後，再逐步把舊鑰匙收掉。

要知道的限制：
- 「ro」只靠帳號本身的檔案權限；AI 在那台仍然能執行任何那個帳號能跑的命令。
- 憑證過期只擋**新的**登入；已經連上的連線（含 ControlMaster 共用連線）會撐到斷線為止。上面的 `ChannelTimeout`／`UnusedConnectionTimeout` 與定期 `pkill` 就是為了把這段收掉（`ClientAliveInterval` 只會斷「對方已死」的連線，擋不住）。

## 三、AI 怎麼用

```bash
ssh-keygen -t ed25519 -N "" -f /tmp/rt_w680          # 1. 臨時鑰匙，私鑰留在自己身上
# 2. 叫 ssh_cert_request(host="w680", public_key=<rt_w680.pub 那一行>, mode="ro", reason="看 GPU 溫度")
# 3. 回傳的 cert 存成 /tmp/rt_w680-cert.pub
ssh -i /tmp/rt_w680 claude-ro@192.168.100.69           # ssh 會自動帶同名的 -cert.pub
rm /tmp/rt_w680 /tmp/rt_w680.pub /tmp/rt_w680-cert.pub # 4. 用完刪掉
```

被拒時錯誤會列出你目前能領哪些；要開權限請在專案聊天問使用者，不要自己找別的鑰匙繞過。

## 安全底線

- 憑證只帶 `permit-pty`：不能轉送埠、不能轉送代理、不能 X11。
- 一張憑證只有一個主體，拿去別台不認（別台的 principals 檔沒有這個名字）。
- 時效從簽發前 1 分鐘起算（容忍時鐘誤差）到 N 分鐘後。
- 同一身分一小時最多 30 張（防迴圈，不是安全邊界）。
- 看起來像私鑰的輸入整筆拒收，不存、不回顯；公鑰本體不存，只存指紋。
- 撤銷：短時效本身就是撤銷；要立刻作廢某一張，在機器上用 KRL（規格檔每行寫 `serial: 序號`，`ssh-keygen -k -f revoked.krl -s ca_key.pub 規格檔`，再設 `RevokedKeys`；純文字檔不能寫序號；每台被連的機器都要放一份），或直接從權限表拿掉身分（下一張就領不到）。
- 權限表任何一處寫錯（多了不認得的欄位、大小寫打錯、型別不對、主機重名、hosts 有 grants 沒有的主機、from 解析不過、max_minutes 不是 1～60 整數、同一層有重複欄位、from 網段太寬）整份停用、一張都不簽，寧可全停也不悄悄放寬。
