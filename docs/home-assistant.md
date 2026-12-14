# 接 Home Assistant：監控數字與警報

公告欄有防嵌入設定（CSP `frame-ancestors 'self'`、登入 cookie `SameSite=strict`），HA 不能直接用 iframe 把監控頁嵌進去。
改成讓 HA **自己來拿數字**（加上白話警報，裡面會出現節點名稱）：圓桌開一個唯讀端點 `GET /ha/state`，HA 用 RESTful 感測器每分鐘讀一次，要不要推手機通知交給 HA 的自動化決定。

## 1. 圓桌這邊：設一把 HA 專用鑰匙

在 `.env` 加一行，然後重開服務：

```
RT_HA_TOKEN=換成一串夠長的亂碼（例如 openssl rand -hex 32 的輸出）
```

- 這把鑰匙**只能**讀 `/ha/state`，不能用 MCP 工具、不能讀記憶；AI 的 MCP 權杖反過來也讀不了 `/ha/state`。
- 沒設 `RT_HA_TOKEN` 時 `/ha/state` 直接回 404，就像不存在。

## 2. HA 這邊：`configuration.yaml`

```yaml
rest:
  - resource: http://圓桌的位址:8890/ha/state
    headers:
      Authorization: !secret roundtable_ha_bearer   # secrets.yaml 裡寫  roundtable_ha_bearer: "Bearer 你的RT_HA_TOKEN"
    scan_interval: 60
    sensor:
      - name: 圓桌 搜尋中位數
        value_template: "{{ value_json.search_p50_ms }}"
        unit_of_measurement: ms
        state_class: measurement
      - name: 圓桌 搜尋最慢5%
        value_template: "{{ value_json.search_p95_ms }}"
        unit_of_measurement: ms
        state_class: measurement
      - name: 圓桌 警報數
        value_template: "{{ value_json.alerts_count }}"
        state_class: measurement
      - name: 圓桌 警報
        value_template: "{{ value_json.alert_text }}"
      - name: 圓桌 不通的節點
        value_template: "{{ value_json.nodes_down }}"
      - name: 圓桌 重排序保險絲
        value_template: "{{ value_json.rerank_state }}"
      - name: 圓桌 考題第1名命中率
        value_template: "{{ (value_json.eval_hit1 or 0) * 100 }}"
        unit_of_measurement: "%"

automation:
  - alias: 圓桌有紅色警報就推手機
    trigger:
      - platform: template
        value_template: "{{ (states('sensor.yuan_zhuo_bu_tong_de_jie_dian') | int(0)) > 0 }}"
        for: "00:03:00"
    action:
      - service: notify.notify
        data:
          title: 圓桌有東西不通
          message: "{{ states('sensor.yuan_zhuo_jing_bao') }}"
```

感測器的實際 entity id 以 HA 建好後顯示的為準（中文名稱會被轉成拼音或流水號）。

## `/ha/state` 回什麼

| 欄位 | 意思 |
| --- | --- |
| `search_p50_ms`／`search_p95_ms` | 近 24 小時 `memory_search` 通常要多久／最慢那 5% |
| `tool_p50_ms`／`tool_p95_ms` | 所有工具 |
| `emb_p50_ms`、`emb_primary_share` | 向量服務速度、主節點接住比例 |
| `calls_24h`、`poll_24h` | 人用次數、自動查詢次數 |
| `errors_tool_24h`、`errors_mcp_24h` | 錯誤次數 |
| `eval_hit1`、`eval_hit5` | 最近一次每晚考題 |
| `nodes_total`、`nodes_down`、`nodes_unknown` | 節點數、不通、沒回報 |
| `rerank_state`、`rerank_trips` | 重排序保險絲：`off` 沒開、`closed` 正常、`open` 跳脫中；開機後跳脫幾次 |
| `alerts_count`、`alerts_crit`、`alert_text`、`alerts` | 警報（跟監控頁「警報」那段同一份）；`alert_text` 截在 250 字內，HA 狀態最多 255 字 |

## 警報門檻（圓桌的環境變數，都有預設）

| 變數 | 預設 | 意思 |
| --- | --- | --- |
| `MONITOR_ALERT_SEARCH_P50_MS` | 1500 | 搜尋中位數超過就警告 |
| `MONITOR_ALERT_SEARCH_P95_MS` | 5000 | 搜尋最慢 5% 超過就警告 |
| `MONITOR_ALERT_TOOL_ERR` | 20 | 24 小時工具錯誤次數 |
| `MONITOR_ALERT_MCP_ERR` | 20 | 24 小時連線錯誤次數 |
| `MONITOR_ALERT_HIT1` | 0.75 | 每晚考題第 1 名命中率低於 |
| `MONITOR_ALERT_PRIMARY` | 0.9 | 向量服務主節點接住比例低於（24 小時至少 50 次才算） |
| `MONITOR_ALERT_EVAL_DAYS` | 2 | 每晚考題幾天沒考完 |

## 重排序保險絲

| 變數 | 預設 | 意思 |
| --- | --- | --- |
| `MEM0_RERANK_TRIP` | 3 | 連續幾次失敗（或太慢）就跳脫 |
| `MEM0_RERANK_COOLDOWN` | 60 | 跳脫後幾秒內直接用混合排序、不打重排序 |
| `MEM0_RERANK_SLOW_MS` | 2500 | 成功但比這還慢也算一次（結果照用）；`0`＝慢不算 |

跳脫時伺服器記一行 `[搜尋排序] 保險絲跳脫…`；冷卻到期放一次試探，通了就恢復。
