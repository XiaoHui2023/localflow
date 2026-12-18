from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .models import (
    TERMINAL_STATES,
    EventRecord,
    StopStrategy,
    TaskCreate,
    TaskDraft,
    TaskRecord,
    TaskState,
    TaskStatus,
)
from .variables import VariableResolver

logger = logging.getLogger(__name__)
TERMINAL_LOGS = """ended_at IS NOT NULL
    AND state IN ('succeeded','failed','cancelled','lost')"""
ACTIVE_TASKS = "state IN ('queued','starting','running','stopping')"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
 id TEXT PRIMARY KEY, state TEXT NOT NULL, name TEXT NOT NULL, working_directory TEXT NOT NULL,
 command_json TEXT NOT NULL, labels_json TEXT NOT NULL, mutex_keys_json TEXT NOT NULL,
 custom_json TEXT NOT NULL, template TEXT, plugin_snapshot_json TEXT NOT NULL,
 stop_json TEXT,
 created_at TEXT NOT NULL, started_at TEXT, ended_at TEXT, exit_code INTEGER, pid INTEGER,
 executor_ref TEXT, interrupt_stage TEXT, blocked_by_json TEXT NOT NULL DEFAULT '[]',
 blocked_keys_json TEXT NOT NULL DEFAULT '[]',
 log_size INTEGER NOT NULL DEFAULT 0, started_monotonic REAL, elapsed_seconds REAL
 ,status_key TEXT NOT NULL DEFAULT '', status_label TEXT NOT NULL DEFAULT '',
 status_tone TEXT NOT NULL DEFAULT 'neutral', status_finished INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS tasks_state_created ON tasks(state, created_at, id);
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, kind TEXT NOT NULL,
 at TEXT NOT NULL, data_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_task ON events(task_id, id);
CREATE TABLE IF NOT EXISTS acknowledgements (
 task_id TEXT NOT NULL, viewer TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY(task_id, viewer)
);
CREATE TABLE IF NOT EXISTS idempotency (
 actor TEXT NOT NULL, route TEXT NOT NULL, key TEXT NOT NULL, response_json TEXT NOT NULL,
 created_at TEXT NOT NULL, PRIMARY KEY(actor, route, key)
);
CREATE TABLE IF NOT EXISTS nonces (
 nonce TEXT PRIMARY KEY, generation INTEGER NOT NULL, expires_at TEXT NOT NULL, consumed_at TEXT
);
CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS batches (
 id TEXT PRIMARY KEY, template TEXT NOT NULL, values_json TEXT NOT NULL, created_at TEXT NOT NULL,
 configuration_path TEXT
);
CREATE TABLE IF NOT EXISTS batch_tasks (
 batch_id TEXT NOT NULL REFERENCES batches(id), task_id TEXT NOT NULL REFERENCES tasks(id),
 sequence INTEGER NOT NULL, PRIMARY KEY(batch_id, task_id)
);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat()


class HistoryCapacityError(RuntimeError):
    """Admission would leave too little space to record existing task results."""


class Store:
    def __init__(
        self,
        path: Path,
        database_max_bytes: int = 512 * 1024 * 1024,
        wal_max_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._page_size = int(self._db.execute("PRAGMA page_size").fetchone()[0])
        self._history_page_limit = max(database_max_bytes // self._page_size, 1)
        self._history_capacity_warning = False
        self._db.execute(f"PRAGMA journal_size_limit={max(wal_max_bytes, 0)}")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript(SCHEMA)
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(tasks)")}
        migrations = {
            "started_monotonic": "REAL",
            "elapsed_seconds": "REAL",
            "blocked_keys_json": "TEXT NOT NULL DEFAULT '[]'",
            "status_key": "TEXT NOT NULL DEFAULT ''",
            "status_label": "TEXT NOT NULL DEFAULT ''",
            "status_tone": "TEXT NOT NULL DEFAULT 'neutral'",
            "status_finished": "INTEGER NOT NULL DEFAULT 0",
            "stop_json": "TEXT",
            "log_cleanup": "TEXT",
        }
        for column, declaration in migrations.items():
            if column not in columns:
                self._db.execute(f"ALTER TABLE tasks ADD COLUMN {column} {declaration}")
        self._db.execute(
            f"""CREATE INDEX IF NOT EXISTS tasks_retained_logs ON tasks(ended_at, id)
            WHERE {TERMINAL_LOGS} AND (log_cleanup IS NULL OR log_cleanup='pending')"""
        )
        batch_columns = {row[1] for row in self._db.execute("PRAGMA table_info(batches)")}
        if "configuration_path" not in batch_columns:
            self._db.execute("ALTER TABLE batches ADD COLUMN configuration_path TEXT")
            for row in self._db.execute("SELECT id,values_json FROM batches").fetchall():
                request_values = json.loads(row["values_json"])
                configuration_path = request_values.get("configuration_path")
                if isinstance(configuration_path, str):
                    self._db.execute(
                        "UPDATE batches SET configuration_path=? WHERE id=?",
                        (configuration_path, row["id"]),
                    )
        self._db.execute(
            """CREATE INDEX IF NOT EXISTS batches_configuration_recent
            ON batches(configuration_path, created_at DESC)"""
        )
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS batch_tasks_by_task ON batch_tasks(task_id)"
        )
        self._migrate_legacy_runtime_seeds()
        # Allow schema upgrades even when an existing database is at its old cap.
        self._db.execute(f"PRAGMA max_page_count={self._history_page_limit}")

    def close(self) -> None:
        self._db.close()

    def _check_history_capacity_locked(self) -> None:
        pages = self._db.execute("PRAGMA page_count").fetchone()[0]
        reusable = self._db.execute("PRAGMA freelist_count").fetchone()[0]
        pending = self._db.execute(f"SELECT COUNT(*) FROM tasks WHERE {ACTIVE_TASKS}").fetchone()[0]
        # Keep room for terminal state, result fields and events of accepted jobs.
        base_reserve = max(self._history_page_limit // 20, 1024 * 1024 // self._page_size)
        free_pages = self._history_page_limit - pages + reusable
        reserve = base_reserve + pending * 8
        if free_pages < reserve * 2 and not self._history_capacity_warning:
            logger.warning("LocalFlow history database is approaching logging.database_mb")
        self._history_capacity_warning = free_pages < reserve * 2
        if free_pages < reserve:
            raise HistoryCapacityError

    def _allocate_deferred_locked(self, source: str, namespace: str) -> int:
        metadata_key = f"deferred:{source}:{namespace}"
        row = self._db.execute(
            "SELECT value FROM metadata WHERE key=?", (metadata_key,)
        ).fetchone()
        previous = int(row[0]) if row else 0
        if source == "monotonic_unix":
            value = max(int(time.time()), previous + 1)
        else:  # pragma: no cover - Pydantic rejects unsupported sources
            raise ValueError(f"unsupported deferred value source: {source}")
        self._db.execute(
            """INSERT INTO metadata(key,value) VALUES(?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            (metadata_key, str(value)),
        )
        return value

    def _migrate_legacy_runtime_seeds(self) -> None:
        """Freeze queued tasks written by the former starting-time seed contract."""

        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                rows = self._db.execute(
                    "SELECT id,command_json,custom_json FROM tasks WHERE state='queued'"
                ).fetchall()
                for row in rows:
                    custom = json.loads(row["custom_json"])
                    if custom.get("_runtime_seed") != "unix":
                        continue
                    seed = self._allocate_deferred_locked(
                        "monotonic_unix", "verification.seed"
                    )
                    resolver = VariableResolver([("deferred", {"seed": seed})])
                    command = [str(item) for item in resolver.resolve(json.loads(row["command_json"]))]
                    custom = resolver.resolve(custom)
                    custom.pop("_runtime_seed", None)
                    custom["seed"] = seed
                    self._db.execute(
                        "UPDATE tasks SET command_json=?,custom_json=? WHERE id=? AND state='queued'",
                        (json.dumps(command), json.dumps(custom), row["id"]),
                    )
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def _materialize_draft_locked(self, draft: TaskCreate) -> TaskCreate:
        """Resolve host-owned values before the enclosing enqueue transaction commits."""

        if not isinstance(draft, TaskDraft) or not draft.deferred_values:
            excluded = {"deferred_values"} if isinstance(draft, TaskDraft) else set()
            return TaskCreate.model_validate(draft.model_dump(exclude=excluded))
        allocated: dict[str, int] = {}
        for name, request in draft.deferred_values.items():
            allocated[name] = self._allocate_deferred_locked(
                request.source, request.namespace
            )

        resolver = VariableResolver([("deferred", allocated)])
        payload = draft.model_dump(exclude={"deferred_values"})
        for field in ("name", "working_directory", "command", "labels", "mutex_keys", "custom"):
            payload[field] = resolver.resolve(payload[field])
        payload["command"] = [str(item) for item in payload["command"]]
        custom = dict(payload["custom"])
        collisions = set(custom).intersection(allocated)
        if collisions:
            raise ValueError(
                f"deferred values collide with task custom fields: {sorted(collisions)}"
            )
        custom.update(allocated)
        payload["custom"] = custom
        return TaskCreate.model_validate(payload)

    def create_task(self, task_id: str, draft: TaskCreate) -> TaskRecord:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                draft = self._materialize_draft_locked(draft)
                task_status = self._display_status(draft.plugin_snapshot, TaskState.QUEUED)
                values = (
                    task_id,
                    TaskState.QUEUED,
                    draft.name,
                    draft.working_directory,
                    json.dumps(draft.command),
                    json.dumps(draft.labels),
                    json.dumps(draft.mutex_keys),
                    json.dumps(draft.custom),
                    draft.template,
                    json.dumps(draft.plugin_snapshot),
                    draft.stop.model_dump_json() if draft.stop else None,
                    _now(),
                    task_status.key,
                    task_status.label,
                    task_status.tone,
                    int(task_status.finished),
                )
                self._db.execute(
                    """INSERT INTO tasks(id,state,name,working_directory,command_json,labels_json,
                    mutex_keys_json,custom_json,template,plugin_snapshot_json,stop_json,created_at,
                    status_key,status_label,status_tone,status_finished)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    values,
                )
                self._add_event_locked(task_id, "task.queued", {"state": "queued"})
                self._check_history_capacity_locked()
                self._db.execute("COMMIT")
            except BaseException as exc:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
                    raise HistoryCapacityError from exc
                raise
        return self.get_task(task_id)

    def create_batch(
        self,
        batch_id: str,
        template: str,
        request_values: dict[str, Any],
        tasks: list[tuple[str, TaskCreate]],
        idempotency: tuple[str, str, str, dict[str, Any]] | None = None,
    ) -> tuple[list[TaskRecord], dict[str, Any] | None]:
        created_at = _now()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if idempotency is not None:
                    actor, route, key, _response = idempotency
                    existing = self._db.execute(
                        "SELECT response_json FROM idempotency WHERE actor=? AND route=? AND key=?",
                        (actor, route, key),
                    ).fetchone()
                    if existing is not None:
                        response = json.loads(existing[0])
                        self._db.execute("COMMIT")
                        records = [
                            self._get_task_locked(task_id) for task_id in response["task_ids"]
                        ]
                        return records, response
                configuration_path = request_values.get("configuration_path")
                if not isinstance(configuration_path, str):
                    configuration_path = None
                self._db.execute(
                    """INSERT INTO batches(
                    id,template,values_json,created_at,configuration_path
                    ) VALUES(?,?,?,?,?)""",
                    (
                        batch_id,
                        template,
                        json.dumps(request_values),
                        created_at,
                        configuration_path,
                    ),
                )
                for sequence, (task_id, draft) in enumerate(tasks):
                    draft = self._materialize_draft_locked(draft)
                    task_status = self._display_status(draft.plugin_snapshot, TaskState.QUEUED)
                    self._db.execute(
                        """INSERT INTO tasks(id,state,name,working_directory,command_json,labels_json,
                        mutex_keys_json,custom_json,template,plugin_snapshot_json,stop_json,created_at,
                        status_key,status_label,status_tone,status_finished)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            task_id,
                            TaskState.QUEUED,
                            draft.name,
                            draft.working_directory,
                            json.dumps(draft.command),
                            json.dumps(draft.labels),
                            json.dumps(draft.mutex_keys),
                            json.dumps(draft.custom),
                            draft.template,
                            json.dumps(draft.plugin_snapshot),
                            draft.stop.model_dump_json() if draft.stop else None,
                            created_at,
                            task_status.key,
                            task_status.label,
                            task_status.tone,
                            int(task_status.finished),
                        ),
                    )
                    self._db.execute(
                        "INSERT INTO batch_tasks(batch_id,task_id,sequence) VALUES(?,?,?)",
                        (batch_id, task_id, sequence),
                    )
                    self._add_event_locked(
                        task_id,
                        "task.queued",
                        {"state": "queued", "batch_id": batch_id, "sequence": sequence},
                    )
                self._add_event_locked(
                    None, "batch.created", {"batch_id": batch_id, "count": len(tasks)}
                )
                if idempotency is not None:
                    actor, route, key, response = idempotency
                    self._db.execute(
                        """INSERT INTO idempotency(actor,route,key,response_json,created_at)
                        VALUES(?,?,?,?,?)""",
                        (actor, route, key, json.dumps(response), created_at),
                    )
                self._check_history_capacity_locked()
                self._db.execute("COMMIT")
            except BaseException as exc:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
                    raise HistoryCapacityError from exc
                raise
            return [self._get_task_locked(task_id) for task_id, _ in tasks], None

    def get_batch(self, batch_id: str) -> dict[str, Any]:
        batch = self._db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        if batch is None:
            raise KeyError(batch_id)
        task_rows = self._db.execute(
            "SELECT task_id FROM batch_tasks WHERE batch_id=? ORDER BY sequence", (batch_id,)
        )
        return {
            "id": batch["id"],
            "template": batch["template"],
            "values": json.loads(batch["values_json"]),
            "created_at": batch["created_at"],
            "task_ids": [row["task_id"] for row in task_rows],
        }

    def list_recent_configurations(self) -> list[dict[str, str]]:
        with self._lock:
            rows = self._db.execute(
                """SELECT configuration_path,MAX(created_at) AS last_used_at
                FROM batches
                WHERE configuration_path IS NOT NULL
                GROUP BY configuration_path
                ORDER BY last_used_at DESC,configuration_path"""
            ).fetchall()
        return [
            {"path": row["configuration_path"], "last_used_at": row["last_used_at"]}
            for row in rows
        ]

    def remap_configuration_history(self, source: str, target: str) -> None:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                escaped_source = (
                    source.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                )
                self._db.execute(
                    """UPDATE batches
                    SET configuration_path=? || substr(configuration_path, ?)
                    WHERE configuration_path=?
                       OR configuration_path LIKE ? ESCAPE '\\'""",
                    (target, len(source) + 1, source, f"{escaped_source}/%"),
                )
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def get_task(self, task_id: str) -> TaskRecord:
        with self._lock:
            return self._get_task_locked(task_id)

    def _get_task_locked(self, task_id: str) -> TaskRecord:
        row = self._db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        return self._task(row)

    def list_tasks(
        self,
        *,
        states: Iterable[str] = (),
        labels: Iterable[str] = (),
        name: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        started_from: str | None = None,
        started_to: str | None = None,
        ended_from: str | None = None,
        ended_to: str | None = None,
        limit: int = 100,
        before: tuple[str, str] | None = None,
        after: tuple[str, str] | None = None,
        ascending: bool = False,
        include_configuration: bool = False,
    ) -> list[TaskRecord]:
        clauses: list[str] = []
        values: list[Any] = []
        state_values = list(states)
        if state_values:
            clauses.append(f"state IN ({','.join('?' for _ in state_values)})")
            values.extend(state_values)
        if name:
            clauses.append("name LIKE ? ESCAPE '\\'")
            escaped = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            values.append(f"%{escaped}%")
        for label in labels:
            clauses.append(
                "EXISTS (SELECT 1 FROM json_each(tasks.labels_json) WHERE json_each.value = ?)"
            )
            values.append(label)
        for column, operator, value in (
            ("created_at", ">=", created_from),
            ("created_at", "<=", created_to),
            ("started_at", ">=", started_from),
            ("started_at", "<=", started_to),
            ("ended_at", ">=", ended_from),
            ("ended_at", "<=", ended_to),
        ):
            if value is not None:
                clauses.append(f"tasks.{column} {operator} ?")
                values.append(value)
        if before:
            clauses.append("(tasks.created_at < ? OR (tasks.created_at = ? AND tasks.id < ?))")
            values.extend([before[0], before[0], before[1]])
        if after:
            clauses.append("(tasks.created_at > ? OR (tasks.created_at = ? AND tasks.id > ?))")
            values.extend([after[0], after[0], after[1]])
        sql = "SELECT tasks.*"
        if include_configuration:
            sql += """, CASE WHEN batches.configuration_path IS NOT NULL
                THEN 'file:' || batches.configuration_path
                WHEN json_type(batches.values_json, '$.configuration_max_concurrency') = 'integer'
                THEN 'batch:' || batches.id END AS configuration_scope,
                CASE WHEN json_type(batches.values_json, '$.configuration_max_concurrency') = 'integer'
                THEN json_extract(batches.values_json, '$.configuration_max_concurrency')
                END AS configuration_limit"""
        sql += " FROM tasks"
        if include_configuration:
            sql += " LEFT JOIN batch_tasks ON batch_tasks.task_id=tasks.id LEFT JOIN batches ON batches.id=batch_tasks.batch_id"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        direction = "ASC" if ascending else "DESC"
        sql += f" ORDER BY tasks.created_at {direction}, tasks.id {direction} LIMIT ?"
        values.append(min(max(limit, 1), 10_000))
        return [self._task(row) for row in self._db.execute(sql, values)]

    def transition(
        self,
        task_id: str,
        expected: Iterable[TaskState],
        state: TaskState,
        *,
        status_override: TaskStatus | None = None,
        **fields: Any,
    ) -> bool:
        expected_values = [item.value for item in expected]
        if not expected_values:
            return False
        row = self._db.execute(
            "SELECT plugin_snapshot_json,exit_code,interrupt_stage FROM tasks WHERE id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False
        exit_code = fields.get("exit_code", row["exit_code"])
        interrupt_stage = fields.get("interrupt_stage", row["interrupt_stage"])
        task_status = status_override or self._display_status(
            json.loads(row["plugin_snapshot_json"]), state, exit_code, interrupt_stage
        )
        assignments = [
            "state=?",
            "status_key=?",
            "status_label=?",
            "status_tone=?",
            "status_finished=?",
        ]
        values: list[Any] = [
            state.value,
            task_status.key,
            task_status.label,
            task_status.tone,
            int(task_status.finished),
        ]
        allowed = {
            "started_at",
            "ended_at",
            "exit_code",
            "pid",
            "executor_ref",
            "interrupt_stage",
            "blocked_by_json",
            "log_size",
            "started_monotonic",
            "elapsed_seconds",
            "custom_json",
        }
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"unsupported task field: {key}")
            assignments.append(f"{key}=?")
            values.append(value)
        values.extend([task_id, *expected_values])
        placeholders = ",".join("?" for _ in expected_values)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                result = self._db.execute(
                    f"UPDATE tasks SET {','.join(assignments)} WHERE id=? AND state IN ({placeholders})",
                    values,
                )
                if result.rowcount:
                    self._add_event_locked(
                        task_id, f"task.{state.value}", {"state": state.value, **fields}
                    )
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return bool(result.rowcount)

    def append_event(self, task_id: str | None, kind: str, data: dict[str, Any]) -> int:
        with self._lock:
            return self._add_event_locked(task_id, kind, data)

    def _add_event_locked(self, task_id: str | None, kind: str, data: dict[str, Any]) -> int:
        result = self._db.execute(
            "INSERT INTO events(task_id,kind,at,data_json) VALUES(?,?,?,?)",
            (task_id, kind, _now(), json.dumps(data, default=str)),
        )
        return int(result.lastrowid)

    def events_after(self, after: int, limit: int = 500) -> list[EventRecord]:
        rows = self._db.execute(
            "SELECT * FROM events WHERE id>? ORDER BY id LIMIT ?", (after, limit)
        )
        return [
            EventRecord(
                id=row["id"],
                task_id=row["task_id"],
                kind=row["kind"],
                at=row["at"],
                data=json.loads(row["data_json"]),
            )
            for row in rows
        ]

    def latest_event_id(self) -> int:
        row = self._db.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()
        return int(row[0])

    def latest_event(self, kind: str) -> EventRecord | None:
        row = self._db.execute(
            "SELECT * FROM events WHERE kind=? ORDER BY id DESC LIMIT 1", (kind,)
        ).fetchone()
        if row is None:
            return None
        return EventRecord(
            id=row["id"],
            task_id=row["task_id"],
            kind=row["kind"],
            at=row["at"],
            data=json.loads(row["data_json"]),
        )

    def acknowledge(self, task_id: str, viewer: str) -> None:
        self.get_task(task_id)
        self._db.execute(
            "INSERT OR REPLACE INTO acknowledgements(task_id,viewer,at) VALUES(?,?,?)",
            (task_id, viewer, _now()),
        )

    def is_acknowledged(self, task_id: str, viewer: str) -> bool:
        return (
            self._db.execute(
                "SELECT 1 FROM acknowledgements WHERE task_id=? AND viewer=?", (task_id, viewer)
            ).fetchone()
            is not None
        )

    def idempotency_get(self, actor: str, route: str, key: str) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT response_json FROM idempotency WHERE actor=? AND route=? AND key=?",
            (actor, route, key),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def idempotency_put(self, actor: str, route: str, key: str, response: dict[str, Any]) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO idempotency(actor,route,key,response_json,created_at) VALUES(?,?,?,?,?)",
            (actor, route, key, json.dumps(response), _now()),
        )

    def set_blocked_by(self, task_id: str, blockers: list[str], keys: list[str]) -> None:
        encoded = json.dumps(sorted(set(blockers)))
        encoded_keys = json.dumps(sorted(set(keys)))
        with self._lock:
            row = self._db.execute(
                """SELECT blocked_by_json,blocked_keys_json FROM tasks
                WHERE id=? AND state='queued'""",
                (task_id,),
            ).fetchone()
            if row is None or (row[0] == encoded and row[1] == encoded_keys):
                return
            self._db.execute(
                """UPDATE tasks SET blocked_by_json=?,blocked_keys_json=?
                WHERE id=? AND state='queued'""",
                (encoded, encoded_keys, task_id),
            )
            self._add_event_locked(
                task_id, "task.blocked", {"blocked_by": blockers, "blocked_keys": keys}
            )

    def snapshot_stop(self, task_id: str, strategy: StopStrategy) -> None:
        """Persist the effective default before its first action is sent."""
        with self._lock:
            self._db.execute(
                "UPDATE tasks SET stop_json=? WHERE id=? AND stop_json IS NULL",
                (strategy.model_dump_json(), task_id),
            )

    def retained_terminal_logs(self) -> list[tuple[str, str, str | None]]:
        with self._lock:
            return [tuple(row) for row in self._db.execute(
                f"""SELECT id,ended_at,log_cleanup FROM tasks WHERE {TERMINAL_LOGS}
                AND (log_cleanup IS NULL OR log_cleanup='pending')
                ORDER BY ended_at, id"""
            )]

    def update_log_cleanup(self, task_id: str, state: str) -> None:
        with self._lock:
            self._db.execute(
                f"""UPDATE tasks SET log_cleanup=?,
                log_size=CASE WHEN ? IN ('reclaimed','absent') THEN 0 ELSE log_size END
                WHERE id=? AND {TERMINAL_LOGS}""",
                (state, state, task_id),
            )

    def expire_transient_records(self, before: str) -> None:
        with self._lock:
            self._db.execute(
                """DELETE FROM events WHERE at < ? AND task_id IS NULL
                AND kind IN ('config.changed','config.deleted','config.invalid','plugins.changed')""",
                (before,),
            )
            self._db.execute("DELETE FROM idempotency WHERE created_at < ?", (before,))

    @staticmethod
    def _display_status(
        snapshot: dict[str, Any],
        state: TaskState,
        exit_code: int | None = None,
        interrupt_stage: str | None = None,
    ) -> TaskStatus:
        core = {
            "queued": {"label": "等待", "tone": "neutral", "finished": False},
            "starting": {"label": "启动中", "tone": "info", "finished": False},
            "running": {"label": "运行中", "tone": "info", "finished": False},
            "stopping": {"label": "退出中", "tone": "warning", "finished": False},
            "succeeded": {"label": "完成", "tone": "success", "finished": True},
            "failed": {"label": "失败", "tone": "danger", "finished": True},
            "cancelled": {"label": "已中断", "tone": "warning", "finished": True},
            "lost": {"label": "状态丢失", "tone": "danger", "finished": True},
        }
        statuses = snapshot.get("statuses", {}) if isinstance(snapshot, dict) else {}
        lifecycle = snapshot.get("lifecycle_statuses", {}) if isinstance(snapshot, dict) else {}
        if state in {
            TaskState.QUEUED,
            TaskState.STARTING,
            TaskState.RUNNING,
            TaskState.STOPPING,
            TaskState.LOST,
        }:
            key = lifecycle.get(state.value, state.value)
        elif state == TaskState.CANCELLED or interrupt_stage:
            key = snapshot.get("interrupt_status", "cancelled")
        else:
            rules = snapshot.get("result_statuses", {}) if isinstance(snapshot, dict) else {}
            key = rules.get(str(exit_code), rules.get("default", state.value))
        definition = statuses.get(key, core.get(key, core[state.value]))
        if not isinstance(definition, dict):
            definition = core[state.value]
            key = state.value
        return TaskStatus(
            key=str(key),
            label=str(definition.get("label", key)),
            tone=str(definition.get("tone", "neutral")),
            finished=bool(definition.get("finished", state in TERMINAL_STATES)),
        )

    @staticmethod
    def _task(row: sqlite3.Row) -> TaskRecord:
        state = TaskState(row["state"])
        snapshot = json.loads(row["plugin_snapshot_json"])
        status = (
            TaskStatus(
                key=row["status_key"],
                label=row["status_label"],
                tone=row["status_tone"],
                finished=bool(row["status_finished"]),
            )
            if row["status_key"]
            else Store._display_status(snapshot, state, row["exit_code"], row["interrupt_stage"])
        )
        columns = row.keys()
        return TaskRecord(
            configuration_scope=row["configuration_scope"] if "configuration_scope" in columns else None,
            configuration_limit=row["configuration_limit"] if "configuration_limit" in columns else None,
            id=row["id"],
            state=state,
            name=row["name"],
            working_directory=row["working_directory"],
            command=json.loads(row["command_json"]),
            labels=json.loads(row["labels_json"]),
            mutex_keys=json.loads(row["mutex_keys_json"]),
            custom=json.loads(row["custom_json"]),
            template=row["template"],
            plugin_snapshot=snapshot,
            stop=(StopStrategy.model_validate_json(row["stop_json"]) if row["stop_json"] else None),
            created_at=row["created_at"],
            started_at=row["started_at"],
            ended_at=row["ended_at"],
            exit_code=row["exit_code"],
            pid=row["pid"],
            executor_ref=row["executor_ref"],
            interrupt_stage=row["interrupt_stage"],
            blocked_by=json.loads(row["blocked_by_json"]),
            blocked_keys=json.loads(row["blocked_keys_json"]),
            log_size=row["log_size"],
            log_reclaimed=row["log_cleanup"] == "reclaimed",
            started_monotonic=row["started_monotonic"],
            elapsed_seconds=row["elapsed_seconds"],
            status=status,
        )
