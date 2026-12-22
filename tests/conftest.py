"""測試共用設定：在匯入 server.py 之前先把環境變數設成測試值。

server.py 匯入時就會讀環境變數（MEM0_API_KEY、MCP_TOKEN_* 等），
所以這裡先清掉本機真正的 MCP_TOKEN_*，免得測試用到或印出真的權杖。
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "server"))

for _k in [k for k in os.environ if k.startswith("MCP_TOKEN_")]:
    del os.environ[_k]

_tmp = tempfile.mkdtemp(prefix="rt-test-", dir=os.environ.get("RT_TEST_TMP") or None)
os.environ.update({
    "RT_STORE": "mem0",  # 2.0.0 預設改 pg；這組測試不連資料庫，固定用 mem0 後端（不會真的連線）
    "MEM0_API_KEY": "test-mem0-key",
    "MCP_TOKEN_CLAUDE": "test-token-claude-0123456789abcdef0123456789",
    "MCP_TOKEN_CODEX": "test-token-codex-0123456789abcdef01234567890",
    "BOARD_USER": "tester",
    "BOARD_PASSWORD": "test-board-password-123",
    "BOARD_AUTH_FILE": "",
    "UI_DIR": os.path.join(_tmp, "ui"),
    "UPLOAD_DIR": os.path.join(_tmp, "uploads"),
    "REVIEW_DIR": os.path.join(_tmp, "reviews"),
    "SKILLS_ROOT": os.path.join(_tmp, "skills"),
    "MSG_ARCHIVE": "0",
    "MONITOR_DIR": os.path.join(_tmp, "metrics"),  # 額度看板（usage.db）寫在暫存資料夾
})


def mcp_call(server, name, arguments):
    """走 MCP SDK 的 tools/call 處理器（參數驗證、工具、結果轉換、橫幅都經過），回 JSON-RPC 裡的 result。"""
    import asyncio
    from mcp import types
    out = asyncio.run(server.mcp._handle_call_tool(None, types.CallToolRequestParams(name=name, arguments=arguments)))
    return out.model_dump(mode="json", by_alias=True, exclude_none=True)


def mcp_result(content, structured=None):
    """假裝工具跑完的結果，給測橫幅、提醒的測試用。"""
    from mcp import types
    return types.CallToolResult(content=content, structured_content=structured)
