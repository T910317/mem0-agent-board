"""重新產生共用技能庫的 manifest.json。

用法：python3 tools/build_skills_manifest.py data/skills
技能放在 data/skills/skills/<名字>/SKILL.md，開頭要有 YAML 前言（name、description）。
sha256 取整個技能資料夾內容的雜湊前 16 碼，只當版本標記用：AI 端的同步工具看到不一樣才重新下載。
tools/skills_publisher.py 上架後也呼叫這裡的 build()，兩邊同一套算法；manifest 裡 skills 以外的欄位照原樣保留。
"""
import datetime as dt
import hashlib
import json
import os
import re
import sys
from pathlib import Path

NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,80}")


def dir_sha(d: Path) -> str:
    h = hashlib.sha256()
    for f in sorted((p for p in d.rglob("*") if p.is_file() and not p.is_symlink()), key=lambda p: p.relative_to(d).as_posix()):
        h.update(f.relative_to(d).as_posix().encode() + b"\0" + f.read_bytes())
    return h.hexdigest()[:16]


def build(root) -> list:
    root = Path(root)
    rows = []
    for d in sorted((root / "skills").iterdir() if (root / "skills").is_dir() else []):
        md = d / "SKILL.md"
        if d.is_symlink() or not md.is_file() or not NAME_RE.fullmatch(d.name):
            continue
        text = md.read_text(encoding="utf-8", errors="replace")
        front = re.match(r"^---\r?\n(.*?)\r?\n---", text, re.S)
        desc = ""
        if front:
            m = re.search(r"^description:\s*(.+)$", front.group(1), re.M)
            desc = m.group(1).strip().strip('"\'') if m else ""
        rows.append({"name": d.name, "description": desc, "sha256": dir_sha(d)})
    try:
        out = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        out = out if isinstance(out, dict) else {}
    except (OSError, ValueError):
        out = {}
    out.update(generated=dt.date.today().isoformat(), skills=rows)
    tmp = root / f".manifest.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, root / "manifest.json")
    return rows


if __name__ == "__main__":
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "data/skills")
    print(f"已寫入 {root / 'manifest.json'}：{len(build(root))} 個技能")
