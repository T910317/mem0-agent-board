#!/usr/bin/env python3
"""更新 server/prices.json 的 litellm 段：從 LiteLLM 公開價目表補「官方段沒列到」的模型 API 價格。

  python3 tools/update_prices.py                 下載 LiteLLM 價目表、改寫 server/prices.json 的 litellm 段
  python3 tools/update_prices.py --from 檔案.json  用已下載的檔案（離線）

official 段是人工照各家官方價目表填的，這支不會動；額度頁與 usage_invoice 先查 official，查不到才用 litellm。
單位一律換成「美元／每百萬 token」：in 輸入、out 輸出、cr 快取讀取、cw 快取寫入。
只收對話類模型（mode 是 chat 或 responses）、輸入輸出都有價格的；去掉雲端區域前綴（us.、eu.…）和 bedrock/azure 這類轉售通道，
gemini/、xai/、deepseek/ 這類「官方 API」前綴會拿掉前綴存成模型名。
"""
import argparse
import datetime as dt
import json
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "server" / "prices.json"
SRC = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
KEEP_PREFIX = ("gemini/", "vertex_ai/", "xai/", "deepseek/", "mistral/", "moonshot/", "zai/", "minimax/", "dashscope/")
NAME = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,79}$")


def per_m(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return round(x * 1e6, 6) if x == x and 0 <= x < 1 else None


def trim(raw: dict) -> dict:
    out = {}
    for key, v in sorted(raw.items()):
        if not isinstance(v, dict) or v.get("mode") not in ("chat", "responses"):
            continue
        name = key.lower()
        for pre in KEEP_PREFIX:
            if name.startswith(pre):
                name = name[len(pre):]
                break
        # 去掉區域前綴（us.、us-gov.）和 Bedrock 廠商前綴（anthropic.、ai21.）：第一個點前面那段沒有連字號（us-gov 除外）
        # 才算前綴；gpt-5.4、glm-4.6 這種點在版號裡的照留
        if "/" in name or not NAME.match(name) or name.startswith("ft:") or re.match(r"^([a-z][a-z0-9]*|us-gov)\.[a-z]", name):
            continue
        pin, pout = per_m(v.get("input_cost_per_token")), per_m(v.get("output_cost_per_token"))
        if pin is None or pout is None or (pin == 0 and pout == 0):
            continue
        p = {"in": pin, "out": pout}
        cr, cw = per_m(v.get("cache_read_input_token_cost")), per_m(v.get("cache_creation_input_token_cost"))
        if cr is not None:
            p["cr"] = cr
        if cw is not None:
            p["cw"] = cw
        out.setdefault(name, p)  # 同名（例如去前綴後撞名）留第一個
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="更新 prices.json 的 litellm 段")
    ap.add_argument("--from", dest="src", default=None)
    a = ap.parse_args()
    if a.src:
        raw = json.loads(Path(a.src).read_text(encoding="utf-8"))
    else:
        with urllib.request.urlopen(SRC, timeout=60) as r:
            raw = json.loads(r.read(64 << 20).decode("utf-8"))
    cur = json.loads(OUT.read_text(encoding="utf-8"))
    p = trim(raw)
    if len(p) < 50:
        print(f"只整理出 {len(p)} 個模型，看起來價目表格式變了，不寫檔", file=sys.stderr)
        return 1
    cur["litellm"] = {"date": dt.date.today().isoformat(), "src": SRC, "p": p}
    OUT.write_text(json.dumps(cur, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{OUT.relative_to(ROOT)}：litellm 段 {len(p)} 個模型；official 段 {len(cur['official']['p'])} 個不動")
    return 0


if __name__ == "__main__":
    sys.exit(main())
