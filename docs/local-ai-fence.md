# 本地模型的圍欄（`tools/local-ai-fence.sh`，選用）

本地模型和其他 AI 住在同一個系統帳號時，它讀得到別人的圓桌權杖、SSH 鑰匙，也能用免密碼 sudo。
這支把它關進一層圍欄：**別人的抽屜鎖起來，其餘照用**。不管它聊什麼、寫什麼，也不用另開系統帳號。

圍欄裡：
- 家目錄預設是空的，只看得到名單上的資料夾；`~/.ssh`、`~/.claude*`、`~/.codex`、`~/.config/gh`、Orca 的資料都看不到。
- 看不到別人的程序和環境變數；docker、lxd、systemd 的控制口也看不到；sudo 升不了權。
- 名單上的資料夾照常讀寫，網路照常。專案的 `.git/hooks`、`.git/config` 是唯讀，不能埋東西等別的 AI 去執行。
- 圍欄起不來就不跑，不會改成沒有圍欄照跑。

## 裝（以 OpenCode 為例）

1. `sudo apt install bubblewrap`。Ubuntu 24.04 預設不讓它開圍欄，放一個檔 `/etc/apparmor.d/bwrap` 後 `sudo systemctl reload apparmor`：
   ```
   abi <abi/4.0>,
   include <tunables/global>
   profile bwrap /usr/bin/bwrap flags=(unconfined) {
     userns,
     include if exists <local/bwrap>
   }
   ```
   已有同名檔或 `bwrap-userns-restrict` 就先看內容，不要蓋掉。
2. 名單 `~/.config/local-ai-fence.conf`（一行一項，見腳本開頭）：
   ```
   ro ~/.opencode
   ro ~/.config/opencode
   ro ~/.agents/skills
   rw ~/.local/share/opencode
   rw ~/.local/state/opencode
   rw ~/.cache/opencode
   rw ~/work/playground
   ```
3. `local-ai-fence.sh check`，每一行都要是「正確」。
4. 把 PATH 上的 `opencode` 換成替身（原本是連結就先記下它指到哪）：
   ```
   #!/bin/sh
   exec /opt/local-ai-fence.sh run /home/agent/.opencode/bin/opencode "$@"
   ```
   腳本本身放在本地模型改不到的地方（例如 `/opt`，root 擁有）。

退回：把 `opencode` 換回原本的連結就恢復原狀。系統設定那個檔留著無妨；要拿掉就 `sudo apparmor_parser -R /etc/apparmor.d/bwrap && sudo rm /etc/apparmor.d/bwrap`。

## 要知道的限制

- 圍的是**程式**：同一支 `opencode` 開的每個模型都在圍欄裡。
- 名單上的東西它全看得到，例如 `opencode.json` 裡的模型鑰匙。別把別人的鑰匙寫在裡面。
- 網路沒擋：區網裡不用登入的服務它還是連得到；它自己學到的密碼也管不到。
- 它可以開口請別的 AI 幫忙，對方自己判斷。
- 可寫的資料夾裡，它改過的程式若由圍欄外的人執行，就等於替它跑腿；專案裡的腳本照平常看過 diff 再跑。
