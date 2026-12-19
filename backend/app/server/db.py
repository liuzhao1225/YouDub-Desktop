"""Clean SQLite WAL persistence for workflows, tasks, and node result revisions."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

from .. import runtime_security
from ..paths import now_iso
from .errors import AppError

ACTIVE_TASK_STATUSES = ("queued", "running", "waiting", "cancelling")
_ACTIVE_TASK_PLACEHOLDERS = ", ".join("?" for _ in ACTIVE_TASK_STATUSES)


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS workflow_documents (
    id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    origin TEXT NOT NULL,
    title TEXT NOT NULL,
    document_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    attempt INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    status TEXT NOT NULL,
    source_name TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    workflow_version TEXT NOT NULL,
    document_id TEXT,
    document_revision INTEGER,
    document_title TEXT,
    config_json TEXT NOT NULL,
    graph_json TEXT NOT NULL,
    runtime_inputs_json TEXT NOT NULL,
    steps_json TEXT NOT NULL,
    outputs_json TEXT NOT NULL,
    cover_path TEXT,
    message TEXT,
    error_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_created_at ON tasks(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_status_created_at ON tasks(status, created_at DESC);

CREATE TABLE IF NOT EXISTS task_node_results (
    task_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    parent_revision INTEGER,
    source TEXT NOT NULL,
    action_id TEXT,
    outputs_json TEXT NOT NULL,
    approved INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (task_id, node_id, revision),
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS task_actions (
    action_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    node_id TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);
"""


class Database:
    """Thread-safe SQLite WAL repository initialized once data_dir is configured."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self.db_path: Path | None = None
        if db_path is not None:
            self.open(db_path)

    @property
    def ready(self) -> bool:
        return self._conn is not None

    def count_active_tasks(self) -> int:
        with self._lock:
            if self._conn is None:
                return 0
            row = self._conn.execute(
                f"SELECT COUNT(*) FROM tasks WHERE status IN ({_ACTIVE_TASK_PLACEHOLDERS})",
                ACTIVE_TASK_STATUSES,
            ).fetchone()
            return int(row[0])

    def open(self, db_path: Path) -> bool:
        resolved = db_path.expanduser().absolute()
        with self._lock:
            if self._conn is not None and self.db_path == resolved:
                return False
            runtime_security.secure_sqlite_database_file(resolved)
            conn = sqlite3.connect(str(resolved), check_same_thread=False, timeout=30.0)
            try:
                runtime_security.secure_sqlite_database_file(resolved)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA temp_store=MEMORY")
                conn.execute("PRAGMA cache_size=-16000")
                conn.execute("PRAGMA mmap_size=67108864")
                conn.executescript(SCHEMA_SQL)
                conn.commit()
            except BaseException:
                conn.close()
                raise
            if self._conn is not None:
                self._conn.close()
            self._conn = conn
            self.db_path = resolved
            return True

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
                self.db_path = None

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise AppError(
                503,
                "SETUP_REQUIRED",
                "Select a workspace data folder before storing tasks or workflows.",
            )
        return self._conn

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._require_conn()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._require_conn()
            # Repository writes inside a larger operation join its transaction.
            if conn.in_transaction:
                yield conn
                return
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    # ------------------------------------------------------------------
    # Workflow documents
    # ------------------------------------------------------------------

    def list_workflow_documents(self, *, limit: int = 100, offset: int = 0) -> dict[str, Any]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT id, revision, origin, document_json, created_at, updated_at "
                "FROM workflow_documents ORDER BY CASE origin WHEN 'builtin' THEN 0 ELSE 1 END, updated_at DESC "
                "LIMIT ? OFFSET ?",
                (limit + 1, offset),
            ).fetchall()
        has_more = len(rows) > limit
        items = [
            {
                "id": row["id"],
                "revision": row["revision"],
                "origin": row["origin"],
                "document": json.loads(row["document_json"]),
                "createdAt": row["created_at"],
                "updatedAt": row["updated_at"],
            }
            for row in rows[:limit]
        ]
        return {"items": items, "hasMore": has_more, "limit": limit, "offset": offset}

    def get_workflow_document(self, doc_id: str) -> dict[str, Any]:
        with self._read() as conn:
            row = conn.execute(
                "SELECT id, revision, origin, document_json, created_at, updated_at "
                "FROM workflow_documents WHERE id = ?",
                (doc_id,),
            ).fetchone()
        if row is None:
            raise AppError(404, "WORKFLOW_NOT_FOUND", f"Workflow document {doc_id!r} does not exist.")
        return {
            "id": row["id"],
            "revision": row["revision"],
            "origin": row["origin"],
            "document": json.loads(row["document_json"]),
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def upsert_workflow_document(
        self,
        document: dict[str, Any],
        *,
        origin: str = "user",
        expected_revision: int | None = None,
        create_only: bool = False,
    ) -> dict[str, Any]:
        doc_id = str(document["id"])
        title = str(document.get("title") or "")
        now = now_iso()
        serialized = _dumps(document)
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT revision, origin, created_at FROM workflow_documents WHERE id = ?",
                (doc_id,),
            ).fetchone()
            if existing is None:
                if expected_revision is not None and expected_revision > 0:
                    raise AppError(404, "WORKFLOW_NOT_FOUND", f"Workflow document {doc_id!r} does not exist.")
                revision = 1
                conn.execute(
                    "INSERT INTO workflow_documents (id, revision, origin, title, document_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (doc_id, revision, origin, title, serialized, now, now),
                )
                created_at = now
            else:
                if create_only:
                    raise AppError(409, "CONFLICT", f"Workflow document {doc_id!r} already exists.")
                if expected_revision is not None and existing["revision"] != expected_revision:
                    raise AppError(
                        409,
                        "CONFLICT",
                        "Workflow document was updated elsewhere; reload before saving.",
                    )
                if existing["origin"] == "builtin" and origin == "user":
                    raise AppError(403, "BUILTIN_READONLY", "Built-in workflow templates cannot be overwritten.")
                revision = int(existing["revision"]) + 1
                conn.execute(
                    "UPDATE workflow_documents SET revision = ?, title = ?, document_json = ?, updated_at = ? "
                    "WHERE id = ?",
                    (revision, title, serialized, now, doc_id),
                )
                created_at = existing["created_at"]
        return {
            "id": doc_id,
            "revision": revision,
            "origin": origin if existing is None else existing["origin"],
            "document": document,
            "createdAt": created_at,
            "updatedAt": now,
        }

    def seed_builtin_template(self, document: dict[str, Any]) -> None:
        doc_id = str(document["id"])
        title = str(document.get("title") or "")
        serialized = _dumps(document)
        with self._read() as conn:
            existing = conn.execute(
                "SELECT origin, title, document_json FROM workflow_documents WHERE id = ?", (doc_id,)
            ).fetchone()
            if existing is not None and (
                existing["origin"] != "builtin"
                or (existing["title"] == title and existing["document_json"] == serialized)
            ):
                return
        now = now_iso()
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT origin FROM workflow_documents WHERE id = ?", (doc_id,)
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO workflow_documents (id, revision, origin, title, document_json, created_at, updated_at) "
                    "VALUES (?, 1, 'builtin', ?, ?, ?, ?)",
                    (doc_id, title, serialized, now, now),
                )
            elif existing["origin"] == "builtin":
                conn.execute(
                    "UPDATE workflow_documents SET title = ?, document_json = ?, updated_at = ? "
                    "WHERE id = ? AND origin = 'builtin'",
                    (title, serialized, now, doc_id),
                )

    def delete_workflow_document(self, doc_id: str, *, expected_revision: int | None = None) -> None:
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT revision, origin FROM workflow_documents WHERE id = ?",
                (doc_id,),
            ).fetchone()
            if existing is None:
                raise AppError(404, "WORKFLOW_NOT_FOUND", f"Workflow document {doc_id!r} does not exist.")
            if existing["origin"] == "builtin":
                raise AppError(403, "BUILTIN_READONLY", "Built-in workflow templates cannot be deleted.")
            if expected_revision is not None and existing["revision"] != expected_revision:
                raise AppError(409, "CONFLICT", "Workflow document revision does not match.")
            conn.execute("DELETE FROM workflow_documents WHERE id = ?", (doc_id,))

    # ------------------------------------------------------------------
    # Tasks & node revisions
    # ------------------------------------------------------------------

    @staticmethod
    def _allowed_actions(status: str) -> list[str]:
        if status in {"queued", "running", "waiting", "paused"}:
            return ["cancel"]
        if status == "cancelling":
            return []
        if status in {"failed", "cancelled"}:
            return ["retry", "rerun", "delete"]
        if status == "succeeded":
            return ["rerun", "delete"]
        return []

    def _assemble_task(
        self,
        *,
        task_id: str,
        attempt: int,
        revision: int,
        status: str,
        source_name: str,
        created_at: str,
        updated_at: str,
        workflow_id: str,
        workflow_version: str,
        steps: list[dict[str, Any]],
        outputs: list[dict[str, Any]],
        message: str | None,
        error: dict[str, Any] | None,
        cover_path: str | None,
        document_id: str | None,
        document_revision: int | None,
        document_title: str | None,
        config: dict[str, Any] | None = None,
        graph_snapshot: dict[str, Any] | None = None,
        runtime_inputs: dict[str, Any] | None = None,
        include_detail: bool = True,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "id": task_id,
            "attempt": attempt,
            "revision": revision,
            "status": status,
            "sourceName": source_name,
            "createdAt": created_at,
            "updatedAt": updated_at,
            "workflowId": workflow_id,
            "workflowVersion": workflow_version,
            "steps": steps,
            "outputs": outputs,
            "allowedActions": self._allowed_actions(status),
            "message": message,
            "error": error,
        }
        if cover_path:
            result["cover"] = {"url": f"/api/tasks/{task_id}/cover?v={revision}"}
        if document_id:
            result["workflowSource"] = {
                "documentId": document_id,
                "documentRevision": document_revision,
                "title": document_title or "",
            }
        if include_detail:
            result["config"] = config if config is not None else {}
            result["graphSnapshot"] = graph_snapshot if graph_snapshot is not None else {}
            result["nodeRuntimeInputs"] = runtime_inputs if runtime_inputs is not None else {}
        return result

    def _row_to_task(self, row: sqlite3.Row, *, include_detail: bool = True) -> dict[str, Any]:
        return self._assemble_task(
            task_id=row["id"],
            attempt=row["attempt"],
            revision=row["revision"],
            status=row["status"],
            source_name=row["source_name"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            workflow_id=row["workflow_id"],
            workflow_version=row["workflow_version"],
            steps=json.loads(row["steps_json"]),
            outputs=json.loads(row["outputs_json"]),
            message=row["message"],
            error=json.loads(row["error_json"]) if row["error_json"] else None,
            cover_path=row["cover_path"],
            document_id=row["document_id"],
            document_revision=row["document_revision"],
            document_title=row["document_title"],
            config=json.loads(row["config_json"]) if include_detail else None,
            graph_snapshot=json.loads(row["graph_json"]) if include_detail else None,
            runtime_inputs=json.loads(row["runtime_inputs_json"]) if include_detail else None,
            include_detail=include_detail,
        )

    _TASK_SUMMARY_COLS = (
        "id, attempt, revision, status, source_name, workflow_id, workflow_version, "
        "document_id, document_revision, document_title, steps_json, outputs_json, "
        "cover_path, message, error_json, created_at, updated_at"
    )

    def create_task(self, task: dict[str, Any]) -> dict[str, Any]:
        now = task.get("createdAt") or now_iso()
        task_id = task["id"]
        attempt = task.get("attempt", 1)
        revision = task.get("revision", 1)
        status = task.get("status", "queued")
        source_name = task["sourceName"]
        workflow_id = task["workflowId"]
        workflow_version = task["workflowVersion"]
        document_id = task.get("documentId")
        document_revision = task.get("documentRevision")
        document_title = task.get("documentTitle")
        config = task.get("config", {})
        graph_snapshot = task["graphSnapshot"]
        runtime_inputs = task.get("nodeRuntimeInputs", {})
        steps = task.get("steps", [])
        outputs = task.get("outputs", [])
        cover_path = task.get("coverPath")
        message = task.get("message")
        error = task.get("error")
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO tasks ("
                "id, attempt, revision, status, source_name, workflow_id, workflow_version, "
                "document_id, document_revision, document_title, config_json, graph_json, "
                "runtime_inputs_json, steps_json, outputs_json, cover_path, message, error_json, "
                "created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    attempt,
                    revision,
                    status,
                    source_name,
                    workflow_id,
                    workflow_version,
                    document_id,
                    document_revision,
                    document_title,
                    _dumps(config),
                    _dumps(graph_snapshot),
                    _dumps(runtime_inputs),
                    _dumps(steps),
                    _dumps(outputs),
                    cover_path,
                    message,
                    _dumps(error) if error else None,
                    now,
                    now,
                ),
            )
        return self._assemble_task(
            task_id=task_id,
            attempt=attempt,
            revision=revision,
            status=status,
            source_name=source_name,
            created_at=now,
            updated_at=now,
            workflow_id=workflow_id,
            workflow_version=workflow_version,
            steps=steps,
            outputs=outputs,
            message=message,
            error=error or None,
            cover_path=cover_path,
            document_id=document_id,
            document_revision=document_revision,
            document_title=document_title,
            config=config,
            graph_snapshot=graph_snapshot,
            runtime_inputs=runtime_inputs,
        )

    def task_exists(self, task_id: str) -> bool:
        with self._read() as conn:
            row = conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return row is not None

    def get_task_cover_path(self, task_id: str) -> str | None:
        with self._read() as conn:
            row = conn.execute("SELECT cover_path FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise AppError(404, "TASK_NOT_FOUND", f"Task {task_id!r} does not exist.")
        return row["cover_path"]

    def get_task_outputs(self, task_id: str) -> list[dict[str, Any]]:
        with self._read() as conn:
            row = conn.execute("SELECT outputs_json FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise AppError(404, "TASK_NOT_FOUND", f"Task {task_id!r} does not exist.")
        return json.loads(row["outputs_json"])

    def get_task(self, task_id: str) -> dict[str, Any]:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise AppError(404, "TASK_NOT_FOUND", f"Task {task_id!r} does not exist.")
        return self._row_to_task(row, include_detail=True)

    def list_tasks(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
        status: str | None = None,
    ) -> dict[str, Any]:
        params: list[Any] = []
        where = ""
        if status:
            where = "WHERE status = ?"
            params.append(status)
        params.extend([limit + 1, offset])
        with self._read() as conn:
            rows = conn.execute(
                f"SELECT {self._TASK_SUMMARY_COLS} FROM tasks {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                params,
            ).fetchall()
        has_more = len(rows) > limit
        items = [self._row_to_task(row, include_detail=False) for row in rows[:limit]]
        return {"items": items, "hasMore": has_more, "limit": limit, "offset": offset}

    def update_step_fields(
        self,
        task_id: str,
        node_id: str,
        *,
        status: str | None = None,
        progress: float | None = ...,  # type: ignore[assignment]
        message: str | None = ...,  # type: ignore[assignment]
        error: str | None = ...,  # type: ignore[assignment]
    ) -> tuple[str, int] | None:
        """Fast path for updating one step's progress/status without reading or parsing graph/config JSON."""
        now = now_iso()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT revision, status, steps_json, message FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                return None
            steps = json.loads(row["steps_json"])
            for step in steps:
                if step["id"] == node_id:
                    if status is not None:
                        step["status"] = status
                    if progress is not ...:
                        step["progress"] = progress
                    if message is not ...:
                        step["message"] = message
                    if error is not ...:
                        step["error"] = {"message": error} if error else None
                    break
            next_revision = int(row["revision"]) + (1 if status is not None else 0)
            next_message = row["message"] if (message is ... or not message) else message
            conn.execute(
                "UPDATE tasks SET revision = ?, steps_json = ?, message = ?, updated_at = ? WHERE id = ?",
                (next_revision, _dumps(steps), next_message, now, task_id),
            )
            return str(row["status"]), next_revision

    def update_task(
        self,
        task_id: str,
        *,
        status: str | None = None,
        attempt: int | None = None,
        source_name: str | None = None,
        steps: list[dict[str, Any]] | None = None,
        outputs: list[dict[str, Any]] | None = None,
        cover_path: str | None = None,
        message: str | None = ...,  # type: ignore[assignment]
        error: dict[str, Any] | None = ...,  # type: ignore[assignment]
        expected_attempt: int | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        now = now_iso()
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise AppError(404, "TASK_NOT_FOUND", f"Task {task_id!r} does not exist.")
            if expected_attempt is not None and row["attempt"] != expected_attempt:
                raise AppError(409, "CONFLICT", "Task attempt does not match.")
            if expected_revision is not None and row["revision"] != expected_revision:
                raise AppError(409, "CONFLICT", "Task revision does not match.")
            next_attempt = attempt if attempt is not None else row["attempt"]
            next_revision = int(row["revision"]) + 1
            next_status = status if status is not None else row["status"]
            next_source_name = source_name if source_name is not None else row["source_name"]
            next_steps_json = _dumps(steps) if steps is not None else row["steps_json"]
            next_outputs_json = _dumps(outputs) if outputs is not None else row["outputs_json"]
            next_cover_path = cover_path if cover_path is not None else row["cover_path"]
            next_message = row["message"] if message is ... else message
            next_error_json = (
                row["error_json"]
                if error is ...
                else (_dumps(error) if error is not None else None)
            )
            conn.execute(
                "UPDATE tasks SET "
                "attempt = ?, revision = ?, status = ?, source_name = ?, steps_json = ?, outputs_json = ?, "
                "cover_path = ?, message = ?, error_json = ?, updated_at = ? "
                "WHERE id = ?",
                (
                    next_attempt,
                    next_revision,
                    next_status,
                    next_source_name,
                    next_steps_json,
                    next_outputs_json,
                    next_cover_path,
                    next_message,
                    next_error_json,
                    now,
                    task_id,
                ),
            )
        return self._assemble_task(
            task_id=task_id,
            attempt=next_attempt,
            revision=next_revision,
            status=next_status,
            source_name=next_source_name,
            created_at=row["created_at"],
            updated_at=now,
            workflow_id=row["workflow_id"],
            workflow_version=row["workflow_version"],
            steps=steps if steps is not None else json.loads(row["steps_json"]),
            outputs=outputs if outputs is not None else json.loads(row["outputs_json"]),
            message=next_message,
            error=(json.loads(row["error_json"]) if row["error_json"] else None) if error is ... else error,
            cover_path=next_cover_path,
            document_id=row["document_id"],
            document_revision=row["document_revision"],
            document_title=row["document_title"],
            config=json.loads(row["config_json"]),
            graph_snapshot=json.loads(row["graph_json"]),
            runtime_inputs=json.loads(row["runtime_inputs_json"]),
        )

    def delete_task(self, task_id: str, *, expected_attempt: int | None = None) -> None:
        with self.transaction() as conn:
            row = conn.execute("SELECT attempt, status FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise AppError(404, "TASK_NOT_FOUND", f"Task {task_id!r} does not exist.")
            if row["status"] in ACTIVE_TASK_STATUSES:
                raise AppError(409, "TASK_ACTIVE", "Cancel an active task before deleting it.")
            if expected_attempt is not None and row["attempt"] != expected_attempt:
                raise AppError(409, "CONFLICT", "Task attempt does not match.")
            conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))

    @staticmethod
    def _record_action(conn: sqlite3.Connection, action_id: str, task_id: str, node_id: str, now: str) -> None:
        inserted = conn.execute(
            "INSERT INTO task_actions (action_id, task_id, node_id, created_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(action_id) DO NOTHING",
            (action_id, task_id, node_id, now),
        )
        if not inserted.rowcount:
            raise AppError(409, "CONFLICT", "Action ID already used.")

    def add_node_result(
        self,
        task_id: str,
        node_id: str,
        *,
        source: str,
        outputs: dict[str, Any],
        parent_revision: int | None = None,
        action_id: str | None = None,
        approved: bool = False,
    ) -> dict[str, Any]:
        now = now_iso()
        serialized = _dumps(outputs)
        with self.transaction() as conn:
            max_row = conn.execute(
                "SELECT COALESCE(MAX(revision), 0) AS max_rev FROM task_node_results "
                "WHERE task_id = ? AND node_id = ?",
                (task_id, node_id),
            ).fetchone()
            next_rev = int(max_row["max_rev"]) + 1
            if approved:
                conn.execute(
                    "UPDATE task_node_results SET approved = 0 WHERE task_id = ? AND node_id = ?",
                    (task_id, node_id),
                )
            conn.execute(
                "INSERT INTO task_node_results "
                "(task_id, node_id, revision, parent_revision, source, action_id, outputs_json, approved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    node_id,
                    next_rev,
                    parent_revision,
                    source,
                    action_id,
                    serialized,
                    1 if approved else 0,
                    now,
                ),
            )
            if action_id:
                self._record_action(conn, action_id, task_id, node_id, now)
        return {
            "revision": next_rev,
            "parentRevision": parent_revision,
            "source": source,
            "actionId": action_id,
            "outputs": outputs,
            "createdAt": now,
        }

    def mark_node_approved(
        self, task_id: str, node_id: str, revision: int, *, action_id: str | None = None
    ) -> None:
        now = now_iso()
        with self.transaction() as conn:
            conn.execute(
                "UPDATE task_node_results SET approved = CASE WHEN revision = ? THEN 1 ELSE 0 END "
                "WHERE task_id = ? AND node_id = ?",
                (revision, task_id, node_id),
            )
            if action_id:
                self._record_action(conn, action_id, task_id, node_id, now)

    def get_node_results(self, task_id: str, node_id: str) -> list[dict[str, Any]]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT revision, parent_revision, source, action_id, outputs_json, approved, created_at "
                "FROM task_node_results WHERE task_id = ? AND node_id = ? ORDER BY revision ASC",
                (task_id, node_id),
            ).fetchall()
        return [
            {
                "revision": row["revision"],
                "parentRevision": row["parent_revision"],
                "source": row["source"],
                "actionId": row["action_id"],
                "outputs": json.loads(row["outputs_json"]),
                "approved": bool(row["approved"]),
                "createdAt": row["created_at"],
            }
            for row in rows
        ]

    def get_latest_node_revisions(self, task_id: str) -> dict[str, int]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT node_id, MAX(revision) AS max_rev FROM task_node_results "
                "WHERE task_id = ? GROUP BY node_id",
                (task_id,),
            ).fetchall()
        return {str(row["node_id"]): int(row["max_rev"]) for row in rows}

    def get_latest_node_outputs(self, task_id: str, node_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        unique_ids = list(dict.fromkeys(node_ids))
        if not unique_ids:
            return {}
        placeholders = ", ".join("?" for _ in unique_ids)
        with self._read() as conn:
            rows = conn.execute(
                "SELECT r.node_id, r.outputs_json "
                "FROM task_node_results r "
                "INNER JOIN ("
                f"  SELECT node_id, MAX(revision) AS max_rev FROM task_node_results "
                f"  WHERE task_id = ? AND node_id IN ({placeholders}) GROUP BY node_id"
                ") latest ON r.task_id = ? AND r.node_id = latest.node_id AND r.revision = latest.max_rev",
                (task_id, *unique_ids, task_id),
            ).fetchall()
        return {str(row["node_id"]): json.loads(row["outputs_json"]) for row in rows}

    def get_action(self, task_id: str, action_id: str) -> dict[str, Any] | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT action_id, task_id, node_id, created_at FROM task_actions "
                "WHERE task_id = ? AND action_id = ?",
                (task_id, action_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def mark_stale_tasks_failed(self) -> list[str]:
        """Recover uncleanly interrupted active tasks on startup so users can resume via retry."""
        now = now_iso()
        interrupted_ids: list[str] = []
        with self.transaction() as conn:
            rows = conn.execute(
                f"SELECT id, revision, steps_json FROM tasks WHERE status IN ({_ACTIVE_TASK_PLACEHOLDERS})",
                ACTIVE_TASK_STATUSES,
            ).fetchall()
            for row in rows:
                steps = json.loads(row["steps_json"])
                for step in steps:
                    if step.get("status") in {"running", "waiting"}:
                        step["status"] = "failed"
                        step["error"] = {"message": "Interrupted by application restart."}
                conn.execute(
                    "UPDATE tasks SET status = 'failed', revision = ?, steps_json = ?, "
                    "message = 'Interrupted by application restart', "
                    "error_json = ?, updated_at = ? WHERE id = ?",
                    (
                        int(row["revision"]) + 1,
                        _dumps(steps),
                        _dumps({"code": "INTERRUPTED", "message": "Interrupted by application restart; click Continue to resume."}),
                        now,
                        row["id"],
                    ),
                )
                interrupted_ids.append(row["id"])
        return interrupted_ids
