"""任务与事件共用一个 SQLite 文件。事件号同时用于 SSE 续读和历史详情排序。"""
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _birth_ms(handle=None):
    """Windows 会复用 PID，创建时间可区分同一编号的新进程。"""
    if os.name != "nt":
        return None
    import pywintypes
    import win32api
    import win32process
    try:
        handle = win32api.GetCurrentProcess() if handle is None else handle
        return round(win32process.GetProcessTimes(handle)["CreationTime"].timestamp() * 1000)
    except pywintypes.error:
        return None


def _exited(pid, birth_ms=None):
    """只在原网页进程已确定退出时收尾，权限不足或身份不明时不推断。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        import pywintypes
        import win32api
        import win32con
        import win32event
        try:
            access = win32con.SYNCHRONIZE | win32con.PROCESS_QUERY_LIMITED_INFORMATION
            handle = win32api.OpenProcess(access, False, pid)
        except pywintypes.error as exc:
            return exc.winerror == 87
        try:
            if win32event.WaitForSingleObject(handle, 0) == win32event.WAIT_OBJECT_0:
                return True
            current = _birth_ms(handle)
            return birth_ms is not None and current is not None and current != birth_ms
        finally:
            handle.Close()
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    return False


class TraceStore:
    def __init__(self, db_path=None):
        self.path = Path(db_path or os.getenv("RISK_DB_PATH", "var/tasks.sqlite3"))
        self.path.parent.mkdir(exist_ok=True, parents=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tasks (
                    trace_id TEXT PRIMARY KEY, inputs TEXT NOT NULL DEFAULT '{}',
                    model TEXT, plan TEXT, status TEXT NOT NULL DEFAULT 'running',
                    result TEXT, report_path TEXT, elapsed_ms INTEGER, tokens INTEGER,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS web_submissions (
                    request_id TEXT PRIMARY KEY, trace_id TEXT UNIQUE NOT NULL REFERENCES tasks(trace_id)
                    ON DELETE CASCADE, fingerprint TEXT NOT NULL, owner_pid INTEGER NOT NULL, owner_birth_ms INTEGER
                );
                CREATE TABLE IF NOT EXISTS trace_events (
                    event_id INTEGER PRIMARY KEY, trace_id TEXT NOT NULL REFERENCES tasks(trace_id),
                    event_type TEXT NOT NULL, status TEXT NOT NULL, step_index INTEGER,
                    service TEXT, tool TEXT, data_id TEXT, summary TEXT, elapsed_ms INTEGER,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_by_trace ON trace_events(trace_id, event_id);
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def start_task(self, trace_id, inputs: dict, model=None):
        stamp = now()
        with self.connect() as db:
            queued = db.execute("""UPDATE tasks SET status='running',updated_at=?
                                   WHERE trace_id=? AND status='queued' AND model IS ?""",
                                (stamp, trace_id, model))
            if queued.rowcount:
                return
            db.execute("""INSERT INTO tasks(trace_id,inputs,model,created_at,updated_at)
                          VALUES(?,?,?,?,?)""", (trace_id, encode(inputs), model, stamp, stamp))

    def close_interrupted(self):
        with self.connect() as db:
            rows = db.execute("""SELECT trace_id, owner_pid, owner_birth_ms
                                 FROM web_submissions JOIN tasks USING(trace_id)
                                 WHERE status IN ('queued','running')""").fetchall()
            for trace_id, pid, birth in rows:
                if not _exited(pid, birth):
                    continue
                stamp = now()
                reason = "原网页服务进程已退出，分析中断。"
                updated = db.execute("""UPDATE tasks SET status='failed',result=?,updated_at=?
                                        WHERE trace_id=? AND status IN ('queued','running')""",
                                     (encode({"error": reason}), stamp, trace_id))
                if updated.rowcount:
                    db.execute("""INSERT INTO trace_events(trace_id,event_type,status,summary,created_at)
                                  VALUES(?,'task','failed',?,?)""", (trace_id, reason, stamp))

    def submission(self, request_id):
        with self.connect() as db:
            row = db.execute("SELECT trace_id,fingerprint FROM web_submissions WHERE request_id=?",
                             (request_id,)).fetchone()
            return dict(row) if row else None

    def queue_task(self, trace_id, inputs, model, *, submission=None):
        stamp = now()
        with self.connect() as db:
            if submission:
                db.execute("BEGIN IMMEDIATE")
                old = db.execute("SELECT trace_id,fingerprint FROM web_submissions WHERE request_id=?",
                                 (submission[0],)).fetchone()
                if old:
                    return dict(old)
            db.execute("""INSERT INTO tasks(trace_id,inputs,model,status,created_at,updated_at)
                          VALUES(?,?,?,'queued',?,?)""", (trace_id, encode(inputs), model, stamp, stamp))
            if submission:
                db.execute("INSERT INTO web_submissions VALUES(?,?,?,?,?)",
                           (submission[0], trace_id, submission[1], os.getpid(), _birth_ms()))

    def save_plan(self, trace_id, plan: list):
        with self.connect() as db:
            db.execute("UPDATE tasks SET plan=?,updated_at=? WHERE trace_id=?",
                       (encode(plan), now(), trace_id))

    def event(self, trace_id, event_type, status, *, step_index=None, service=None, tool=None,
              data_id=None, summary=None, elapsed_ms=None):
        stamp = now()
        with self.connect() as db:
            db.execute("""INSERT INTO tasks(trace_id,created_at,updated_at) VALUES(?,?,?)
                          ON CONFLICT(trace_id) DO UPDATE SET updated_at=excluded.updated_at""",
                       (trace_id, stamp, stamp))
            cursor = db.execute("""INSERT INTO trace_events(trace_id,event_type,status,step_index,
                                   service,tool,data_id,summary,elapsed_ms,created_at)
                                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                                (trace_id, event_type, status, step_index, service, tool,
                                 data_id, summary, elapsed_ms, stamp))
            return cursor.lastrowid

    def finish_task(self, trace_id, status, *, report_path=None, result=None, elapsed_ms=None, tokens=None):
        with self.connect() as db:
            db.execute("""UPDATE tasks SET status=?,report_path=?,result=?,elapsed_ms=?,tokens=?,
                          updated_at=? WHERE trace_id=?""",
                       (status, report_path, encode(result), elapsed_ms, tokens, now(), trace_id))

    def get_task(self, trace_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM tasks WHERE trace_id=?", (trace_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        for field in ("inputs", "plan", "result"):
            if item[field] is not None:
                item[field] = json.loads(item[field])
        return item

    def events(self, trace_id, after=0):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM trace_events WHERE trace_id=? AND event_id>? ORDER BY event_id",
                (trace_id, after))]

    def status(self, trace_id):
        with self.connect() as db:
            row = db.execute("SELECT status FROM tasks WHERE trace_id=?", (trace_id,)).fetchone()
            return row["status"] if row else None

    def recent(self, limit=50):
        with self.connect() as db:
            rows = db.execute(
                """SELECT trace_id,status,model,created_at,updated_at,report_path,inputs,elapsed_ms,tokens,
                          json_extract(result,'$.model') AS result_model,
                          (coalesce(json_extract(result,'$.risk.simulation.degraded'),0)
                           OR coalesce(json_extract(result,'$.risk.portfolio.degraded'),0)
                           OR coalesce(json_extract(result,'$.risk.scenario.degraded'),0)
                           OR (json_type(result,'$.risk.workbench')='object'
                               AND json_array_length(result,'$.risk.quality_flags')>0)) AS degraded
                   FROM tasks WHERE inputs!='{}' ORDER BY created_at DESC, trace_id LIMIT ?""",
                (max(1, min(500, limit)),))
            return [{**dict(row), "inputs": json.loads(row["inputs"]), "degraded": bool(row["degraded"])}
                    for row in rows]
