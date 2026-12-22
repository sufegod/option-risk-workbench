"""报告问答独立存储。每次提交只在短事务内占用写锁，等待模型时不持锁。"""
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path


class StoreError(Exception):
    """只包含可向页面展示的提示。"""


def _now():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _create_schema(db):
    # 与问题提交一起提交或回滚，已有库缺表时不重建，避免遗失去重记录。
    db.execute("""CREATE TABLE qa_seen (digest BLOB PRIMARY KEY) WITHOUT ROWID""")
    db.execute("""CREATE TABLE qa_messages (
        sequence INTEGER PRIMARY KEY,
        trace_id TEXT NOT NULL, request_id TEXT NOT NULL,
        question TEXT NOT NULL, quote TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'answered', 'failed')),
        answer TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '', actual_model TEXT, usage TEXT, elapsed_ms INTEGER,
        created_at TEXT NOT NULL, finished_at TEXT,
        UNIQUE(trace_id, request_id)
    )""")
    db.execute("CREATE INDEX qa_history ON qa_messages(trace_id, sequence)")


class QAStore:
    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def _connect(self, mode):
        try:
            if mode == "rwc":
                self.path.parent.mkdir(parents=True, exist_ok=True)
            else:
                # 首次回看不创建文件。无权读取、文件损坏等情况不能按空记录处理。
                try:
                    self.path.stat()
                except FileNotFoundError:
                    yield None
                    return
            url = self.path.absolute().as_uri() + "?mode=" + mode
            with closing(sqlite3.connect(url, uri=True, timeout=0.5)) as db, db:
                db.row_factory = sqlite3.Row
                if mode != "ro":
                    db.execute("PRAGMA secure_delete=ON")
                    db.execute("BEGIN IMMEDIATE")
                    if mode == "rwc" and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                        _create_schema(db)
                yield db
        except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
            if mode == "ro":
                raise StoreError("问答记录暂时无法读取。") from None
            raise StoreError("问答记录暂时无法写入。") from None

    def rows(self, trace_id: str) -> list[dict]:
        with self._connect("ro") as db:
            if db is None:
                return []
            rows = db.execute("""SELECT request_id, question, quote, status, answer, detail,
                                 model, actual_model, usage, elapsed_ms, created_at, finished_at
                                 FROM qa_messages WHERE trace_id=? ORDER BY sequence""", (trace_id,))
            return [dict(row) | {"usage": json.loads(row["usage"]) if row["usage"] else None}
                    for row in rows]

    def begin(self, trace_id: str, request_id: str, question: str, quote: str = "") -> bool:
        """只有成功提交问题的调用方可以发起模型请求。"""
        with self._connect("rwc") as db:
            key = sha256(json.dumps([trace_id, request_id], separators=(",", ":")).encode()).digest()
            inserted = db.execute("INSERT INTO qa_seen VALUES (?) ON CONFLICT(digest) DO NOTHING", (key,))
            if not inserted.rowcount:
                return False
            db.execute("""INSERT INTO qa_messages(trace_id, request_id, question, quote, created_at)
                          VALUES (?, ?, ?, ?, ?)""", (trace_id, request_id, question, quote, _now()))
            return True

    def finish(self, trace_id: str, request_id: str, *, answer="", detail="", model="",
               actual_model=None, usage=None, elapsed_ms=0) -> bool:
        """补存只更新原请求。已结束或已清理的请求不能被重写。"""
        with self._connect("rw") as db:
            if db is None:
                return False
            counts = json.dumps(usage, ensure_ascii=False, allow_nan=False) if usage is not None else None
            result = db.execute("""UPDATE qa_messages
                SET status=?, answer=?, detail=?, model=?, actual_model=?, usage=?, elapsed_ms=?, finished_at=?
                WHERE trace_id=? AND request_id=? AND status='pending'""",
                ("failed" if detail else "answered", answer, detail, model, actual_model, counts,
                 elapsed_ms, _now(), trace_id, request_id))
            return bool(result.rowcount)

    def clear(self, trace_id: str) -> None:
        """仅保留无问答内容的去重摘要，防止迟到的提交重建同号问题。"""
        with self._connect("rw") as db:
            if db is not None:
                db.execute("DELETE FROM qa_messages WHERE trace_id=?", (trace_id,))
