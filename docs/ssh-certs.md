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
sudo install -d -m 700 -o "$USER" data/ssh-ca && cd data/ssh-ca   # docker 可能已經先用 root 建了這個資料夾
ssh-keygen -t ed25519 -N "" -C roundtable-ssh-ca -f ca_key   # ca_key 是 CA 私鑰，絕不外流；ca_key.pub 要發給每台機器
chmod 600 ca_key
```

`docker-compose.yml` 已把 `./data/ssh-ca` 唯讀掛進容器的 `/ssh-ca`。路徑可用 `.env` 的 `RT_SSH_CA_KEY`、`RT_SSH_ACL` 改。

`data/ssh-ca/acl.json`（每次簽發都重讀，改完不用重開）：

```json
{
  "max_minutes": 15,
  "hosts": {
    "w680": {"from": "192.0.2.99/32"}
  },
  "grants": {
    "codex-ops": {"w680": ["ro", "rw"]},
    "claude-chat": {"w680": ["ro"]}
  }
}
```

- `grants`：身分 → 主機 → 允許的模式（`ro` 唯讀、`rw` 可寫）。沒列的一律拒。
- `hosts.<主機>.from`：選填，這台的憑證只准從哪些位址使用（例如只准控制站連）。最寬只收 /16（IPv6 /48）。同一台機器若在 grants 裡同時用名字和 IP 授權，兩個名字的 `from` 都要寫。
- `max_minutes`：時效上限（預設 10，最多 60）。AI 要求更久會被截斷。
- 主機名就是憑證上的「主體」前半段：`w680` 的唯讀憑證主體是 `w680-ro`。

多台機器的例子（兩台 DGX Spark，只准從控制站和 Mac mini 連）：

```json
{
  "max_minutes": 15,
  "hosts": {
    "gpu-a": {"from": "192.0.2.99/32,192.0.2.4/32"},
    "gpu-b": {"from": "192.0.2.99/32,192.0.2.4/32"}
  },
  "grants": {
    "codex-ops": {"gpu-a": ["ro", "rw"], "gpu-b": ["ro", "rw"]},
    "claude-chat": {"gpu-a": ["ro"], "gpu-b": ["ro"]}
  }
}
```

### 機器和 AI 一多：用分組寫

一台一台、一個一個寫會越寫越長，也容易漏。可以先把 AI 分組（`groups`）、把機器分組（`host_groups`），再在 `grants`、`hosts` 裡用 `@組名` 引用。比喻：不是每個人發一串鑰匙，而是「維運組可以進機房區」。

```json
{
  "max_minutes": 15,
  "groups": {
    "ops": ["codex-mini", "claude-mini"],
    "readers": ["claude-chat", "hermes"]
  },
  "host_groups": {
    "gpu": ["gpu-a", "gpu-b"]
  },
  "hosts": {
    "@gpu": {"from": "192.0.2.99/32,192.0.2.4/32"}
  },
  "grants": {
    "@ops": {"@gpu": ["ro", "rw"], "w680": ["ro"]},
    "@readers": {"@gpu": ["ro"]},
    "claude-mini": {"w680": ["rw"]}
  }
}
```

- 讀進來時就展開成「身分 → 主機 → 模式」，跟一條一條手寫完全一樣；領證時仍然寫單一台的名字，不能寫組名。
- 同一個身分從好幾處拿到的權限**合起來算**（上例 `claude-mini` 在 w680 是 ro＋rw）。只有「加」，沒有「扣掉」的寫法：要收回就把人移出那一組，下一張就領不到。
- 新 AI 上線：把名字加進某一組就好。新機器上線：加進主機組，原本那組該有的來源限制、誰能進都自動套上。
- 定義時不寫 `@`（`"ops": [...]`），引用時才寫（`"@ops"`）。組裡不能再放組。
- `hosts` 裡的主機組只能設 `from`（和下面管理員等級的 `admin`）；`snapshot` 綁的是單一台 VM，要寫在那台自己的名字下（可以跟主機組的 `from` 並存）。同一台的 `from` 只能有一處寫（自己寫了、所屬的組又寫，或兩個組都寫，整份停用）。
- 用了沒定義的組、空的組、組名打錯、引用時忘了寫 `@`（身分名或主機名跟組名一樣），一樣整份停用。
- **把機器移出主機組時要注意**：來源限制是跟著組的。那台如果還有別處單獨授權，移出後就變成「不限來源」，檔案本身沒寫錯、不會報錯。移出前先幫它自己補一條 `from`。

機器的 IP 會變（DHCP）也沒關係：主機名只是憑證上的名字，認不認是那台機器自己的 principals 檔決定的。

## 二、每台被連的機器：認櫃台的章

把 `ca_key.pub` 放上去，再讓 sshd 只認「這台的主體」。唯讀／可寫靠**兩個不同的帳號**分開（唯讀帳號本身沒有寫入權限）。

**Linux 一支做完**：下面這一節的手動步驟（章、兩個帳號、sshd 兩段設定、關後門、定期清場）已經包成 `tools/ssh-ca-enroll.sh`。把它和 `ca_key.pub` 放到那台機器上，以 root 執行：

```bash
sudo bash ssh-ca-enroll.sh check                              # 只看不改：現在認哪顆章、還剩幾把長期鑰匙
sudo bash ssh-ca-enroll.sh install --name w680 --ca ca_key.pub  # 接入（--modes ro 只開唯讀）
sudo bash ssh-ca-enroll.sh rollback                           # 退回接入前的 sshd 設定
```

- 不動任何人的 `authorized_keys`，現有連線不會斷；改之前先備份，`sshd -t` 檢查不過就自動還原、不載入。可以重複執行。
- 會依那台的 OpenSSH、polkit 版本決定寫哪些設定（舊版不認得的不寫）。這台已經在用別的 CA 就停手。
- 清場跟手動版不同：不是每 5 分鐘無條件清一次，而是訪客帳號有程序活超過 `--max-session`（預設 20 分鐘）才整個清掉，短工作不會做到一半被砍。
- 換 CA（換章）：`add-ca --ca 新的.pub`（新舊並存）→ 用新章簽一張測通 → `drop-ca --fingerprint SHA256:…`（拿掉舊的；最後一顆不給拿）。
- 只支援 Linux。Windows 用下面的 `ssh-ca-enroll.ps1`；macOS 用 `ssh-ca-enroll-macos.sh`（見下）；群暉照下面手動做。

**Windows 一支做完**（只開「既有帳號用證登入」，不建唯讀／可寫訪客帳號）：把 `tools/ssh-ca-enroll.ps1` 和 `ca_key.pub` 放到那台，用系統管理員身分執行：

```powershell
powershell -ExecutionPolicy Bypass -File ssh-ca-enroll.ps1 check
powershell -ExecutionPolicy Bypass -File ssh-ca-enroll.ps1 install -Name w680 -Account svc-train -Ca ca_key.pub
powershell -ExecutionPolicy Bypass -File ssh-ca-enroll.ps1 rollback
```

- 權限表給 `"as-svc-train"`，連線用 `rt_client.py ssh w680 --as svc-train --reason "…"`。那個帳號是系統管理員的話，持證的人就有管理員權限；規則同下面「既有的帳號」那節。
- 會重啟 sshd 服務一次（Windows 的 sshd 不會自己重讀設定）。沒起來就自動放回舊設定。長連線會不會斷因版本而異，接之前先確認斷了有人會重連。
- 換 CA 一樣是 `add-ca -Ca 新的.pub` → 測通 → `drop-ca -Fingerprint SHA256:…`，這兩步不用重啟。

macOS 用 `tools/ssh-ca-enroll-macos.sh`，跟 Windows 那支一樣只做「讓既有帳號用證登入」（`as-帳號`）：

```bash
sudo bash ssh-ca-enroll-macos.sh install --name mini --account alice --ca ca_key.pub
```

- 「系統設定 → 一般 → 共享 → 遠端登入」要本來就開著，而且那個帳號在允許名單裡；這支不會去開。
- 只多放設定片段、章、主體檔三樣，主設定檔不動。macOS 的 sshd 每條連線才啟動，不用重新載入。換章 `add-ca`／`drop-ca`，收回 `rollback`。

以下是它們做的事，手動設定或想知道細節時看：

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

Windows OpenSSH（`C:\ProgramData\ssh\sshd_config`，同樣兩行；principals 檔用 `Set-Content -Encoding ascii` 寫，PowerShell 5.1 的 `>` 會存成 UTF-16、sshd 讀不懂；路徑換成 `__PROGRAMDATA__/ssh/...`，改完 `Restart-Service sshd`）。預設設定檔結尾有 `Match Group administrators`，兩行要加在它**前面**，加在檔尾就只對管理員生效。
注意：Windows 管理員群組的帳號會走 `administrators_authorized_keys`，憑證登入請用非管理員帳號當唯讀帳號。

這兩個帳號（尤其 rw）**不能在 sudo、wheel、docker、lxd、adm、disk、libvirt、shadow 這類群組裡**，不然等於拿到 root。

**這兩個帳號一定要關掉「自己加鑰匙」這條後門**：不然 AI 登入後把自己的公鑰寫進 `~/.ssh/authorized_keys`，之後就能一直登入，「幾分鐘過期」和撤銷全部失效。在 `sshd_config` 檔尾加：

```
Match User claude-ro,claude-rw
    AuthorizedKeysFile none
    AuthorizedKeysCommand none
    AuthorizedPrincipalsCommand none
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    ChannelTimeout session*=30m
    UnusedConnectionTimeout 5m
```

（`ChannelTimeout`、`UnusedConnectionTimeout` 要 OpenSSH 9.2 以上、`KbdInteractiveAuthentication` 要 8.7 以上；Windows 內建的 OpenSSH 8.x 不認得，會讓 sshd 起不來，Windows 請拿掉這三行。這兩個帳號不能是管理員。`ChannelTimeout`／`UnusedConnectionTimeout` 只能斷「閒置」的連線，擋不住一直有輸出的連線或背景程序，所以下面的「定期清程序」是**必做**。）
改完一定先檢查：`sudo sshd -t`（重新載入：Ubuntu／Debian 是 `systemctl reload ssh`，RHEL 系是 `systemctl reload sshd`），再用 `sudo sshd -T -C user=claude-ro,host=x,addr=127.0.0.1 | grep -iE 'authorizedkeysfile|trustedusercakeys|authorizedprincipalsfile|passwordauthentication'` 確認實際生效的值（Ubuntu 的 `sshd_config.d/` 片段先讀到的會蓋掉主檔，同一設定項以先讀到的為準）。

除了 authorized_keys，還有別的「留後門」方式，這兩個帳號也要關（**全部必做**）：
- Linux：
  - 鎖密碼：`sudo passwd -l claude-ro`（rw 同）
  - 不准排程：把兩個帳號寫進 `/etc/cron.deny`、`/etc/at.deny`
  - 不准登出後常駐：在 `/etc/systemd/logind.conf` 設 `KillUserProcesses=yes`、`KillOnlyUsers=claude-ro claude-rw`（只殺這兩個帳號，其他人的 tmux 不受影響），然後 `sudo systemctl restart systemd-logind`（或重開機）才生效
  - 不准自己開 linger（systemd 預設允許使用者自己 `loginctl enable-linger`）：加 polkit 規則 `/etc/polkit-1/rules.d/50-no-linger-claude.rules`：
    ```
    polkit.addRule(function(action, subject) {
      if (action.id == "org.freedesktop.login1.set-self-linger" &&
          (subject.user == "claude-ro" || subject.user == "claude-rw")) { return polkit.Result.NO; }
    });
    ```
    先用 `pkaction --version` 看版本：0.106 以上才讀上面這種規則；0.105（Debian 11、Ubuntu 22.04）會**默默忽略**，要改寫 `/etc/polkit-1/localauthority/50-local.d/50-no-linger-claude.pkla`：
    ```
    [no linger for claude]
    Identity=unix-user:claude-ro;unix-user:claude-rw
    Action=org.freedesktop.login1.set-self-linger
    ResultAny=no
    ResultInactive=no
    ResultActive=no
    ```
  - 定期清程序：root 的排程每 5 分鐘跑一次 `loginctl disable-linger claude-ro claude-rw; for u in claude-ro claude-rw; do systemctl kill -s KILL user-$(id -u $u).slice; pkill -KILL -u $u; done`（用 KILL 程序攔不下來；殺整個 slice，一直 fork 也躲不掉；順便把萬一被打開的 linger 再關掉）。這會順便切斷超過效期還掛著的連線；AI 要長時間工作就重新領憑證。
- Windows：
  - 定期清程序：用系統管理員建一個排程，每 5 分鐘以 SYSTEM 執行 `Get-Process -IncludeUserName | Where-Object { $_.UserName -match '\\claude-(ro|rw)$' } | Stop-Process -Force`
  - 不准排程：在「本機安全性原則 → 使用者權限指派 → 拒絕以批次工作登入」加入這兩個帳號（排程是 SYSTEM 服務寫的，對 Tasks 資料夾設權限擋不住）
  - 「啟動」資料夾（`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup`）對這兩個帳號設拒絕寫入
- 建議：在被連端防火牆只准這兩個帳號連回圓桌需要的位址，減少拿它當跳板的機會。
- 注意：設了 `RevokedKeys` 卻檔案不存在或讀不到時，sshd 會拒絕**所有**公鑰登入；先建好檔再設。`RevokedKeys` 也要放在所有 `Match` 區塊**之前**（Windows 加在檔尾會落進 `Match Group administrators`，只對管理員生效）。

其他帳號原本的 `authorized_keys` 不受影響；確認憑證登入可用之後，再逐步把舊鑰匙收掉。

要知道的限制：
- 「ro」只靠帳號本身的檔案權限；AI 在那台仍然能執行任何那個帳號能跑的命令。
- 憑證過期只擋**新的**登入；已經連上的連線（含 ControlMaster 共用連線）會撐到斷線為止。真正收掉它們的是上面「必做」的定期清程序（`ChannelTimeout` 只斷閒置連線；`ClientAliveInterval` 只斷「對方已死」的連線，都擋不住）。

### 讓既有的帳號也能用證登入（`as-帳號`）

兩個訪客帳號是給 AI 的。人自己要從電腦連進去，或要用某個服務帳號（例如 `hermes`）的身分做事，用第三種模式：

1. 那台機器（已經 `install` 過）：`sudo bash ssh-ca-enroll.sh add-account --name app1 --account hermes`。只多放一個檔 `/etc/ssh/principals/hermes`，不重新載入 sshd。
2. 權限表給誰：`"grants": {"alice-laptop": {"app1": ["as-hermes"]}}`。
3. 連線：`python3 rt_client.py ssh app1 --as hermes --reason "…"`。

要知道的事：
- 這張證拿到的就是那個帳號**原本的權限**（它能 sudo，持證的人就能 sudo），所以 `as-帳號` 只給信得過的身分。`root` 不開放。
- 憑證本身照樣只允許開終端機與跑命令（不能轉埠、不能轉送 agent、不能 X11），來源限制也照樣寫在憑證裡。但機器端給訪客帳號的那些限制（定時清場、連線時間上限、不能排程）**不套用**在這種帳號上：憑證過期只擋新的登入，已經連上的不會被踢。
- 憑證裡的主體是 `帳號@主機`（例如 `hermes@app1`），跟訪客帳號的 `主機-ro`／`主機-rw` 不會撞名。
- 那個帳號原本的鑰匙和密碼照舊可用，這支不動它們；要不要收，另外決定。
- **這不是「拿不走的短效權限」**：持證的人登入後可以自己往那個帳號的 `authorized_keys` 加一把鑰匙，之後憑證過期、權限表收回、`drop-account` 都擋不住那把鑰匙。訪客帳號沒有這個問題（它們的 `authorized_keys` 被關掉了）。所以 `as-帳號` 是「少發一把長期鑰匙、每次進門留紀錄」，不是用來防持證的人；`check` 會列出每個帳號還有幾把長期鑰匙，可以定期對。
- `add-account` 的 `--name` 要跟 `install` 時一樣，寫錯會被拒絕。
- 收回：`drop-account --account hermes`，或把權限表那一項拿掉。`rollback` 會一併收掉。

### 管理員等級（`admin`）：5 分鐘的 root

要裝系統套件、改系統設定、重啟服務這類訪客帳號做不到的事，用第四種模式。比喻：平常發的是訪客證，這張是**限時五分鐘的總務鑰匙**，借的時候要在登記簿上寫用途。

1. 那台機器（已經 `install` 過）：`sudo bash ssh-ca-enroll.sh add-admin --name r740`。只多放一個檔 `/etc/ssh/principals/root`（內容 `root@r740`），sshd 設定不動、不用重新載入。那台的 sshd 要本來就允許 root 用鑰匙登入（`PermitRootLogin prohibit-password` 或 `yes`）；不允許的話這支會停手，不會去改它。（這是好意檢查，只照本機連線的情況問 sshd；設定裡另有 `Match Address` 或 `DenyUsers root` 的話，以實際連一次為準。）
2. 權限表**兩邊都要寫**才領得到：`hosts` 標 `"admin": true`（同一處或同一台一定要有 `from`），`grants` 給 `"admin"`。`grants` 給了、`hosts` 沒標，或沒寫 `from`，整份權限表停用（避免手滑就開出 root）；只標了 `hosts`、還沒給任何人是可以的：
   ```json
   {"hosts":  {"r740": {"from": "192.0.2.99/32", "admin": true}},
    "grants": {"@ops": {"r740": ["ro", "rw", "admin"]}}}
   ```
   `admin` 也可以寫在主機組上（`"@pve": {"admin": true}`）。同一台一處寫 true、一處寫 false（組說開、自己說不開），整份權限表停用，不猜哪個算數。
3. 連線：`python3 rt_client.py ssh r740 --admin --reason "換網卡驅動"`。

要知道的事：
- 一張最多 **5 分鐘**（`max_minutes` 設得更短就照它），`reason` 至少要有 3 個字，沒寫不發；每次領都留紀錄（誰、哪台、原因、序號）。
- 5 分鐘管的是「幾分鐘內可以進門」；已經連上的連線不會被踢掉，所以進去做完就離開。
- 拿到的是完整的 root：可以改任何東西，包括自己加長期鑰匙。所以只給信得過的身分、只開在需要的機器；**圓桌自己那台不要開**（它握著印章，開了等於能自己發證給自己）。
- 憑證照樣只允許終端機與命令（不能轉埠、轉送 agent、X11），來源限制照樣寫進憑證。主體是 `root@主機`，別的模式領不到這個主體（`as-root` 一律拒絕）。
- root 原本的鑰匙和密碼照舊可用，這支不動；緊急入口（實體鑰匙、主控台）請另外留著，不要只靠這條路。
- 收回：`drop-admin`，或把權限表的 `admin` 拿掉。`rollback` 會一併收掉。`check` 會印 `admin=on`。

### 本地模型出門前先審（`review`，目前鎖住，還不能用）

> **現在寫了 `review`，名單上的身分一律領不到證**（擋下，不是放行），也不會寄審查信。原因：審查者的「通過」只認圓桌權杖，還沒要求簽名，權杖被偷就能假造。開關寫死在程式裡（`server/ssh_certs.py` 的 `REVIEW_READY`），權限表和環境變數打不開；等審查者也要簽名的那一版才開放。下面寫的是開放之後的用法。

自家的本地模型（尤其是解除拒答的版本）比較容易被網頁內容帶偏。可以讓名單上的身分**每次領證都先由一個雲端模型審過**。
比喻：學生要出校門，先把「去哪、做什麼、怎麼回來」寫在外出單上給老師看；老師簽名後，這張單子只能去那個地方做那件事。

```json
{"groups": {"local": ["deepseek-vm1", "mistral-vm1"]},
 "review": {"agents": ["@local"], "by": "gemini"},
 "grants": {"@local": {"app1": ["ro", "rw"]}}}
```

- 沒寫 `review` 就跟以前一樣。不在名單上的身分照權限表自動領，不受影響。舊版圓桌讀到 `review` 會整份停發：**先換版再改表**，退版前先把這一欄拿掉。
- 名單上的身分沒列在 `grants` 裡就什麼都領不到；`review` 是多一道鎖，不會多給權限。
- `by` 是一位審查者的圓桌身分，只收 `claude`、`codex`、`gemini`、`agy` 開頭的，而且不能跟被審的同一家。它的權杖**不能放在被審的模型讀得到的機器上**。
- 名單上的身分只能給 `ro`、`rw`；給了 `admin` 或 `as-帳號` 整份停用（那兩種登入後能替自己留長期鑰匙，審一次等於永久放行）。

流程：
1. `python3 rt_client.py ssh app1 --rw --review --reason "服務卡住；退回＝再重啟一次" -- systemctl --user restart llm`
2. 第一次圓桌寄一封 `[agy] 出門審查：…` 給審查者，回「已送審」，不發證。審查者回信的第一句要剛好是「判定：通過」。
3. 幾分鐘後**原樣再跑一次**：過了就拿到證，命令寫死在證裡，連進去只跑得了那一段（標準輸入與用戶端另外帶的命令都關掉）。改一個字就要重審；同一個核准只能領一張。

不會卡住，也不會默默放行：沒過、30 分鐘沒人回、回得不清楚、審查者額度用完，一律**不發**，錯誤訊息會叫它先做別的。一小時最多送審 6 次。圓桌重開後，還沒用的核准作廢。

要知道的限制：
- 證還沒過期前（幾分鐘），同一段命令可以重複跑。
- 審查者只看得到命令和理由。命令若去執行那台上的某個檔案，審查者看不到檔案內容，照規則應該判不通過。
- **這道鎖認的是圓桌身分，不是模型本人**。本地模型若跟別的 AI 共用同一個系統帳號，就讀得到對方的圓桌權杖，可以冒名領證、整個繞過。用之前先把它隔開（例如用 bubblewrap 關起來，或給它自己的系統帳號、不給 sudo）。

### 用自己的私鑰簽名領證（`keys`，選用）

圓桌權杖是「說自己是誰」，被別人抄走就能冒名。登記公鑰之後，每次領證都要用自己的私鑰簽名，抄到權杖也領不到證。

1. 在那個 AI 自己的機器上跑 `rt_client.py id-key`：第一次會產生私鑰 `~/.config/roundtable/id_ed25519`（可用 `RT_ID_KEY` 換位置；不設密碼，AI 才能自己用），並印出公鑰那一行。
2. 使用者把公鑰加進權限表：
   ```json
   "keys": {"codex-mini": "ssh-ed25519 AAAA…"}
   ```
   換鑰匙期間可以寫一串，最多兩把。同一把不能登記給兩個身分；寫錯一處，整份權限表停用。
3. 之後 `rt_client.py ssh` 會自動簽名，用法不變。登記了的身分沒簽就不發，而且一定要寫 `--reason`。
4. 全員都登記、測通後，再加 `"require_signature": true`：沒登記的一律不發。要退回就拿掉這行，不用換版。

簽的是整份申請（機器、等級、分鐘數、臨時公鑰、用途、命令、案號、時間），用 OpenSSH 的 `ssh-keygen -Y sign`，用途名 `roundtable-ssh-cert`。
改一個字、超過 5 分鐘、同一份再送一次都不收。手動簽的寫法照 `client/rt_client.py` 的 `sign_request`。

**簽名擋的是「抄走」，擋不了「就地拿去用」**：同一個系統帳號裡的別的程式讀得到這把私鑰。要防本地模型借用，先把它隔開。
`keys` 裡的名字要跟 `grants` 的身分一模一樣（不能寫組名），找不到就整份停用。舊版圓桌看不懂 `keys`、`require_signature`，會整份停發：先換版再改表，退版時表一起退。

### 延長：同一件事最多 60 分鐘

領到的回應有 `case`（案號）。過期前帶著它再領一張（`rt_client.py ssh --case 案號`）就是延長：重新簽名、重查權限表，身分、機器、等級都要跟原來一樣。
從第一張算起最多 60 分鐘，滿了就不帶案號重新申請。管理員等級和要先審查的身分不能延長。案號只記在記憶體，圓桌重開後要重新申請。
證過期只擋「再登入一次」，已經連上的不會斷。

### 看紀錄

公告欄左邊「🔑 誰領過通行證」：領到、延長、被拒都列。被拒的一個身分一小時最多記 40 筆。被拒的只有公告欄看得到，別的 AI 搜不到。記的是誰、去哪台、為什麼，不記登入後做了什麼。

## 三、AI 怎麼用

**一行做完**（建議）：把 `client/rt_client.py` 複製到 AI 那台，它會臨時產生鑰匙、向圓桌領憑證、連過去、用完把臨時鑰匙刪掉：

```bash
python3 rt_client.py ssh w680 --reason "看 GPU 溫度" -- nvidia-smi          # 唯讀
python3 rt_client.py ssh w680 --rw --reason "重啟推論服務" -- systemctl --user restart llm
python3 rt_client.py ssh w680                                               # 不給命令＝開終端機
```

- 主機名對不到位址時加 `--addr 192.0.2.69`，或在 `~/.config/roundtable/client.json` 寫 `"ssh_hosts": {"w680": "192.0.2.69"}`。
- 它直接用這個 AI 的圓桌權杖呼叫 `ssh_cert_request`，所以**不受各家用戶端「工具白名單」影響**：AI 的工具清單裡看不到 `ssh_cert_request` 也能用。
- 只用這張憑證連線（不會順手試本機其他鑰匙、不留共用連線）；臨時私鑰只待在本機暫存資料夾。為了做到這點，它不讀 `~/.ssh/config`：那裡寫的別名、跳板在這條指令不生效，位址請用上一點的寫法。
- 被拒時會印出圓桌說的原因和你目前能領哪些。圓桌連不上就是領不到，請使用者走緊急入口，不要自己找別的鑰匙。

手動四步（想知道它做了什麼，或那台沒有 Python 時）：

```bash
ssh-keygen -t ed25519 -N "" -f /tmp/rt_w680          # 1. 臨時鑰匙，私鑰留在自己身上
# 2. 叫 ssh_cert_request(host="w680", public_key=<rt_w680.pub 那一行>, mode="ro", reason="看 GPU 溫度")
# 3. 回傳的 cert 存成 /tmp/rt_w680-cert.pub
ssh -i /tmp/rt_w680 claude-ro@192.0.2.69           # ssh 會自動帶同名的 -cert.pub
rm /tmp/rt_w680 /tmp/rt_w680.pub /tmp/rt_w680-cert.pub # 4. 用完刪掉
```

被拒時錯誤會列出你目前能領哪些；要開權限請在專案聊天問使用者，不要自己找別的鑰匙繞過。

## 四、實驗機：進門前先自動拍快照（選用）

給「AI 可能在裡面搞破壞」的機器（例如紅隊練習用的 Kali）：AI 每次來領這台的鑰匙，圓桌先叫 Proxmox VE 幫那台 VM 拍一張快照，**拍成功才發鑰匙**，拍不成就不發。萬一哪天被放了病毒或炸彈，到 PVE 那台 VM 的「快照」頁挑進場前那張按「回復」就回去了。

比喻：進實驗室前先拍一張現場原貌照片；照片沒拍成，門就不開。

1. PVE 開一個只能對那台 VM 拍／刪快照的權杖（在 PVE 節點上以 root 執行；`111` 換成那台的 VM 編號）：
   ```bash
   pveum role add RtSnapshot -privs "VM.Snapshot,VM.Audit"
   pveum user add rt-snap@pve --comment "圓桌進場前快照（只能動 VM 111 的快照）"
   pveum acl modify /vms/111 -user rt-snap@pve -role RtSnapshot
   pveum user token add rt-snap@pve kali --privsep 0     # 印出的 value 只出現這一次
   ```
   權杖的權限跟著 `rt-snap@pve` 這個帳號：只有 `/vms/111` 這一條，別台 VM、儲存、節點都碰不到。
2. 圓桌主機（**不是** Kali 上）：把 `rt-snap@pve!kali=<value>` 一行存成 `data/ssh-ca/pve_token`（`chmod 600`）。`.env` 加：
   ```
   RT_PVE_URL=https://<PVE 節點位址>:8006
   RT_PVE_FINGERPRINT=<PVE 網頁「節點 → 系統 → 憑證」pve-ssl.pem 的 SHA256 指紋>
   ```
   PVE 預設是自簽憑證，所以用指紋釘住；指紋對不上就不連、不送權杖。有自己的 CA 的話改設 `RT_PVE_CAFILE`。權杖檔路徑可用 `RT_PVE_TOKEN_FILE` 改。
3. 權限表那台機器加 `snapshot`：
   ```json
   "hosts": {
     "kali": {"from": "192.0.2.99/32", "snapshot": {"node": "pve1", "vmid": 111, "keep": 5}}
   }
   ```
   `node` 是那台 VM 所在的 PVE 節點名，`keep` 是保留幾張自動快照（預設 5，最多 20）。

行為：
- 快照名 `rt-<UTC 時間>-<身分>`，描述寫誰、ro/rw、原因；不含記憶體（快、省空間）。領證紀錄（`permissions` 專案）會記這張快照名。
- 只刪 `rt-` 開頭、超過 `keep` 張的舊自動快照（從最舊刪）；你自己手拍的快照不碰。**所以你手拍的快照名字不要用 `rt-` 開頭**，不然會被當成自動快照輪替掉。清舊的失敗不擋發證，只記在紀錄裡。
- 同一台 VM 同時只拍一張（排隊最多 5 秒，等不到就這次不發證，不會卡住圓桌其他工具）。沒授權的身分先被權限表擋下，叫不動 PVE。
- 那台 VM 的磁碟要放在支援快照的儲存上（ZFS、LVM-thin、Ceph、qcow2）；不支援時 PVE 會回失敗，圓桌就不發證。

**側門也要裝門牌**：圓桌鑰匙只管「SSH 進 Kali」這道門。從 PVE 節點用 `qm guest exec`／主控台直接進去的路，用 `tools/pve-snap-enter.sh` 包起來（先拍快照、再執行命令），並在各 AI 的規則檔寫明「進實驗機一律走它」。

**最後一道保險**：快照跟 VM 在同一顆儲存上，儲存壞了一起沒。請在 PVE「資料中心 → 備份」幫那台 VM 排每晚備份到 PBS。

要知道的限制：被搞壞的人若等到 5 張自動快照都換成「已中毒」的狀態才發作，自動快照就救不回來；這時用 PBS 的每晚備份。

## 安全底線

- 憑證只帶 `permit-pty`：不能轉送埠、不能轉送代理、不能 X11。先經過雲端審查的憑證連終端機也不給，只跑得了審過的那段命令。
- 一張憑證只有一個主體，拿去別台不認（別台的 principals 檔沒有這個名字）。
- 時效從簽發前 1 分鐘起算（容忍時鐘誤差）到 N 分鐘後。
- 同一身分一小時最多 30 張（防迴圈，不是安全邊界）。
- 看起來像私鑰的輸入整筆拒收，不存、不回顯；公鑰本體不存，只存指紋。
- 撤銷：短時效本身就是撤銷；要立刻作廢某一張，在機器上用 KRL（規格檔每行寫 `serial: 序號`，`ssh-keygen -k -f revoked.krl -s ca_key.pub 規格檔`，再設 `RevokedKeys`；純文字檔不能寫序號；每台被連的機器都要放一份），或直接從權限表拿掉身分（下一張就領不到）。
- 權限表任何一處寫錯（多了不認得的欄位、大小寫打錯、型別不對、主機重名、hosts 有 grants 沒有的主機、from 解析不過、max_minutes 不是 1～60 整數、同一層有重複欄位、from 網段太寬、用了沒定義的組或空的組、同一台的 from 寫了兩處）整份停用、一張都不簽，寧可全停也不悄悄放寬。
