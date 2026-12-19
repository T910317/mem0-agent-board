# DGX Spark 頁（機器狀態）

公告欄導覽列的「DGX Spark」（`/board/spark`）一台一張卡：GPU 溫度／使用率／功耗、共用記憶體、CPU、
每顆 SSD 的剩餘空間、健康、壽命，模型服務活著沒，加最近 3 小時的溫度與功耗小折線。最上面一句話說要不要擔心。

## 怎麼運作

各機器用 systemd timer 每分鐘跑 `tools/hoststat/report.py`（只讀、只用 Python 標準函式庫），
把狀態推到圓桌 `POST /hoststat/report`。圓桌不用拿 SSH 鑰匙去敲門；某台超過 3 分鐘（`RT_HOSTSTAT_STALE` 秒）
沒寄來，卡片就變紅。收到的資料只留白名單欄位，存在 `MONITOR_DIR/hoststat.json`。

## 圓桌主機（.env）

```
RT_HOSTSTAT_TOKEN=<openssl rand -hex 24 產生；只能寫機器狀態>
RT_HOSTSTAT_IPS=192.168.100.237,192.168.100.197   # 選填：只收這些來源位址
```
沒設 `RT_HOSTSTAT_TOKEN`＝功能關著（收件口 404，頁面寫「沒啟用」）。

## 每台機器（root）

```
sudo apt install -y smartmontools          # 讀 SSD 健康與壽命；沒裝也能跑，只是那格寫「讀不到」
sudo install -d -m 755 /opt/rt-hoststat
sudo install -m 644 tools/hoststat/report.py /opt/rt-hoststat/report.py
sudo install -m 644 tools/hoststat/rt-hoststat.service tools/hoststat/rt-hoststat.timer /etc/systemd/system/
sudo install -m 600 tools/hoststat/rt-hoststat.env.example /etc/rt-hoststat.env   # 改 HOST_KEY、HOST_ROLE、DISKS、SERVICE_*
echo '<同一把 RT_HOSTSTAT_TOKEN>' | sudo tee /etc/rt-hoststat.token >/dev/null && sudo chmod 600 /etc/rt-hoststat.token
sudo env $(sudo cat /etc/rt-hoststat.env | xargs) python3 -I /opt/rt-hoststat/report.py --dry-run   # 先看會送什麼
sudo systemctl daemon-reload && sudo systemctl enable --now rt-hoststat.timer
```
- 跑在低優先（Nice 15、IO idle），不碰模型服務；看服務只打 `SERVICE_URL`（`/v1/models`），401 也算活著，不帶金鑰。
- 只看服務的那台（TP2 主節點）才設 `SERVICE_URL`；隊友那台留空。
- 外接 USB SSD 有的盒子不讓讀健康資料，頁面會寫「外接盒不讓讀健康資料」，剩餘空間照樣有。
- 拆掉：`systemctl disable --now rt-hoststat.timer`，刪 `/opt/rt-hoststat`、`/etc/rt-hoststat.*`、兩個 unit 檔。

## 家裡網域（NPM）

想直接開 `https://dgx.h.<家裡網域>/`：在 Nginx Proxy Manager 新增 Proxy Host 指到圓桌（例：`192.168.100.93:8890`），
Advanced 加 `location = / { return 302 /board/spark; }`。只在家內網與 Site Magic 可達，不要開到公網。
第一次開會要登入公告欄（cookie 跟網域走，換網域要再登一次）。
