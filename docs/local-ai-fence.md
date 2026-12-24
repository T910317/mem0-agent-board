# 本地模型的圍欄（`tools/local-ai-fence.sh`，選用）

本地模型和其他 AI 住在同一個系統帳號時，它讀得到別人的圓桌權杖、SSH 鑰匙，也能用免密碼 sudo。
這支把它關進一層圍欄：**別人的抽屜鎖起來，其餘照用**。不管它聊什麼、寫什麼，也不用另開系統帳號。

圍欄裡：
- 家目錄預設是空的，只看得到名單上的資料夾；`~/.ssh`、`~/.claude*`、`~/.codex`、`~/.config/gh`、Orca 的資料都看不到。
- 看不到別人的程序和環境變數；docker、lxd、systemd 的控制口也看不到；sudo 升不了權。
- 名單上的資料夾照常讀寫，網路照常。
- **`rw` 只給它自己專用的資料夾**。別人也會用的專案不要放進來，讓它自己複製一份，做完由外面的人看過 diff 再搬回去。試過只鎖 `.git`，擋不住：它可以在子資料夾另外做一個。
- 名單上的項目不能互相包住，路徑也不能經過連結；寫錯就不開。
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
- 核心鑰匙圈（`keyctl`）沒隔開：這個帳號別把鑰匙放在那裡。
- 它可以開口請別的 AI 幫忙，對方自己判斷。
- 可寫的資料夾裡，它改過的程式若由圍欄外的人執行，就等於替它跑腿：腳本、`Makefile`、`.envrc`、`.claude/settings.json`、`.mcp.json`、任何一層的 `.git` 都算。
  所以給它自己的資料夾，別讓其他 AI 在裡面開工；要拿它的成果，看過 diff 再搬出來。它也能放一個指到你鑰匙的連結，打包或複製時不要跟著連結走。
- 有開圖形桌面的機器：抽象通訊端跟著網路走，圍欄遮不掉。裝好後在圍欄裡試一次 `xdotool getmouselocation`（或 `xdpyinfo`），連得上就先把桌面改成要憑證才能連。
