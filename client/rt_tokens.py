#!/usr/bin/env python3
"""把本地框架、實驗用掉的 token 丟進圓桌統計（累加）。只用 Python 標準函式庫。

像家裡的 NAS：LM Studio、Mac mini、Max 上任何能說出「這次用了多少 token」的東西，跑完一次就丟一筆，
圓桌加進今天和這個小時的統計，額度頁與 AI 的 usage_overview 都看得到。

命令列：
  python3 rt_tokens.py lmstudio-mini --input 1200 --output 300 [--cache 0] [--requests 1] [--model qwen3-32b] [--name "LM Studio (Mini)"]
  python3 rt_tokens.py lmstudio-mini --openai-usage '{"prompt_tokens": 1200, "completion_tokens": 300}'
  some-cmd | python3 rt_tokens.py lmstudio-mini --openai-usage -        （從標準輸入讀 OpenAI 相容 API 的整個回應或 usage）

在 Python 裡：
  from rt_tokens import add, add_openai_usage
  add("mlx-max", input_tokens=1200, output_tokens=300, model="llama-4")
  add_openai_usage("lmstudio-mini", resp_json)       # OpenAI／LM Studio 回應（dict）或其中的 usage

連線設定同 rt_client.py（RT_URL／RT_TOKEN，或 ~/.config/roundtable/client.json）。
丟失敗只印一行到 stderr、回 None，不會讓你的實驗掛掉。
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rt_client  # noqa: E402


def from_openai_usage(obj) -> dict:
    """OpenAI 相容的 usage（或含 usage 的整個回應）→ input／output／cache_read。
    prompt_tokens 已經包含快取命中的部分，所以 input 要扣掉 cached_tokens，三個加起來才不會重算。"""
    if not isinstance(obj, dict):
        raise ValueError("不是物件")
    u = obj.get("usage", obj)
    if not isinstance(u, dict) or not any(k in u for k in ("prompt_tokens", "completion_tokens", "input_tokens", "output_tokens")):
        raise ValueError("找不到 token 欄位")
    prompt = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
    out = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
    det = u.get("prompt_tokens_details") or u.get("input_tokens_details") or {}
    cached = int((det.get("cached_tokens") if isinstance(det, dict) else 0) or 0)
    cached = min(max(cached, 0), prompt)
    return {"input_tokens": prompt - cached, "output_tokens": out, "cache_read": cached}


def add(provider: str, input_tokens: int = 0, output_tokens: int = 0, cache_read: int = 0, requests: int = 1,
        model: str = "", name: str = "", timeout: float = 10):
    try:
        ep = rt_client.endpoint()
        if not ep[1]:
            print("rt_tokens：找不到圓桌權杖（設 RT_TOKEN）", file=sys.stderr)
            return None
        args = {"provider": provider, "input_tokens": int(input_tokens or 0), "output_tokens": int(output_tokens or 0),
                "cache_read": int(cache_read or 0), "requests": int(requests or 0), "model": str(model or ""), "name": str(name or "")}
        res = rt_client.call(ep, "usage_tokens_add", args, timeout=timeout)
    except Exception as e:  # noqa: BLE001  統計失敗不能拖垮實驗
        print(f"rt_tokens：送圓桌失敗（{type(e).__name__}）", file=sys.stderr)
        return None
    r = res[0] if res else None
    if r and r.get("error"):
        print(f"rt_tokens：{r['error']}", file=sys.stderr)
        return None
    return r


def add_openai_usage(provider: str, obj, model: str = "", name: str = "", requests: int = 1):
    if not model and isinstance(obj, dict) and isinstance(obj.get("model"), str):
        model = obj["model"]
    try:
        counts = from_openai_usage(obj)
    except (TypeError, ValueError):
        print("rt_tokens：usage 格式看不懂，這筆不記", file=sys.stderr)
        return None
    return add(provider, requests=requests, model=model, name=name, **counts)


def main() -> int:
    ap = argparse.ArgumentParser(description="把 token 用量丟進圓桌統計（累加）")
    ap.add_argument("provider")
    ap.add_argument("--input", type=int, default=0)
    ap.add_argument("--output", type=int, default=0)
    ap.add_argument("--cache", type=int, default=0)
    ap.add_argument("--requests", type=int, default=1)
    ap.add_argument("--model", default="")
    ap.add_argument("--name", default="")
    ap.add_argument("--openai-usage", default=None, help="OpenAI 相容 usage 的 JSON；給 - 從標準輸入讀")
    a = ap.parse_args()
    if a.openai_usage is not None:
        raw = sys.stdin.read() if a.openai_usage == "-" else a.openai_usage
        try:
            obj = json.loads(raw)
        except ValueError:
            print("rt_tokens：--openai-usage 不是 JSON", file=sys.stderr)
            return 2
        r = add_openai_usage(a.provider, obj, a.model, a.name, a.requests)
    else:
        r = add(a.provider, a.input, a.output, a.cache, a.requests, a.model, a.name)
    if not r:
        return 1
    t = r.get("today") or {}
    print(f"{r.get('provider')} 今天累計 {t.get('total', 0):,} token、{t.get('requests', 0)} 次")
    return 0


if __name__ == "__main__":
    sys.exit(main())
