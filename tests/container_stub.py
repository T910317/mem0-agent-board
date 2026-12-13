"""容器冒煙測試用的假程式：掛在 /app/server.py（或 /app/relay.py）的位置，由 entrypoint.sh 啟動。
印出自己是用哪個帳號跑、還有沒有特權、每個資料夾寫不寫得進去，給 .github/workflows/container-smoke.yml 檢查。"""
import json
import os
import sys

out = {"uid": os.getuid(), "gid": os.getgid(), "groups": os.getgroups(), "dirs": {}}
for line in open("/proc/self/status", encoding="utf-8"):
    if line.startswith(("CapEff:", "CapPrm:", "NoNewPrivs:")):
        k, v = line.split(":", 1)
        out[k] = v.strip()
for d in sys.argv[1:] or os.environ.get("STUB_DIRS", "").split():
    try:
        with open(os.path.join(d, "old-root-file.txt"), "a", encoding="utf-8") as f:  # 舊版留下、原本屬於 root 的檔
            f.write("x")
        with open(os.path.join(d, "new-file.txt"), "w", encoding="utf-8") as f:
            f.write("x")
        st = os.stat(d)
        out["dirs"][d] = {"ok": True, "owner": st.st_uid, "mode": oct(st.st_mode & 0o777)}
    except OSError as e:
        out["dirs"][d] = {"ok": False, "error": str(e)}
try:
    os.setuid(0)
    out["can_become_root"] = True
except OSError:
    out["can_become_root"] = False
print("STUB " + json.dumps(out), flush=True)
