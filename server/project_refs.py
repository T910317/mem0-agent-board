"""專案單號只保存已發號的身分，不保存內文，也不從讀取結果補發。"""
import contextlib
import datetime as dt
import re
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import NamedTuple

PROJECT = r"(?!local_)[a-z0-9][a-z0-9._-]{0,59}"
CODE = re.compile(rf"({PROJECT})[#~]([a-f0-9]{{6,32}})", re.ASCII | re.IGNORECASE)
KINDS = ("decision", "note", "message", "status")


def parse(value):
    match = CODE.fullmatch(value.strip())
    if match:
        return tuple(part.lower() for part in match.groups())


def utc(value):
    try:
        when = dt.datetime.fromisoformat(str(value))
        return (when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)).astimezone(dt.timezone.utc)
    except (ValueError, OverflowError):
        return None


class Binding(NamedTuple):
    mid: str
    project: str
    kind: str
    created: str
    code: str

    @property
    def label(self):
        return f"{self.project}#{self.code}"

    def matches(self, row):
        return identity(row) == self[:4]

    def fields(self):
        # 留言的 ref 是寄件人所附的參考資料。
        return {"display_ref" if self.kind == "message" else "ref": self.label,
                "board_url": f"/board/r/{self.project}/{self.code}"}


def identity(row):
    if not isinstance(row, dict) or not isinstance(row.get("metadata"), dict):
        return None
    mid, md = row.get("id"), row["metadata"]
    project, kind = md.get("project"), md.get("type")
    if not isinstance(project, str) or not re.fullmatch(PROJECT, project) or kind not in KINDS:
        return None
    if not isinstance(mid, str) or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", mid):
        return None
    created = utc(row.get("created_at"))
    if created is not None:
        return mid, project, kind, created.isoformat()


class Registry:
    """首次建表須有一次性許可。索引、標記任一遺失時不從當前資料重建。"""
    def __init__(self, path):
        path = Path(path).absolute()
        marker = path.with_name(path.name + ".initialized")
        token = path.with_name(path.name + ".allow-init")
        if not path.exists() and not marker.exists() and token.is_file():
            token.unlink()  # 只有成功取走許可的程序可以建立檔案
            stamp = str(uuid.uuid4())
            path.touch(exist_ok=False)
            with contextlib.closing(sqlite3.connect(path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE registry (stamp TEXT PRIMARY KEY)")
                db.execute("INSERT INTO registry VALUES (?)", (stamp,))
                db.execute("""CREATE TABLE bindings (
                    mid TEXT PRIMARY KEY, project TEXT NOT NULL, kind TEXT NOT NULL,
                    created TEXT NOT NULL, code TEXT NOT NULL, digits TEXT NOT NULL,
                    UNIQUE (project, code), UNIQUE (project, digits))""")
            with marker.open("x", encoding="ascii") as file:
                file.write(stamp)
        stamp = marker.read_text(encoding="ascii")
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1,
                                  check_same_thread=False)
        try:
            if self.db.execute("SELECT stamp FROM registry").fetchall() != [(stamp,)]:
                raise ValueError("短碼索引與啟用標記不符")
        except Exception:
            self.db.close()
            raise

    def close(self):
        with self.lock:
            self.db.close()

    def _find(self, clause, args):
        row = self.db.execute("SELECT mid,project,kind,created,code FROM bindings WHERE " + clause,
                              args).fetchone()
        return Binding(*row) if row else None

    def lookup(self, project, code):
        with self.lock:
            return self._find("project=? AND code=?", (project, code))

    def project(self, name):
        with self.lock:
            rows = self.db.execute("SELECT mid,project,kind,created,code FROM bindings "
                                   "WHERE project=? ORDER BY code", (name,))
            return [Binding(*row) for row in rows]

    def for_row(self, row):
        key = identity(row)
        if key:
            with self.lock:
                old = self._find("mid=?", (key[0],))
                return old if old and old.matches(row) else None

    def issue(self, row):
        key = identity(row)
        if not key:
            return None
        mid, project, _, _ = key
        digits = mid.replace("-", "")
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            old = self._find("mid=?", (mid,))
            if old:
                return old if old.matches(row) else None
            # 比對先前每筆的完整 UUID 前綴，即使舊筆已刪除或只用了更短的碼。
            peers = self.db.execute("SELECT digits FROM bindings WHERE project=? AND digits GLOB ?",
                                    (project, digits[:6] + "*"))
            size = 6
            for (other,) in peers:
                while digits[:size] == other[:size]:
                    size += 1
                    if size > len(digits):
                        raise ValueError("重複的單號身分")
            binding = Binding(*key, digits[:size])
            self.db.execute("INSERT INTO bindings VALUES (?,?,?,?,?,?)", (*binding, digits))
            return binding
