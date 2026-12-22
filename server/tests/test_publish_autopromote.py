"""離線測試：tools/publish_preview.py 放完預覽直接上正式版（12/21 廢掉手動採用），伺服器的回滾清單讀得懂它留的備份。
用法：python test_publish_autopromote.py <server.py 所在目錄>"""
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types

SRC = sys.argv[1]


class _Any:
    def __init__(self, *a, **k): pass
    def __call__(self, *a, **k):
        if len(a) == 1 and callable(a[0]) and not k:
            return a[0]
        return _Any()
    def __getattr__(self, name): return _Any()


def _stubmod(name, **attrs):
    m = types.ModuleType(name)
    m.__getattr__ = lambda n: _Any()
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m


class FastMCP:
    def __init__(self, *a, **k): pass
    def tool(self, *a, **k): return lambda f: f
    def __getattr__(self, n): return _Any()


for n in ["httpx", "starlette", "starlette.concurrency", "starlette.requests", "starlette.responses",
          "mcp", "mcp.server", "mcp.server.transport_security"]:
    _stubmod(n)
_stubmod("mcp.server.mcpserver", MCPServer=FastMCP, Image=_Any)
_stubmod("mcp.server.mcpserver.exceptions", ToolError=type("ToolError", (Exception,), {}))
_stubmod("mcp.shared.exceptions", MCPError=type("MCPError", (Exception,), {}))
_stubmod("experience_store", register=lambda *a, **k: None)
for k in [k for k in os.environ if k.startswith("MCP_TOKEN_")]:
    del os.environ[k]
DATA = tempfile.mkdtemp(prefix="pubauto-")
ROOT = os.path.join(DATA, "ui")
os.environ.update({"RT_STORE": "mem0", "MEM0_API_KEY": "fake", "MEM0_URL": "http://fake", "MCP_ALIASES": "claude,claude-laptop", "PERSONA_OWNERS": "hermes-gamma:gamma;claude:alpha", "PERSONA_NAMES": "alpha,beta,gamma", "MCP_TOKEN_CLAUDE_LAPTOP": "t1", "UI_DIR": ROOT})
sys.path.insert(0, SRC)
spec = importlib.util.spec_from_file_location("srv", os.path.join(SRC, "server.py"))
S = importlib.util.module_from_spec(spec)
spec.loader.exec_module(S)

FAILS = []
REPO = os.path.dirname(os.path.abspath(SRC))
TOOL = os.path.join(REPO, "tools", "publish_preview.py")
PAGES = ("board.html", "memory.html", "versions.html", "monitor.html", "usage.html")


def check(name, ok):
    print(("通過 " if ok else "失敗 ") + name)
    if not ok:
        FAILS.append(name)


def run(*args):
    env = dict(os.environ, MEM0_MCP_ROOT=DATA, TZ_OFFSET_HOURS="8")
    return subprocess.run([sys.executable, TOOL, "--by", "claude", *args], capture_output=True, text=True,
                          encoding="utf-8", env=env)


def stable_rev():
    return S._ui_stable_rev(S._ui_snapshot("stable"))


def preview_rev():
    return S._ui_stable_rev(S._ui_snapshot("preview"))


os.makedirs(os.path.join(ROOT, "preview"))
for n in PAGES:
    shutil.copy(os.path.join(REPO, "ui", n), os.path.join(ROOT, "preview", n))
base = preview_rev()

p = run("--preview-only", "--note", "只放預覽")
check("--preview-only 只放預覽", p.returncode == 0 and preview_rev() == base + 1 and stable_rev() is None)
check("只放預覽時公告欄照舊可以按採用", S._ui_state()["can_promote"] is True)

p = run("--promote-only")
check("--promote-only 把待採用的預覽換上正式版", p.returncode == 0 and stable_rev() == base + 1, )
check("換完預覽跟正式版一樣（不再跳待採用）", S._ui_state()["current"] is True)
check("--promote-only 再跑一次說不用換", run("--promote-only").stdout.count("不用換") == 1)

p = run("--note", "修一個錯")
check("預設放完就上正式版", p.returncode == 0 and stable_rev() == base + 2 == preview_rev())
st = S._ui_state()
check("伺服器回滾清單看得到上一版", [x["rev"] for x in st["rollback_to"]][:1] == [base + 1])
check("沒有留下交易紀錄檔", not os.path.exists(os.path.join(ROOT, "stable", "ui.transaction.json")))

S._ui_rollback()
check("使用者按回滾照樣退得回去", stable_rev() == base + 1)
p = run("--note", "再修一個")
check("回滾後下一版照樣自動上", p.returncode == 0 and stable_rev() == base + 3)

with open(os.path.join(ROOT, "preview", "board.html"), "ab") as f:
    f.write(b"<!-- hand edit -->")
p = run("--promote-only")
check("預覽被直接改過就不上正式版", p.returncode != 0 and stable_rev() == base + 3)
check("--promote-only 不能夾帶放預覽的選項", run("--promote-only", "--note", "x").returncode != 0)

for i in range(25):
    S._ui_bak_meta.clear()
    r = run("--note", "第 %d 次" % i)
    if r.returncode:
        print(r.stdout, r.stderr)
        break
check("備份最多留 20 份", len([n for n in os.listdir(os.path.join(ROOT, "stable")) if n.startswith("ui.bak-")]) == 20)

# 換上公開版附的五頁（docs/operations.md 的升級步驟）：版號接著附的那版往上，共用程式一起換
fresh = os.path.join(DATA, "ship")
shutil.copytree(os.path.join(REPO, "ui"), fresh)
bp = os.path.join(fresh, "board.html")
txt = open(bp, encoding="utf-8").read()
open(bp, "w", encoding="utf-8").write(re.sub(r'(<meta name="board-version" content=")[^"]+', r"\g<1>9.8.7", txt, count=1))
with open(os.path.join(ROOT, "page-runtime.js"), "w") as f:
    f.write("// 舊的")
p = run("--board", bp, "--note", "換成新版附的網頁")
check("換上附的新網頁：版號從附的那版往上加", p.returncode == 0 and "→ v9.8.8" in p.stdout)
check("page-runtime.js 一起換成這一版的",
      open(os.path.join(ROOT, "page-runtime.js"), "rb").read() == open(os.path.join(REPO, "ui", "page-runtime.js"), "rb").read())

print("全部通過" if not FAILS else "有 %d 項失敗" % len(FAILS))
sys.exit(1 if FAILS else 0)
