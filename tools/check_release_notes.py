#!/usr/bin/env python3
"""PR 檢查：改了東西有沒有記到更新紀錄。

用法：python3 tools/check_release_notes.py <基準 commit>   （PR 內文放在環境變數 PR_BODY）

1. 改到程式（server/、relay/、client/、tools/、ui/、install.sh、docker-compose.yml、mem0/）卻沒動 CHANGELOG.md → 失敗。
2. 改到 ui/*.html：五頁的網頁版號／內部流水號要一致、要比基準大，versions.html 要有那個流水號的紀錄 → 不然失敗。
3. CHANGELOG 最上面的版號要跟 server.py 的 RT_RELEASE 一樣。
PR 內文另起一行、單獨寫 [不用更新紀錄]（或 [skip changelog]）可以略過第 1、2 條，例如只改測試或打錯字。
"""
import os
import re
import subprocess
import sys

CODE = ("server/", "relay/", "client/", "tools/", "ui/", "mem0/", "install.sh", "docker-compose.yml")
TESTS = re.compile(r"(^|/)tests?/|(^|/)test_[^/]*\.py$")
PAGES = (("board", "board"), ("memory", "memory"), ("monitor", "monitor"), ("usage", "usage"), ("versions", "release"))


def git(*args):
    return subprocess.run(("git",) + args, capture_output=True, text=True, check=True).stdout


def meta(text, kind, field):
    m = re.search(r'<meta name="%s-%s" content="([^"]*)"' % (kind, field), text or "")
    return m.group(1) if m else ""


def pages(ref):
    out = {}
    for name, kind in PAGES:
        path = "ui/%s.html" % name
        try:
            text = git("show", "%s:%s" % (ref, path)) if ref else open(path, encoding="utf-8").read()
        except (subprocess.CalledProcessError, OSError):
            text = ""
        out[name] = (meta(text, kind, "version"), meta(text, kind, "revision"), text)
    return out


def ver(v):
    return tuple(int(x) for x in re.sub(r"-.*$", "", v).split(".")) if re.match(r"\d+\.\d+\.\d+", v or "") else ()


def main():
    base = sys.argv[1] if len(sys.argv) > 1 else "origin/main"
    # 要單獨一行才算（說明文字、PR 模板裡提到這個標記不會被當成略過）
    skip = bool(re.search(r"^[ \t]*\[(不用更新紀錄|skip changelog)\][ \t\r]*$", os.environ.get("PR_BODY", ""), re.I | re.M))
    changed = [f for f in git("diff", "--name-only", base + "...HEAD").split("\n") if f]
    errors = []

    code = [f for f in changed if f.startswith(CODE) and not TESTS.search(f)]
    if code and "CHANGELOG.md" not in changed and not skip:
        errors.append("改到程式卻沒更新 CHANGELOG.md（%s 等 %d 個檔）。請在最上面那段補一行白話說明；"
                      "真的不用記（只改測試、打錯字）就在 PR 內文另起一行、單獨寫 [不用更新紀錄]。" % (code[0], len(code)))

    if any(f.startswith("ui/") and f.endswith(".html") for f in changed) and not skip:
        old, new = pages(base), pages(None)
        vs = {new[n][0] for n, _ in PAGES}
        rs = {new[n][1] for n, _ in PAGES}
        if len(vs) != 1 or len(rs) != 1:
            errors.append("五個網頁的版號／內部流水號不一致：%s" % {n: new[n][:2] for n, _ in PAGES})
        else:
            v, r = vs.pop(), rs.pop()
            if not ver(v) or ver(v) <= ver(old["board"][0]) or not r.isdigit() or int(r) <= int(old["board"][1] or 0):
                errors.append("改了公告欄網頁，但網頁版號（%s → %s）或內部流水號（%s → %s）沒往上加。"
                              "修錯加最後一碼、加功能加中間那碼，流水號加一。" % (old["board"][0], v, old["board"][1], r))
            vt = new["versions"][2]
            if not re.search(r'<section class="rel[^"]*" data-rev="%s"' % re.escape(r), vt):
                errors.append("ui/versions.html 沒有流水號 %s 的紀錄：在 <!-- releases --> 下面補一段，寫這版網頁改了什麼。" % r)
            elif "<b data-now>v%s</b>" % v not in vt:
                errors.append("ui/versions.html 上方「現在的版本」要改成 v%s。" % v)

    top = re.search(r"^## ([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.]+)?)", open("CHANGELOG.md", encoding="utf-8").read(), re.M)
    rel = re.search(r'^RT_RELEASE = "([^"]+)"', open("server/server.py", encoding="utf-8").read(), re.M)
    if top and rel and top.group(1) != rel.group(1):
        errors.append("CHANGELOG 最上面是 %s，server.py 的 RT_RELEASE 是 %s，要一起改。" % (top.group(1), rel.group(1)))

    for e in errors:
        print("✗ " + e)
    if not errors:
        print("✓ 更新紀錄檢查通過（改了 %d 個檔）" % len(changed))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
