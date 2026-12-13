#!/usr/bin/env python3
"""技能上架程式：把待審區裡「已核准」的投稿搬上正式書架，並執行下架／退版請求。

圓桌 MCP 主程序對技能庫只有唯讀；這支在主機上用有寫入權的帳號跑（建議 systemd 定時器每 5 分鐘一次），
只認待審區 submissions/<編號>/meta.json 裡 state=approved 的投稿，以及 requests/*.json 裡 state=queued 的請求。

用法：python3 tools/skills_publisher.py --inbox data/skill-inbox --root data/skills
每次：
  1. 上架前再比一次 base_sha 跟書架現況（不同就標 conflict，不覆蓋）。
  2. 書架舊版先複製到 <root>/.archive/<名字>/<指紋>/，退版就從這裡拿。
  3. 新版先寫到暫存資料夾、檢查完才換上，重建 manifest.json。
  4. 技能庫若是 git 倉庫，記一筆 commit（訊息寫誰交、誰審，身分取自伺服器記錄，不是投稿人自報）。
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server"))
import skill_hub  # noqa: E402  同一套檢查規則（只用標準函式庫）

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,80}$")
SEG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
SHA_RE = re.compile(r"^[0-9a-f]{8,64}$")


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def dir_sha(d: str) -> str:
    """跟 tools/build_skills_manifest.py 一樣的指紋。"""
    h = hashlib.sha256()
    files = []
    for r, _, fs in os.walk(d):
        for f in fs:
            files.append(os.path.join(r, f))
    for p in sorted(files, key=lambda x: os.path.relpath(x, d)):
        if os.path.basename(p) == ".rt-sha":
            continue
        with open(p, "rb") as fh:
            h.update(os.path.relpath(p, d).replace(os.sep, "/").encode() + b"\0" + fh.read())
    return h.hexdigest()[:16]


def build_manifest(root: str) -> dict:
    rows = []
    sk = os.path.join(root, "skills")
    for name in sorted(os.listdir(sk)) if os.path.isdir(sk) else []:
        d = os.path.join(sk, name)
        md = os.path.join(d, "SKILL.md")
        if os.path.islink(d) or not os.path.isfile(md) or not NAME_RE.fullmatch(name):
            continue
        text = open(md, encoding="utf-8", errors="replace").read()
        front = re.match(r"^---\n(.*?)\n---", text, re.S)
        desc = ""
        if front:
            m = re.search(r"^description:\s*(.+)$", front.group(1), re.M)
            desc = m.group(1).strip().strip("\"'") if m else ""
        rows.append({"name": name, "description": desc, "sha256": dir_sha(d)})
    out = {"generated": dt.date.today().isoformat(), "skills": rows}
    tmp = os.path.join(root, ".manifest.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(out, ensure_ascii=False, indent=1) + "\n")
    os.replace(tmp, os.path.join(root, "manifest.json"))
    return {r["name"]: r for r in rows}


def current(root: str) -> dict:
    try:
        with open(os.path.join(root, "manifest.json"), encoding="utf-8") as f:
            return {r["name"]: r for r in json.load(f).get("skills", [])}
    except (OSError, ValueError):
        return {}


def _tmpdir(root: str) -> str:
    """暫存與換下來的舊版都放 <root>/.tmp（在 skills/ 外面，build_manifest 不會把殘骸當技能）。"""
    t = os.path.join(root, ".tmp")
    os.makedirs(t, exist_ok=True)
    return t


def archive(root: str, name: str) -> str:
    d = os.path.join(root, "skills", name)
    if not os.path.isdir(d):
        return ""
    sha = dir_sha(d)
    dst = os.path.join(root, ".archive", name, sha)
    if not os.path.isdir(dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copytree(d, dst, symlinks=False)
    return sha


def swap_in(root: str, name: str, src_dir: str) -> None:
    """src_dir 已是完整的新技能資料夾；檢查後換上（舊版先移到 .tmp 再刪）。"""
    if not os.path.isfile(os.path.join(src_dir, "SKILL.md")):
        raise RuntimeError("新版沒有 SKILL.md")
    for r, ds, fs in os.walk(src_dir):
        for x in ds + fs:
            if os.path.islink(os.path.join(r, x)):
                raise RuntimeError("新版裡有連結檔")
    d = os.path.join(root, "skills", name)
    old = os.path.join(_tmpdir(root), f"old-{name}-{os.urandom(3).hex()}")
    if os.path.isdir(d):
        os.rename(d, old)
    os.rename(src_dir, d)
    shutil.rmtree(old, ignore_errors=True)


def git_commit(root: str, msg: str) -> str:
    """技能庫是 git 倉庫就記一筆；失敗只回警告，不影響上架結果（書架和 manifest 才是正本）。"""
    if not os.path.isdir(os.path.join(root, ".git")):
        return ""
    try:
        subprocess.run(["git", "-C", root, "add", "-A", "skills", "manifest.json"], check=True, capture_output=True)
        if subprocess.run(["git", "-C", root, "diff", "--cached", "--quiet"]).returncode:
            subprocess.run(["git", "-C", root, "-c", "user.name=roundtable-skills-publisher",
                            "-c", "user.email=publisher@roundtable.invalid", "commit", "-q", "-m", msg],
                           check=True, capture_output=True)
        return ""
    except (OSError, subprocess.CalledProcessError) as e:
        return f"git 記錄失敗（{type(e).__name__}），書架已更新"


NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def load(path: str) -> dict:
    fd = os.open(path, os.O_RDONLY | NOFOLLOW)  # 待審區是容器可寫的，不跟著連結走
    with os.fdopen(fd, encoding="utf-8") as f:
        return json.load(f)


def save(path: str, obj: dict) -> None:
    tmp = f"{path}.{os.urandom(4).hex()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, skill_hub.FILE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)  # 換的是目錄項目本身，目的地若被換成連結也不會寫到別處


def log(meta: dict, state: str, note: str) -> None:
    meta["state"] = state
    meta.setdefault("log", []).append({"at": now(), "by": "publisher", "state": state, "note": note[:500]})


def approved_ok(meta: dict, files: dict, reviewers: set, admins: set) -> str:
    """上架程式自己重驗：內容、指紋、風險標記、審查與確認紀錄。回空字串＝通過，否則回原因。"""
    try:
        files = skill_hub.check_files(meta.get("name", ""), files)
    except ValueError as e:
        return f"內容不合規則：{e}"
    if skill_hub._sha(files) != meta.get("new_sha"):
        return "內容跟投稿時的指紋不同"
    risks = skill_hub._risks(files, meta.get("note", ""))
    passed = any(v.get("verdict") == "pass" and v.get("by") in reviewers and v.get("by") != meta.get("submitted_by")
                 for v in meta.get("verdicts") or [] if isinstance(v, dict))
    by_user = any(x.get("state") == "approved" and x.get("by") in ({"user"} | admins) and x.get("by") != meta.get("submitted_by")
                  for x in meta.get("log") or [] if isinstance(x, dict))
    if not passed:
        return "沒有指定審查員的 PASS 紀錄"
    if risks and not by_user:
        return "有風險標記（" + "、".join(risks) + "），但沒有使用者確認紀錄"
    return ""


def publish(inbox: str, root: str, sid: str, reviewers: set = frozenset(), admins: set = frozenset()) -> str:
    sdir = os.path.join(inbox, "submissions", sid)
    if not os.path.isdir(sdir) or os.path.islink(sdir):
        return ""
    mpath = os.path.join(sdir, "meta.json")
    meta = load(mpath)
    name = meta.get("name", "")
    d = os.path.join(root, "skills", name)
    if meta.get("state") == "publishing":  # 上一輪中途掛掉：書架是新版就補完；舊版被移走沒換上就還原
        if not NAME_RE.fullmatch(name):
            return ""
        ok = os.path.isdir(d) and dir_sha(d) == meta.get("new_sha")
        note = "上一輪中斷後確認已上架"
        if not ok:
            prev = meta.get("prev_sha") or ""
            src = os.path.join(root, ".archive", name, prev)
            if not os.path.isdir(d) and prev and SHA_RE.fullmatch(prev) and os.path.isdir(src):
                tmp = tempfile.mkdtemp(prefix="fix-", dir=_tmpdir(root))
                shutil.copytree(src, os.path.join(tmp, name), symlinks=False)
                swap_in(root, name, os.path.join(tmp, name))
                shutil.rmtree(tmp, ignore_errors=True)
                note = f"上架中斷，已把舊版 {prev} 放回書架，請重交"
            else:
                note = "上架中斷，書架不是新版，請重交"
        build_manifest(root)
        log(meta, "published" if ok else "rejected", note)
        save(mpath, meta)
        return meta["state"]
    if meta.get("state") != "approved":
        return ""
    if not NAME_RE.fullmatch(name):
        log(meta, "rejected", "名稱不合規則")
        save(mpath, meta)
        return "rejected"
    files = load(os.path.join(sdir, "files.json"))
    why = approved_ok(meta, files, reviewers, admins)
    if why:
        log(meta, "rejected", "上架程式重驗不過：" + why)
        save(mpath, meta)
        return "rejected"
    base = (meta.get("base_sha") or "").lower()
    shelf = current(root).get(name)
    cur = dir_sha(d) if os.path.isdir(d) else ""
    msha = str((shelf or {}).get("sha256", "")).lower()
    if not cur and not shelf:
        clash = bool(base)
    elif not base:
        clash = True
    elif len(msha) in (0, 16):  # 新算法的指紋：直接比書架目錄實際內容，手改過但沒重建 manifest 也抓得到
        clash = cur != base
    else:  # 舊版 manifest 用別的算法（64 碼），只能比 manifest
        clash = msha != base
    if clash:
        log(meta, "conflict", f"書架現在是 {cur or '（沒有）'}，投稿改自 {base or '（新技能）'}")
        save(mpath, meta)
        return "conflict"
    tmp = tempfile.mkdtemp(prefix="pub-", dir=_tmpdir(root))
    try:
        new = os.path.join(tmp, name)
        os.makedirs(new)
        for p, text in files.items():
            dst = os.path.join(new, *p.split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        prev = archive(root, name)
        meta["prev_sha"] = prev
        log(meta, "publishing", "開始上架")
        save(mpath, meta)
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        log(meta, "rejected", f"上架失敗：{type(e).__name__}: {e}")
        save(mpath, meta)
        return "rejected"
    try:
        swap_in(root, name, new)
        build_manifest(root)
    finally:  # 換書架這段出錯就停在 publishing，下一輪由上面的復原邏輯接手（不會誤標 rejected）
        shutil.rmtree(tmp, ignore_errors=True)
    reviewers_txt = ",".join(v.get("by", "") for v in meta.get("verdicts", []))
    approvers = ",".join(x.get("by", "") for x in meta.get("log", []) if x.get("state") == "approved")
    warn = git_commit(root, f"上架 {name}（投稿 {sid}）\n\n投稿：{meta.get('submitted_by')}\n審查：{reviewers_txt}\n核准：{approvers}\n舊版：{prev or '無'}")
    log(meta, "published", f"已上架，舊版封存 {prev or '無'}" + (f"；{warn}" if warn else ""))
    save(mpath, meta)
    return "published"


def run_request(root: str, path: str) -> str:
    if os.path.islink(path):
        return ""
    req = load(path)
    if req.get("state") != "queued":
        return ""
    name, kind = req.get("name", ""), req.get("kind")
    d = os.path.join(root, "skills", name)
    try:
        if not NAME_RE.fullmatch(name):
            raise RuntimeError("名稱不合規則")
        if kind == "unpublish":
            if not os.path.isdir(d):
                raise RuntimeError("書架上沒有這個技能")
            prev = archive(root, name)
            old = os.path.join(_tmpdir(root), f"gone-{name}-{os.urandom(3).hex()}")
            os.rename(d, old)
            shutil.rmtree(old, ignore_errors=True)
            note = f"已下架，封存 {prev}"
        elif kind == "revert":
            to = (req.get("to_sha") or "").lower()
            src = os.path.join(root, ".archive", name, to)
            if not SHA_RE.fullmatch(to) or not os.path.isdir(src):
                raise RuntimeError(f"封存裡沒有 {to}")
            prev = archive(root, name)
            tmp = tempfile.mkdtemp(prefix="rev-", dir=_tmpdir(root))
            shutil.copytree(src, os.path.join(tmp, name), symlinks=False)
            swap_in(root, name, os.path.join(tmp, name))
            shutil.rmtree(tmp, ignore_errors=True)
            note = f"已退回 {to}，原版封存 {prev or '無'}"
        else:
            raise RuntimeError("不認得的請求")
        build_manifest(root)
        warn = git_commit(root, f"{'下架' if kind == 'unpublish' else '退版'} {name}（請求 {req.get('id')}）\n\n請求人：{req.get('by')}\n原因：{req.get('reason')}")
        req.update(state="done", done_at=now(), note=note + (f"；{warn}" if warn else ""))
    except Exception as e:
        req.update(state="failed", done_at=now(), note=f"{type(e).__name__}: {e}")
    save(path, req)
    return req["state"]


def run(inbox: str, root: str, reviewers: set, admins: set) -> list:
    done = []
    with skill_hub.inbox_lock(inbox):  # 跟圓桌主程序共用待審區的檔案鎖
        subs = os.path.join(inbox, "submissions")
        for sid in sorted(os.listdir(subs)) if os.path.isdir(subs) else []:
            if not re.fullmatch(r"s[0-9]{8}-[0-9a-f]{8}", sid):
                continue
            try:
                r = publish(inbox, root, sid, reviewers, admins)
            except Exception as e:  # 一筆壞掉不影響其他筆
                r = f"錯誤 {type(e).__name__}: {e}"
            if r:
                done.append(f"{sid}:{r}")
        reqs = os.path.join(inbox, "requests")
        for f in sorted(os.listdir(reqs)) if os.path.isdir(reqs) else []:
            if not re.fullmatch(r"r[0-9]{14}-[0-9a-f]{6}\.json", f):
                continue
            try:
                r = run_request(root, os.path.join(reqs, f))
            except Exception as e:
                r = f"錯誤 {type(e).__name__}: {e}"
            if r:
                done.append(f"{f[:-5]}:{r}")
    return done


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inbox", required=True)
    ap.add_argument("--root", required=True)
    ap.add_argument("--reviewers", default=os.environ.get("RT_SKILL_REVIEWERS", ""),
                    help="認哪些身分的盲審 PASS（逗號分隔；要跟圓桌的 RT_SKILL_REVIEWERS 一致）")
    ap.add_argument("--admins", default=os.environ.get("RT_SKILL_ADMINS", ""))
    a = ap.parse_args()
    split = lambda x: {y.strip().lower() for y in x.split(",") if y.strip()}
    if not split(a.reviewers):
        print("沒有設定審查員：請帶 --reviewers 或設 RT_SKILL_REVIEWERS（要跟圓桌容器一致），否則所有投稿都會被退回", file=sys.stderr)
        return 2
    os.umask(0o007)
    done = run(a.inbox, a.root, split(a.reviewers), split(a.admins))
    print("完成：" + ("、".join(done) if done else "沒有要處理的"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
