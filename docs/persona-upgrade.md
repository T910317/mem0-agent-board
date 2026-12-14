# 設定人格備份的寫入者

更新前，先把舊的 `PERSONA_WRITERS` 逐一對應到可以編輯的人格。舊清單沒有記載誰負責哪個人格，系統不會自動替你分配。

```dotenv
PERSONA_NAMES=alpha,beta,gamma
PERSONA_OWNERS=writer-a:alpha,beta;writer-b:gamma
```

這個例子中，writer-a 可以更新 alpha 和 beta，writer-b 可以更新 gamma。名稱忽略大小寫。既有 `MCP_ALIASES` 群組中的新舊名共用同一組授權。請先核對別名。

- 只保留舊清單、空白、對照格式有誤、列出未定義的人格或指定 default 時，全部人格寫入停用。其他功能和現有備份仍可使用。
- 儲存設定後，在測試環境重新載入服務。用測試人格確認各自可以寫入並讀回，再確認寫入其他人格會收到拒絕。啟動訊息會指出需要遷移或修正設定。
- 這項變更只限制 `persona_put`，保留 `persona_get` 原有讀取及 default 筆記的行為。若先停止寫入，將 `PERSONA_OWNERS` 留空即可。
