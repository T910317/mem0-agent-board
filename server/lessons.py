"""教訓小抄本：AI 學到的一次性教訓，跟一般記憶（公告欄）分開放。

- 存在獨立的一區（user_id=lessons），memory_search 預設不會搜到，不跟決策、筆記搶排名。
- 一條教訓＝「什麼情況」（≤120 字，只拿這句做向量）＋「該怎麼做／別做什麼」（≤400 字，放 metadata）＋標籤＋來源。
- 新寫的是「未驗證」，搜尋時排後面並標明；另一個身分（或使用者）lesson_confirm 後才算驗證過。
- 「同主題」＝同一個標籤。某標籤下有效教訓 ≥ PROMOTE_AT 條，lesson_list 會提示可以升級成技能。
- 身分一律用伺服器認的權杖身分；改別人的教訓要寫原因，留在 history。
"""
import datetime as dt
import hashlib
import json
import re

LESSON_UID = "lessons"
WHEN_MAX = 120
DO_MAX = 400
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
MAX_TAGS = 6
PROMOTE_AT = 5
DUP_SCORE = 0.9
PER_DAY = 50
STATUS = {"unverified": "未驗證", "verified": "已驗證", "archived": "已封存", "merged": "已併入技能"}


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _tags(tags) -> list:
    if isinstance(tags, str):
        tags = [t for t in re.split(r"[,\s]+", tags) if t]
    if not isinstance(tags, list) or not tags:
        raise ValueError("tags 至少一個（平台、工具或專案，例如 codex, git, mem0）")
    out = []
    for t in tags:
        t = str(t).strip().lower()
        if not TAG_RE.fullmatch(t):
            raise ValueError(f"標籤只能用小寫英數與 . _ -，40 字內：{t[:40]!r}")
        if t not in out:
            out.append(t)
    if len(out) > MAX_TAGS:
        raise ValueError(f"標籤最多 {MAX_TAGS} 個")
    return out


def _txt(s, name, limit) -> str:
    s = (s or "").strip()
    if not s:
        raise ValueError(f"{name} 不可為空")
    if len(s) > limit:
        raise ValueError(f"{name} 太長（上限 {limit} 字）")
    return s


def version_of(row: dict) -> str:
    md = row.get("metadata") or {}
    blob = json.dumps([row.get("memory"), md.get("advice"), md.get("tags"), md.get("status"), md.get("revision")],
                      ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


class LessonBook:
    def __init__(self, store, actor, lock, secret_patterns, skill_exists=None):
        self.store, self.actor, self.lock, self.secret_patterns = store, actor, lock, secret_patterns
        self.skill_exists = skill_exists or (lambda name: False)

    def _me(self) -> str:
        a = self.actor()
        if not a:
            raise PermissionError("要用自己的權杖呼叫")
        return a

    def _scan(self, *texts) -> None:
        for label, rx in self.secret_patterns:
            for t in texts:
                if t and rx.search(t):
                    raise ValueError(f"內容看起來含有祕密（{label}），請拿掉再寫")

    def _rows(self) -> list:
        return [r for r in self.store.list(LESSON_UID) if (r.get("metadata") or {}).get("type") == "lesson"]

    def _get(self, lid: str) -> dict:
        lid = (lid or "").strip()
        hits = [r for r in self._rows() if str(r.get("id", "")).startswith(lid)] if len(lid) >= 8 else []
        if len(hits) != 1:
            raise ValueError("找不到這條教訓（編號至少給前 8 碼）")
        return hits[0]

    @staticmethod
    def view(row: dict, score=None) -> dict:
        md = row.get("metadata") or {}
        out = {"id": row.get("id"), "when": row.get("memory"), "do": md.get("advice"), "tags": md.get("tags") or [],
               "project": md.get("project", ""), "source": md.get("source", ""), "status": md.get("status"),
               "status_text": STATUS.get(md.get("status"), md.get("status")), "created_by": md.get("created_by"),
               "created_at": md.get("created_at"), "confirmed_by": md.get("confirmed_by", ""),
               "merged_into": md.get("merged_into", ""), "version": version_of(row)}
        if score is not None:
            out["score"] = round(score, 3)
        return out

    def add(self, when: str, do: str, tags, project: str = "", source: str = "", force: bool = False) -> dict:
        me = self._me()
        when, do = _txt(when, "when（什麼情況）", WHEN_MAX), _txt(do, "do（該怎麼做／別做什麼）", DO_MAX)
        tags = _tags(tags)
        project, source = (project or "").strip()[:60], (source or "").strip()[:200]
        self._scan(when, do, source, project)
        with self.lock:
            rows = self._rows()
            today = _now()[:10]
            if sum(1 for r in rows if (r.get("metadata") or {}).get("created_by") == me
                   and str((r.get("metadata") or {}).get("created_at", ""))[:10] == today) >= PER_DAY:
                raise ValueError(f"今天寫太多了（每個身分每天上限 {PER_DAY} 條）")
            if not force:
                try:
                    near = self.store.search(LESSON_UID, when, {}, 3)
                except Exception:
                    near = []
                near = [r for r in near if (r.get("score") or 0) >= DUP_SCORE
                        and (r.get("metadata") or {}).get("status") in ("unverified", "verified")]
                if near:
                    return {"created": False, "duplicate_of": [self.view(r, r.get("score")) for r in near],
                            "next": "已有很像的教訓：請用 lesson_edit（action=edit）補充那一條；確定不同才帶 force=true 再寫"}
            md = {"type": "lesson", "advice": do, "tags": tags, "project": project, "source": source,
                  "status": "unverified", "created_by": me, "created_at": _now(), "revision": 1}
            row = self.store.add(LESSON_UID, me, when, md)
        return {"created": True, **self.view(row)}

    def search(self, query: str, tags="", project: str = "", limit: int = 8) -> list:
        q = _txt(query, "query", 300)
        want = _tags(tags) if (tags if isinstance(tags, list) else str(tags or "").strip()) else []
        # 有篩選條件時候選放寬：先截斷再篩會把符合條件的教訓擠掉（教訓區不大，一次多撈無妨）
        pool = self.store.search(LESSON_UID, q, {}, 40 if not (want or project.strip()) else 1000)
        out = []
        for r in pool:
            md = r.get("metadata") or {}
            if md.get("type") != "lesson" or md.get("status") == "archived":
                continue
            if want and not set(want) & set(md.get("tags") or []):
                continue
            if project.strip() and md.get("project") != project.strip():
                continue
            s = float(r.get("score") or 0.0)
            rank = {"verified": 0, "unverified": 1, "merged": 2}.get(md.get("status"), 3)
            out.append((rank, s, r))
        top = max((x[1] for x in out), default=0.0)
        # 夠相關的（≥ 最高分的 8 成）先依驗證狀態分組再比分數；不太相關的一律排在後面，不會因為已驗證就壓過去
        out.sort(key=lambda x: (x[1] < top * 0.8, x[0], -x[1]))
        out = [(s, r) for _, s, r in out]
        return [self.view(r, s) for s, r in out[: max(1, min(int(limit or 8), 30))]]

    def list(self, tag: str = "", project: str = "", include_archived: bool = False, limit: int = 50) -> dict:
        rows = self._rows()
        active = [r for r in rows if (r.get("metadata") or {}).get("status") in ("unverified", "verified")]
        counts = {}
        for r in active:
            for t in (r.get("metadata") or {}).get("tags") or []:
                counts[t] = counts.get(t, 0) + 1
        hints = [f"標籤 {t} 已有 {n} 條教訓，可以整理成技能走 skill_submit，再用 lesson_edit（action=archive、merged_into=技能名）標記"
                 for t, n in sorted(counts.items(), key=lambda x: -x[1]) if n >= PROMOTE_AT]
        pick = rows if include_archived else active + [r for r in rows if (r.get("metadata") or {}).get("status") == "merged"]
        if tag.strip():
            t = tag.strip().lower()
            pick = [r for r in pick if t in ((r.get("metadata") or {}).get("tags") or [])]
        if project.strip():
            pick = [r for r in pick if (r.get("metadata") or {}).get("project") == project.strip()]
        pick.sort(key=lambda r: str((r.get("metadata") or {}).get("created_at", "")), reverse=True)
        return {"lessons": [self.view(r) for r in pick[: max(1, min(int(limit or 50), 200))]],
                "tag_counts": counts, "promote_hints": hints}

    def update(self, lid: str, base_version: str, when: str = "", do: str = "", tags="", reason: str = "") -> dict:
        me = self._me()
        with self.lock:
            row = self._get(lid)
            md = dict(row.get("metadata") or {})
            if version_of(row) != (base_version or "").strip():
                raise ValueError(f"這條教訓已被改過（現在版本 {version_of(row)}），請重讀再改")
            if md.get("status") in ("archived", "merged"):
                raise ValueError("已封存的教訓不能改，請寫一條新的")
            if not ((when or "").strip() or (do or "").strip() or (tags if isinstance(tags, list) else str(tags or "").strip())):
                raise ValueError("when、do、tags 至少要改一個")
            if md.get("created_by") != me and me != "user" and not (reason or "").strip():
                raise ValueError("改別人寫的教訓要填 reason")
            text = _txt(when, "when", WHEN_MAX) if (when or "").strip() else row.get("memory")
            if (do or "").strip():
                md["advice"] = _txt(do, "do", DO_MAX)
            if (tags if isinstance(tags, list) else str(tags or "").strip()):
                md["tags"] = _tags(tags)
            self._scan(text, md.get("advice"), reason)
            md["revision"] = int(md.get("revision") or 1) + 1
            md["updated_by"], md["updated_at"] = me, _now()
            if md.get("status") == "verified":  # 內容改了就要重新驗證，誰改都一樣
                md["status"] = "unverified"
                md.pop("confirmed_by", None)
            md["contributors"] = sorted(set(md.get("contributors") or [md.get("created_by")]) | {me})  # 寫過或改過的人，不截斷
            hist = list(md.get("edits") or [])[-9:]
            hist.append({"by": me, "at": _now(), "reason": (reason or "")[:200]})
            md["edits"] = hist
            self.store.update(row["id"], text, md)
            row = {**row, "memory": text, "metadata": md}
        return self.view(row)

    def confirm(self, lid: str, base_version: str) -> dict:
        me = self._me()
        with self.lock:
            row = self._get(lid)
            md = dict(row.get("metadata") or {})
            if version_of(row) != (base_version or "").strip():
                raise ValueError(f"這條教訓在你讀過之後被改過（現在版本 {version_of(row)}），請重讀確認內容再驗證")
            authors = ({md.get("created_by"), md.get("updated_by")} | set(md.get("contributors") or [])
                       | {e.get("by") for e in md.get("edits") or [] if isinstance(e, dict)})
            if me in authors and me != "user":
                raise PermissionError("不能驗證自己寫過或改過的教訓，請另一家 AI 或使用者確認")
            if md.get("status") != "unverified":
                raise ValueError(f"現在是「{STATUS.get(md.get('status'))}」，不用驗證")
            md.update(status="verified", confirmed_by=me, confirmed_at=_now())
            self.store.update(row["id"], row.get("memory"), md)
            row = {**row, "metadata": md}
        return self.view(row)

    def archive(self, lid: str, reason: str, merged_into: str = "", base_version: str = "") -> dict:
        me = self._me()
        reason = _txt(reason, "reason", 200)
        with self.lock:
            row = self._get(lid)
            md = dict(row.get("metadata") or {})
            if version_of(row) != (base_version or "").strip():
                raise ValueError(f"這條教訓的版本是 {version_of(row)}，請重讀確認後再封存")
            if md.get("status") in ("archived", "merged"):
                raise ValueError("已經封存過了")
            if merged_into.strip():
                if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,80}", merged_into.strip()):
                    raise ValueError("merged_into 要是技能名稱")
                if not self.skill_exists(merged_into.strip()):
                    raise ValueError(f"共用技能庫還沒有 {merged_into.strip()}，等技能上架後再標記")
                md.update(status="merged", merged_into=merged_into.strip())
            else:
                if md.get("created_by") != me and me != "user":
                    raise PermissionError("只有作者或使用者能封存；要合併進技能請帶 merged_into")
                md["status"] = "archived"
            md.update(archived_by=me, archived_at=_now(), archive_reason=reason)
            self.store.update(row["id"], row.get("memory"), md)
            row = {**row, "metadata": md}
        return self.view(row)
