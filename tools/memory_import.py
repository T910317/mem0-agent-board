#!/usr/bin/env python3
"""把別處的記憶匯入圓桌：先整理、去重、擋祕密，給一份「會變成什麼樣」的預覽，不會把幾百筆一次丟給人審。

輸入：JSONL，每行一筆 {"text": "...", "type": "note|decision", "project": "...", "date": "YYYY-MM-DD", "source": "..."}；
只有 text 必填。也吃純文字（一行一筆）。

用法：
  python3 tools/memory_import.py 匯入.jsonl                       # 只預覽（預設），印出分揀結果
  python3 tools/memory_import.py 匯入.jsonl --existing 現有.json   # 也跟現有記憶比重複（memory_list full=true 的 items 陣列）
  python3 tools/memory_import.py 匯入.jsonl --out 整理後.jsonl      # 存一份整理好的
  python3 tools/memory_import.py 匯入.jsonl --apply               # 真的寫進圓桌（只寫「直接匯入」那一類；用 client/rt_client.py 的連線設定）

分揀：
  直接匯入：新的、沒問題的
  給人看：自稱是使用者決定或定案、超過 1000 字要拆
  跳過：跟檔案內前面的或圓桌現有的一字不差（去掉時間戳、標籤後比）
  擋下：看起來帶密碼、金鑰、權杖
同一筆重跑 --apply 不會寫兩次（operation_id 由內容算出）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "server"))
import curation as C  # noqa: E402

MAX_CHARS = 1000  # 伺服器一筆上限
PROJ_RE = re.compile(r"[^0-9a-z._-]+")  # 跟伺服器一樣：小寫英數與 - _ .
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
NS = uuid.UUID("6f1c3e9a-3b1e-4d0f-9a51-7d0c2b1e0a17")
SECRET_RES = [
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"(?i)(?<![A-Za-z0-9])(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|密碼|金鑰|權杖)"
               r"[\"']?\s*[=:：]\s*\S{6,}"),
    re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@"),
    re.compile(r"(?<![A-Za-z0-9])(sk|ghp|gho|ghs|ghu|ghr|github_pat|glpat|xox[abprs]|hf|npm|pypi)[-_][A-Za-z0-9_-]{10,}"),
    re.compile(r"\b(AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
]
LANES = {"add": "直接匯入", "human": "給人看", "skip": "跳過（重複）", "blocked": "擋下（疑似祕密）", "bad": "看不懂"}


def read_rows(path: str) -> list:
    out = []
    with open(path, encoding="utf-8-sig") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            if line.startswith("{"):
                try:
                    row = json.loads(line)
                except ValueError:
                    out.append({"line": n, "lane": "bad", "why": "這行不是合法 JSON"})
                    continue
            else:
                row = {"text": line}
            row["line"] = n
            out.append(row)
    return out


def normalize(row: dict, default_project: str) -> dict:
    text = str(row.get("text") or "").strip()
    typ = row.get("type") if row.get("type") in ("note", "decision") else "note"
    proj = PROJ_RE.sub("-", str(row.get("project") or default_project).lower()).strip("-")[:60] or default_project
    date = str(row.get("date") or "")[:10]
    text = C.TAG_RE.sub("", text).strip()
    if date and DATE_RE.match(date) and not DATE_RE.match(text):
        text = f"{date} {text}"
    # 結尾標「匯入）」：自動整理看到就不套流水帳與近乎重複（一批匯入的寫入時間全擠在一起）；比重複時不算這段
    mark = f"（來源：{str(row['source'])[:80]}，匯入）" if row.get("source") else "（匯入）"
    return {"line": row.get("line"), "type": typ, "project": proj, "text": text + mark, "core": text}


def core_fp(text: str) -> str:
    """比重複用的指紋：匯入檔的日期欄會被接到開頭，同一句話不同日期算同一筆，所以開頭日期不算。"""
    return C.fingerprint(re.sub(r"^\d{4}-\d{2}-\d{2}\s*", "", C.body(text)))


def triage(rows: list, existing: list, default_project: str = "imported") -> list:
    seen = {((m.get("metadata") or {}).get("project") or "",
             core_fp(re.sub(r"（(?:來源：[^（）]*，)?匯入）\s*$", "", m.get("memory") or ""))): m.get("id")
            for m in existing}
    out = []
    for row in rows:
        if row.get("lane") == "bad":
            out.append(row)
            continue
        r = normalize(row, default_project)
        core = r.pop("core")
        key = (r["project"], core_fp(core))
        if not C.normalize(core):
            r.update(lane="bad", why="內容是空的")
        elif any(x.search(r["text"]) for x in SECRET_RES):
            r.update(lane="blocked", why="看起來帶密碼、金鑰或權杖；拿掉再匯")
        elif key in seen:
            r.update(lane="skip", why=f"跟 {str(seen[key])[:8]} 一字不差")
        elif len(r["text"]) > MAX_CHARS:
            r.update(lane="human", why=f"{len(r['text'])} 字，超過 {MAX_CHARS} 字，要拆開")
        elif r["type"] == "decision" or C.CLAIM_RE.search(r["text"]):
            r.update(lane="human", why="自稱是使用者決定或定案，請確認是真的")
        else:
            r.update(lane="add", why="")
        if r["lane"] in ("add", "human"):
            seen[key] = f"第 {r['line']} 行"
        r["operation_id"] = str(uuid.uuid5(NS, f"{key[0]}|{key[1]}"))
        out.append(r)
    return out


def report(rows: list) -> str:
    lines = ["# 匯入預覽", ""]
    for lane, name in LANES.items():
        part = [r for r in rows if r.get("lane") == lane]
        lines.append(f"- {name}：{len(part)} 筆")
    for lane in ("human", "blocked", "bad"):
        part = [r for r in rows if r.get("lane") == lane]
        if part:
            lines += ["", f"## {LANES[lane]}"]
            lines += [f"- 第 {r.get('line')} 行：{r.get('why')}｜{str(r.get('text') or '')[:60]}" for r in part[:50]]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="把別處的記憶整理後匯入圓桌（預設只預覽）")
    ap.add_argument("file")
    ap.add_argument("--project", default="imported", help="沒寫專案的放哪個專案（預設 imported）")
    ap.add_argument("--existing", help="現有記憶的 JSON（memory_list full=true 的 items 陣列），拿來比重複")
    ap.add_argument("--out", help="把整理後的結果存成 JSONL")
    ap.add_argument("--apply", action="store_true", help="真的寫進圓桌（只寫「直接匯入」那一類）")
    a = ap.parse_args(argv)
    existing = []
    if a.existing:
        with open(a.existing, encoding="utf-8") as f:
            data = json.load(f)
        items = data.get("items") if isinstance(data, dict) else data
        existing = [{"id": x.get("id"), "memory": x.get("text") or x.get("memory") or "",
                     "metadata": {"project": x.get("project") or (x.get("metadata") or {}).get("project")}}
                    for x in items or []]
    rows = triage(read_rows(a.file), existing, a.project)
    print(report(rows))
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    if a.apply:
        sys.path.insert(0, os.path.join(ROOT, "client"))
        import rt_client
        ep, ok, bad = rt_client.endpoint(), 0, 0
        for r in rows:
            if r["lane"] != "add":
                continue
            try:
                rt_client.call(ep, "memory_add", {"type": r["type"], "project": r["project"], "content": r["text"],
                                                  "operation_id": r["operation_id"]})
                ok += 1
            except Exception as e:  # 一筆失敗不影響其他；同一筆重跑不會重複寫
                bad += 1
                print(f"第 {r['line']} 行寫入失敗：{e}", file=sys.stderr)
        print(f"\n寫進圓桌 {ok} 筆，失敗 {bad} 筆（失敗的重跑同一個指令即可，不會重複）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
