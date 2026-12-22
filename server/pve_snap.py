"""進場前自動拍快照（2026-12-19）：發一次性 SSH 憑證給「實驗機」之前，先叫 Proxmox VE 幫那台 VM 拍一張快照。

比喻：進實驗室前先拍一張「現場原貌」照片。哪天有人在裡面放了病毒，管理員照著照片一鍵還原。
- 哪台要拍：權限表 acl.json 的 hosts.<主機>.snapshot = {"node": "pve1", "vmid": 111, "keep": 5}（只有使用者能改）
- 怎麼叫 PVE：圓桌主機上一把只能對那台 VM 拍／刪快照的 API 權杖（RT_PVE_TOKEN_FILE，不放在被連的機器上）
- 拍失敗 → 不發證（寧可進不去，也不要沒有退路就進去）
- 只留最近 keep 張「rt-」開頭的自動快照；使用者自己手拍的快照（不是 rt- 開頭）一張都不碰

PVE 預設是自簽憑證：用 RT_PVE_FINGERPRINT（PVE 網頁「節點 → 憑證」看得到的 SHA256 指紋）釘住那張憑證，
或用 RT_PVE_CAFILE 指定 CA 檔。兩個都沒設＝不連（不做「不驗憑證」這種事）。
"""
import hashlib
import http.client
import json
import os
import re
import ssl
import threading
import time
import urllib.parse

NODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+![A-Za-z0-9._-]+=[A-Za-z0-9-]{8,64}$")
PREFIX = "rt-"
DEFAULT_KEEP = 5
MAX_KEEP = 20
WAIT_SECONDS = 90  # 等 PVE 拍完的上限（不含記憶體的快照通常幾秒）
LOCK_SECONDS = 5  # 排隊等同一台 VM 前一張快照的上限；等不到就不發證。要短：排隊的人佔著圓桌共用的工作執行緒

_locks: dict = {}
_locks_lock = threading.Lock()


class SnapError(ValueError):
    pass


def parse_cfg(v) -> dict:
    """權限表 hosts.<主機>.snapshot 的檢查；寫錯整份權限表停用（呼叫端把 SnapError 轉成 CertError）。"""
    if not isinstance(v, dict) or set(v) - {"node", "vmid", "keep"} or not {"node", "vmid"} <= set(v):
        raise SnapError("權限表 hosts.<主機>.snapshot 要寫成 {\"node\": \"PVE 節點名\", \"vmid\": 111, \"keep\": 5}")
    node, vmid, keep = v["node"], v["vmid"], v.get("keep", DEFAULT_KEEP)
    if not isinstance(node, str) or not NODE_RE.match(node):
        raise SnapError("權限表 snapshot.node 不是合法的 PVE 節點名")
    if isinstance(vmid, bool) or not isinstance(vmid, int) or not 100 <= vmid <= 999999999:
        raise SnapError("權限表 snapshot.vmid 要是 100 以上的整數")
    if isinstance(keep, bool) or not isinstance(keep, int) or not 1 <= keep <= MAX_KEEP:
        raise SnapError(f"權限表 snapshot.keep 要是 1～{MAX_KEEP} 的整數")
    return {"node": node, "vmid": vmid, "keep": keep}


def snap_name(agent: str, now: float = None) -> str:
    """PVE 快照名只能英數、底線、減號，最長 40：rt-<UTC 年月日時分秒>-<身分>"""
    t = time.strftime("%Y%m%d%H%M%S", time.gmtime(time.time() if now is None else now))
    who = re.sub(r"[^A-Za-z0-9_-]", "-", agent or "x")
    return (f"{PREFIX}{t}-{who}")[:40].rstrip("-_")


class _Pve:
    def __init__(self):
        url = os.environ.get("RT_PVE_URL", "").strip()
        u = urllib.parse.urlsplit(url)
        if u.scheme != "https" or not u.hostname or u.path not in ("", "/") or u.query or u.username:
            raise SnapError("快照設定不完整：RT_PVE_URL 要是 https://<PVE 位址>:8006（請使用者檢查 .env）")
        self.host, self.port = u.hostname, u.port or 8006
        path = os.environ.get("RT_PVE_TOKEN_FILE", "/ssh-ca/pve_token")
        try:
            with open(path, encoding="utf-8-sig") as f:
                tok = f.read().strip()
        except OSError:
            raise SnapError("快照設定不完整：圓桌主機上讀不到 PVE 權杖檔（RT_PVE_TOKEN_FILE）")
        if not TOKEN_RE.match(tok):
            raise SnapError("PVE 權杖檔格式不對，要是一行 使用者@realm!權杖名=UUID（內容不回顯）")
        self.auth = "PVEAPIToken=" + tok
        fp = os.environ.get("RT_PVE_FINGERPRINT", "").strip().lower()
        fp = re.sub(r"[^0-9a-f]", "", fp[7:] if fp.startswith("sha256:") else fp)
        cafile = os.environ.get("RT_PVE_CAFILE", "").strip()
        if fp and len(fp) != 64:
            raise SnapError("RT_PVE_FINGERPRINT 要是 SHA256 指紋（64 個十六進位字，冒號可留）")
        if not fp and not cafile:
            raise SnapError("快照設定不完整：要設 RT_PVE_FINGERPRINT 或 RT_PVE_CAFILE 才連 PVE（不連不驗憑證的）")
        self.fp = fp
        if fp:
            self.ctx = ssl.create_default_context()
            self.ctx.check_hostname = False
            self.ctx.verify_mode = ssl.CERT_NONE  # 下面自己比指紋；比不上就不送任何東西（含權杖）
        else:
            try:
                self.ctx = ssl.create_default_context(cafile=cafile)
            except (OSError, ssl.SSLError):
                raise SnapError("RT_PVE_CAFILE 讀不到或不是合法的 CA 檔")

    def call(self, method: str, path: str, form: dict = None):
        body = urllib.parse.urlencode(form).encode() if form else None
        c = http.client.HTTPSConnection(self.host, self.port, context=self.ctx, timeout=20)
        try:
            try:
                c.connect()
            except (OSError, ssl.SSLError):
                raise SnapError("連不到 PVE（或 PVE 的憑證驗不過）")
            if self.fp:
                der = c.sock.getpeercert(binary_form=True) or b""
                if hashlib.sha256(der).hexdigest() != self.fp:
                    raise SnapError("PVE 的憑證指紋跟 RT_PVE_FINGERPRINT 不符，已中止（沒有送出權杖）")
            hdr = {"Authorization": self.auth}
            if body is not None:
                hdr["Content-Type"] = "application/x-www-form-urlencoded"
            try:
                c.request(method, "/api2/json" + path, body=body, headers=hdr)
                r = c.getresponse()
                raw = r.read(1 << 20)
            except (OSError, http.client.HTTPException):
                raise SnapError("跟 PVE 講到一半斷了")
            if r.status != 200:
                raise SnapError(f"PVE 拒絕了（HTTP {r.status}）：多半是權杖沒有這台 VM 的 VM.Snapshot 權限，或節點名／VM 編號寫錯")
            try:
                return json.loads(raw).get("data")
            except (ValueError, AttributeError):
                raise SnapError("PVE 回的東西看不懂")
        finally:
            c.close()

    def wait(self, node: str, upid: str, limit: float = WAIT_SECONDS) -> None:
        q = urllib.parse.quote(upid, safe="")
        end = time.monotonic() + limit
        while True:
            st = self.call("GET", f"/nodes/{node}/tasks/{q}/status")
            if not isinstance(st, dict):
                raise SnapError("PVE 回的工作狀態看不懂")
            if st.get("status") == "stopped":
                if st.get("exitstatus") != "OK":
                    raise SnapError("PVE 拍快照失敗（常見原因：那台 VM 的磁碟放在不支援快照的儲存上，或 VM 正被鎖住）")
                return
            if time.monotonic() > end:
                raise SnapError("等 PVE 拍快照超過時間，先不發證")
            time.sleep(1)


def _lock_for(key) -> threading.Lock:
    with _locks_lock:
        return _locks.setdefault(key, threading.Lock())


def take(cfg: dict, agent: str, host: str, mode: str, reason: str, pve=None) -> dict:
    """拍一張、等它拍完、再清掉多的舊自動快照。拍不成 → SnapError（呼叫端不發證）；清舊的失敗只回報、不擋。"""
    node, vmid = cfg["node"], cfg["vmid"]
    lock = _lock_for((node, vmid))
    if not lock.acquire(timeout=LOCK_SECONDS):  # 同一台 VM 一次只拍一張（PVE 同時拍兩張會互相卡鎖）
        raise SnapError("這台 VM 前一張快照還沒拍完，請稍後再領")
    try:
        p = pve or _Pve()
        base = f"/nodes/{node}/qemu/{vmid}/snapshot"
        name = snap_name(agent)
        desc = f"圓桌自動快照：{agent} 用 {mode} 進 {host}。{reason or '沒寫原因'}"[:200]
        upid = p.call("POST", base, {"snapname": name, "description": desc, "vmstate": 0})
        if not isinstance(upid, str) or not upid.startswith("UPID:"):
            raise SnapError("PVE 沒回工作編號，不確定快照有沒有拍成，先不發證")
        try:
            p.wait(node, upid)
        except SnapError as e:  # PVE 已經收下了、只是沒等到結果：快照可能還是會出現，讓呼叫端記一筆
            e.snapshot = {"snapshot": name, "node": node, "vmid": vmid, "pruned": [], "prune_error": ""}
            raise
        pruned, prune_err = [], ""
        try:
            rows = p.call("GET", base) or []
            mine = sorted((r for r in rows if isinstance(r, dict) and str(r.get("name", "")).startswith(PREFIX)),
                          key=lambda r: (int(r.get("snaptime") or 0), str(r.get("name"))))
            for r in mine[:-cfg["keep"]] if len(mine) > cfg["keep"] else []:
                old = str(r["name"])
                if old == name:
                    continue
                dup = p.call("DELETE", f"{base}/{urllib.parse.quote(old, safe='')}")
                if isinstance(dup, str) and dup.startswith("UPID:"):
                    p.wait(node, dup, 60)  # 等刪完再刪下一張，免得 PVE 回「VM 正被鎖住」
                pruned.append(old)
        except SnapError as e:
            prune_err = str(e)
        except (ValueError, TypeError, KeyError, AttributeError):
            prune_err = "PVE 回的快照清單看不懂，這次沒清舊快照"
        return {"snapshot": name, "node": node, "vmid": vmid, "pruned": pruned, "prune_error": prune_err}
    finally:
        lock.release()
