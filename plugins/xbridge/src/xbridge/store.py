"""XBridge 自身状态的 SQLite 持久化（不写原生引擎的存储）。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from . import faults
from .errors import XBError
from .util import dumps, now_iso

SCHEMA_VERSION = 2

TERMINAL_STATES = ("completed", "failed", "cancelled", "rejected", "abandoned")
UNKNOWN_STATES = ("delivery_unknown", "outcome_unknown")
ACTIVE_STATES = ("opening", "dispatching", "native_queued", "reconciling", "running", "waiting_permission")
CANCELLING = ("requested", "sent", "unconfirmed")
DELIVERY_RANK = {"not_sent": 0, "intent": 1, "written": 2, "acknowledged": 3}

DDL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS instances (
  instance_id TEXT PRIMARY KEY, pid INTEGER NOT NULL, started_at TEXT NOT NULL,
  ended_at TEXT, end_reason TEXT);
CREATE TABLE IF NOT EXISTS commands (
  client_id TEXT NOT NULL, request_id TEXT NOT NULL, action TEXT NOT NULL, digest TEXT NOT NULL,
  job_id TEXT, receipt TEXT NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY (client_id, request_id));
CREATE TABLE IF NOT EXISTS sessions (
  session_id TEXT PRIMARY KEY, engine TEXT NOT NULL, profile TEXT NOT NULL, workspace TEXT NOT NULL,
  native_session_id TEXT, origin TEXT NOT NULL,
  controller_id TEXT NOT NULL, controller_epoch INTEGER NOT NULL,
  frozen_reason TEXT, frozen_job_id TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS sessions_native ON sessions(engine, profile, native_session_id);
CREATE TABLE IF NOT EXISTS session_models (
  session_id TEXT PRIMARY KEY REFERENCES sessions(session_id), model TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
  job_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, client_id TEXT NOT NULL, request_id TEXT NOT NULL,
  engine TEXT NOT NULL, profile TEXT NOT NULL, workspace TEXT NOT NULL, access TEXT NOT NULL,
  prompt TEXT NOT NULL, prompt_sha256 TEXT NOT NULL, resume_of TEXT,
  submit_epoch INTEGER NOT NULL, queue_order INTEGER NOT NULL,
  state TEXT NOT NULL, delivery TEXT NOT NULL, cancel_state TEXT NOT NULL DEFAULT 'none',
  cancel_epoch INTEGER, hold_reason TEXT, current_attempt TEXT, error TEXT,
  last_seq INTEGER NOT NULL DEFAULT 0, last_native_at TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, ended_at TEXT);
CREATE INDEX IF NOT EXISTS jobs_session ON jobs(session_id, queue_order);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
CREATE TABLE IF NOT EXISTS attempts (
  attempt_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, session_id TEXT NOT NULL, connection_id TEXT,
  native_session_id TEXT, rpc_id TEXT, native_turn_id TEXT,
  delivery TEXT NOT NULL, outcome TEXT, intent_at TEXT, written_at TEXT, acked_at TEXT,
  created_at TEXT NOT NULL, ended_at TEXT);
CREATE INDEX IF NOT EXISTS attempts_job ON attempts(job_id);
CREATE TABLE IF NOT EXISTS connections (
  connection_id TEXT PRIMARY KEY, instance_id TEXT NOT NULL, engine TEXT NOT NULL, profile TEXT NOT NULL,
  host_key TEXT NOT NULL, protocol TEXT NOT NULL, pid INTEGER, proc_start TEXT, argv TEXT NOT NULL,
  engine_path TEXT, handshake TEXT, opened_at TEXT NOT NULL, closed_at TEXT, close_reason TEXT);
CREATE TABLE IF NOT EXISTS events (
  job_id TEXT NOT NULL, seq INTEGER NOT NULL, attempt_id TEXT, kind TEXT NOT NULL, source TEXT NOT NULL,
  ts TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (job_id, seq));
CREATE TABLE IF NOT EXISTS results (
  job_id TEXT PRIMARY KEY, attempt_id TEXT, native_status TEXT, stop_reason TEXT, text TEXT,
  tools TEXT, permissions TEXT, completeness TEXT NOT NULL, evidence TEXT, gaps TEXT, error TEXT,
  updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS control_log (
  session_id TEXT NOT NULL, epoch INTEGER NOT NULL, controller_id TEXT NOT NULL, previous_id TEXT,
  reason TEXT NOT NULL, request_id TEXT, ts TEXT NOT NULL, PRIMARY KEY (session_id, epoch));
"""

NATIVE_SOURCES = ("live", "reconcile")


def _enc(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return dumps(value)
    return value


class Store:
    """单写者存储：写入只由服务进行；服务未运行时 CLI 只读打开。"""

    def __init__(self, path: Path, *, readonly: bool = False) -> None:
        self.path = Path(path)
        if readonly and not self.path.exists():
            raise XBError("not_found", "no XBridge state exists yet", next_step="submit a job first")
        self.db = sqlite3.connect(str(self.path), isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.readonly = readonly
        self._depth = 0
        self._pending: list[dict[str, Any]] = []
        self.on_commit: Callable[[list[dict[str, Any]]], None] | None = None
        if not readonly:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self._migrate()
        else:
            self.db.execute("PRAGMA query_only=ON")

    def close(self) -> None:
        self.db.close()

    # -- 事务 -----------------------------------------------------------
    @contextmanager
    def tx(self) -> Iterator[None]:
        if self._depth == 0:
            self.db.execute("BEGIN IMMEDIATE")
        self._depth += 1
        try:
            yield
        except BaseException:
            self._depth -= 1
            if self._depth == 0:
                self._pending.clear()
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        self._depth -= 1
        if self._depth == 0:
            try:
                self.db.execute("COMMIT")
            except BaseException:
                self._pending.clear()
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            events, self._pending = self._pending, []
            if events and self.on_commit:
                self.on_commit(events)

    def _migrate(self) -> None:
        version = self.schema_version()
        if version is not None and version > SCHEMA_VERSION:
            raise XBError(
                "storage_failure",
                f"state schema {version} is newer than this XBridge ({SCHEMA_VERSION})",
                next_step="run the XBridge version that wrote this state",
            )
        self.db.executescript(DDL)
        # v1 的持久任务保持原派送方式。只由持有服务锁的写端迁移。
        with self.tx():
            if version in (None, 1):
                for column in (
                    "route TEXT NOT NULL DEFAULT 'direct'", "client_message_id TEXT",
                    "queued_submission_id TEXT", "branch TEXT", "parent_job TEXT", "native_home TEXT",
                ):
                    self.db.execute(f"ALTER TABLE jobs ADD COLUMN {column}")
                self.db.execute("CREATE UNIQUE INDEX message_identity ON jobs(client_message_id)")
                self.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('schema_version',?)", (str(SCHEMA_VERSION),))

    def schema_version(self) -> int | None:
        try:
            row = self.db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        except sqlite3.Error:
            return None
        return int(row["value"]) if row else None

    # -- 通用辅助 ---------------------------------------------------------
    def _one(self, sql: str, args: tuple = ()) -> dict[str, Any] | None:
        row = self.db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def _all(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def _update(self, table: str, key_col: str, key: Any, fields: dict[str, Any]) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(
            f"UPDATE {table} SET {cols} WHERE {key_col}=?",
            (*(_enc(v) for v in fields.values()), key),
        )

    # -- 服务实例 ---------------------------------------------------------
    def register_instance(self, instance_id: str, pid: int) -> None:
        with self.tx():
            self.db.execute(
                "INSERT INTO instances(instance_id, pid, started_at) VALUES(?,?,?)",
                (instance_id, pid, now_iso()),
            )

    def unfinished_instances(self, current: str) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM instances WHERE ended_at IS NULL AND instance_id != ?", (current,)
        )

    def end_instance(self, instance_id: str, reason: str) -> None:
        with self.tx():
            self.db.execute(
                "UPDATE instances SET ended_at=?, end_reason=? WHERE instance_id=? AND ended_at IS NULL",
                (now_iso(), reason, instance_id),
            )

    def latest_instance(self) -> dict[str, Any] | None:
        return self._one("SELECT * FROM instances ORDER BY started_at DESC LIMIT 1")

    # -- 命令去重 ---------------------------------------------------------
    def get_command(self, client_id: str, request_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM commands WHERE client_id=? AND request_id=?", (client_id, request_id)
        )

    def insert_command(
        self, client_id: str, request_id: str, action: str, digest: str, job_id: str | None, receipt: dict
    ) -> None:
        self.db.execute(
            "INSERT INTO commands(client_id, request_id, action, digest, job_id, receipt, created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (client_id, request_id, action, digest, job_id, dumps(receipt), now_iso()),
        )

    # -- 会话 -----------------------------------------------------------
    def create_session(
        self,
        session_id: str,
        *,
        engine: str,
        profile: str,
        workspace: str,
        controller_id: str,
        native_session_id: str | None = None,
        origin: str = "created",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        ts = now_iso()
        self.db.execute(
            "INSERT INTO sessions(session_id, engine, profile, workspace, native_session_id, origin,"
            " controller_id, controller_epoch, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (session_id, engine, profile, workspace, native_session_id, origin, controller_id, 1, ts, ts),
        )
        self.db.execute(
            "INSERT INTO control_log(session_id, epoch, controller_id, previous_id, reason, request_id, ts)"
            " VALUES(?,?,?,?,?,?,?)",
            (session_id, 1, controller_id, None, origin, request_id, ts),
        )
        return self.get_session(session_id)  # type: ignore[return-value]

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM sessions WHERE session_id=?", (session_id,))

    def selected_model(self, sid: str) -> str | None:
        row = self._one("SELECT model FROM session_models WHERE session_id=?", (sid,))
        return row["model"] if row else None

    def last_open(self, engine: str, profile: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT e.ts,e.data FROM events e JOIN jobs j ON j.job_id=e.job_id"
            " WHERE j.engine=? AND j.profile=? AND e.kind='session.opened' ORDER BY e.rowid DESC LIMIT 1",
            (engine, profile),
        )

    def find_session_by_native(self, engine: str, profile: str, native_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM sessions WHERE engine=? AND profile=? AND native_session_id=?"
            " ORDER BY created_at LIMIT 1",
            (engine, profile, native_id),
        )

    def update_session(self, session_id: str, **fields: Any) -> None:
        fields["updated_at"] = now_iso()
        self._update("sessions", "session_id", session_id, fields)

    def transfer_control(
        self, session_id: str, expect_epoch: int, controller_id: str, request_id: str | None
    ) -> int | None:
        sess = self.get_session(session_id)
        if sess is None:
            return None
        cur = self.db.execute(
            "UPDATE sessions SET controller_id=?, controller_epoch=controller_epoch+1, updated_at=?"
            " WHERE session_id=? AND controller_epoch=?",
            (controller_id, now_iso(), session_id, expect_epoch),
        )
        if cur.rowcount != 1:
            return None
        new_epoch = expect_epoch + 1
        self.db.execute(
            "INSERT INTO control_log(session_id, epoch, controller_id, previous_id, reason, request_id, ts)"
            " VALUES(?,?,?,?,?,?,?)",
            (session_id, new_epoch, controller_id, sess["controller_id"], "take_control", request_id, now_iso()),
        )
        return new_epoch

    def held_control_before(self, session_id: str, controller_id: str) -> bool:
        row = self._one(
            "SELECT 1 AS x FROM control_log WHERE session_id=? AND controller_id=? LIMIT 1",
            (session_id, controller_id),
        )
        return row is not None

    def frozen_sessions(self) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM sessions WHERE frozen_reason IS NOT NULL")

    # -- 任务 -----------------------------------------------------------
    def next_queue_order(self, session_id: str) -> int:
        row = self._one("SELECT MAX(queue_order) AS m FROM jobs WHERE session_id=?", (session_id,))
        return int(row["m"] or 0) + 1 if row else 1

    def promote(self, job: dict[str, Any]) -> None:
        # 保留完整的历史顺序，只在还没发出的任务之间轮换序号。
        pending = self.queued_jobs(job["session_id"])
        order = job["queue_order"]
        for other in reversed(pending):
            if other["queue_order"] < order:
                self.update_job(other["job_id"], queue_order=order)
                order = other["queue_order"]
        self.update_job(job["job_id"], queue_order=order)

    def update_receipt(self, client_id: str, request_id: str, receipt: dict[str, Any]) -> None:
        self.db.execute("UPDATE commands SET receipt=? WHERE client_id=? AND request_id=?",
                        (dumps(receipt), client_id, request_id))

    def insert_job(self, job: dict[str, Any]) -> None:
        ts = now_iso()
        job = {**job, "created_at": ts, "updated_at": ts}
        cols = ", ".join(job)
        marks = ", ".join("?" for _ in job)
        self.db.execute(f"INSERT INTO jobs({cols}) VALUES({marks})", tuple(_enc(v) for v in job.values()))

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM jobs WHERE job_id=?", (job_id,))

    def bound_home(self, sid: str) -> str | None:
        row = self._one("SELECT native_home FROM jobs WHERE session_id=? AND native_home IS NOT NULL LIMIT 1", (sid,))
        return row["native_home"] if row else None

    def reconciling_job(self, sid: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM jobs WHERE session_id=? AND state='reconciling' LIMIT 1", (sid,))

    def steer_writes(self, jid: str) -> int:
        return len(self.find_events(jid, "steer.written"))

    def update_job(self, job_id: str, **fields: Any) -> None:
        fields["updated_at"] = now_iso()
        self._update("jobs", "job_id", job_id, fields)

    def first_queued_job(self, session_id: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM jobs WHERE session_id=? AND state='queued' ORDER BY queue_order LIMIT 1",
            (session_id,),
        )

    def blocking_job(self, job: dict[str, Any]) -> dict[str, Any] | None:
        """返回阻塞当前队列项、需要调用者处理的前序任务。"""
        return self._one(
            "SELECT job_id FROM jobs WHERE session_id=? AND queue_order<? AND ("
            " (state='waiting_permission' AND cancel_state NOT IN ('requested','sent')) OR (state='queued' AND hold_reason IS NOT NULL)"
            " OR (state IN ('dispatching','native_queued','reconciling','running') AND cancel_state='unconfirmed'))"
            " ORDER BY queue_order LIMIT 1",
            (job["session_id"], job["queue_order"]),
        )

    def queued_jobs(self, session_id: str) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM jobs WHERE session_id=? AND state='queued' ORDER BY queue_order", (session_id,)
        )

    def jobs_in_states(self, states: tuple[str, ...]) -> list[dict[str, Any]]:
        marks = ",".join("?" for _ in states)
        return self._all(f"SELECT * FROM jobs WHERE state IN ({marks}) ORDER BY created_at", states)

    def branch_origin(self, session_id: str) -> dict[str, Any] | None:
        # 只有创建分支或交接的任务带 branch，后续任务在队列中调序也不改变来源。
        return self._one(
            "SELECT job_id,branch,state,delivery FROM jobs WHERE session_id=? AND branch IS NOT NULL LIMIT 1",
            (session_id,),
        )

    def session_jobs(self, session_id: str) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM jobs WHERE session_id=? ORDER BY queue_order", (session_id,))

    def list_jobs(self, client_id: str | None, limit: int = 20) -> list[dict[str, Any]]:
        if client_id:
            return self._all(
                "SELECT * FROM jobs WHERE client_id=? ORDER BY created_at DESC LIMIT ?", (client_id, limit)
            )
        return self._all("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,))

    def job_counts(self) -> dict[str, int]:
        return {r["state"]: r["n"] for r in self._all("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state")}

    # -- 执行尝试 ---------------------------------------------------------
    def insert_attempt(self, attempt: dict[str, Any]) -> None:
        attempt = {**attempt, "created_at": now_iso()}
        cols = ", ".join(attempt)
        marks = ", ".join("?" for _ in attempt)
        self.db.execute(
            f"INSERT INTO attempts({cols}) VALUES({marks})", tuple(_enc(v) for v in attempt.values())
        )

    def get_attempt(self, attempt_id: str | None) -> dict[str, Any] | None:
        if not attempt_id:
            return None
        return self._one("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,))

    def update_attempt(self, attempt_id: str, **fields: Any) -> None:
        self._update("attempts", "attempt_id", attempt_id, fields)

    def session_turn_ids(self, session_id: str) -> list[str]:
        rows = self._all(
            "SELECT native_turn_id FROM attempts WHERE session_id=? AND native_turn_id IS NOT NULL", (session_id,)
        )
        return [r["native_turn_id"] for r in rows]

    def attempts_for_job(self, job_id: str) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM attempts WHERE job_id=? ORDER BY created_at", (job_id,))

    # -- 事件 -----------------------------------------------------------
    def append_event(
        self,
        job_id: str,
        kind: str,
        data: dict[str, Any] | None = None,
        *,
        source: str = "service",
        attempt_id: str | None = None,
    ) -> dict[str, Any]:
        if faults.value("store_fail_event") == kind:
            raise sqlite3.OperationalError("injected storage failure (XBRIDGE_FAULTS)")
        with self.tx():
            row = self.db.execute("SELECT last_seq FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise XBError("not_found", f"job {job_id} not found")
            seq = int(row["last_seq"]) + 1
            ts = now_iso()
            payload = data or {}
            self.db.execute(
                "INSERT INTO events(job_id, seq, attempt_id, kind, source, ts, data) VALUES(?,?,?,?,?,?,?)",
                (job_id, seq, attempt_id, kind, source, ts, dumps(payload)),
            )
            if source in NATIVE_SOURCES:
                self.db.execute(
                    "UPDATE jobs SET last_seq=?, last_native_at=?, updated_at=? WHERE job_id=?",
                    (seq, ts, ts, job_id),
                )
            else:
                self.db.execute("UPDATE jobs SET last_seq=?, updated_at=? WHERE job_id=?", (seq, ts, job_id))
            event = {
                "job_id": job_id,
                "seq": seq,
                "attempt_id": attempt_id,
                "kind": kind,
                "source": source,
                "ts": ts,
                "data": payload,
            }
            self._pending.append(event)
        return event

    def events_after(self, job_id: str, after: int, limit: int = 500) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT * FROM events WHERE job_id=? AND seq>? ORDER BY seq LIMIT ?", (job_id, after, limit)
        )
        out = []
        for r in rows:
            r["data"] = _loads(r["data"])
            out.append(r)
        return out

    def first_event_seq(self, job_id: str) -> int | None:
        row = self._one("SELECT MIN(seq) AS s FROM events WHERE job_id=?", (job_id,))
        return int(row["s"]) if row and row["s"] is not None else None

    def find_events(self, job_id: str, kind: str) -> list[dict[str, Any]]:
        rows = self._all("SELECT * FROM events WHERE job_id=? AND kind=? ORDER BY seq", (job_id, kind))
        for r in rows:
            r["data"] = _loads(r["data"])
        return rows

    def item_events_for_attempt(self, job_id: str, attempt_id: str) -> Iterator[tuple[str, dict[str, Any]]]:
        rows = self.db.execute(
            "SELECT kind, data FROM events WHERE job_id=? AND attempt_id=?"
            " AND kind IN ('item.started','item.completed') ORDER BY seq",
            (job_id, attempt_id),
        )
        for kind, raw in rows:
            yield kind, _loads(raw)

    def permissions_for_attempt(self, job_id: str, attempt_id: str) -> list[dict[str, Any]]:
        """按原顺序还原本次尝试的问答和审批记录，不重新发起请求。"""
        rows = self.db.execute(
            "SELECT kind, data FROM events WHERE job_id=? AND attempt_id=?"
            " AND kind IN ('permission.requested','permission.resolved','permission.auto_allowed','permission.auto_rejected')"
            " ORDER BY seq",
            (job_id, attempt_id),
        )
        records = []
        pending = {}
        for kind, raw in rows:
            data = _loads(raw)
            if kind == "permission.resolved":
                request = pending.pop(data.get("key"), None)
                if request is not None:
                    request.update(data)
            else:
                records.append(data)
                if kind == "permission.requested":
                    pending[data["key"]] = data
        return records

    # -- 结果 -----------------------------------------------------------
    def upsert_result(self, job_id: str, **fields: Any) -> None:
        fields["updated_at"] = now_iso()
        existing = self._one("SELECT job_id FROM results WHERE job_id=?", (job_id,))
        if existing:
            self._update("results", "job_id", job_id, fields)
        else:
            fields = {"job_id": job_id, **fields}
            fields.setdefault("completeness", "missing")
            cols = ", ".join(fields)
            marks = ", ".join("?" for _ in fields)
            self.db.execute(
                f"INSERT INTO results({cols}) VALUES({marks})", tuple(_enc(v) for v in fields.values())
            )

    def get_result(self, job_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM results WHERE job_id=?", (job_id,))

    # -- 原生连接 ---------------------------------------------------------
    def insert_connection(self, conn: dict[str, Any]) -> None:
        conn = {**conn, "opened_at": now_iso()}
        cols = ", ".join(conn)
        marks = ", ".join("?" for _ in conn)
        with self.tx():
            self.db.execute(
                f"INSERT INTO connections({cols}) VALUES({marks})", tuple(_enc(v) for v in conn.values())
            )

    def update_connection(self, connection_id: str, **fields: Any) -> None:
        with self.tx():
            self._update("connections", "connection_id", connection_id, fields)

    def open_connections(self) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM connections WHERE closed_at IS NULL")

    def connections_for(self, engine: str | None = None) -> list[dict[str, Any]]:
        if engine:
            return self._all("SELECT * FROM connections WHERE engine=? ORDER BY opened_at", (engine,))
        return self._all("SELECT * FROM connections ORDER BY opened_at")

    def last_handshake(self, engine: str, profile: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM connections WHERE engine=? AND profile=? AND handshake IS NOT NULL"
            " ORDER BY opened_at DESC LIMIT 1",
            (engine, profile),
        )


def _loads(raw: str) -> Any:
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {}
