"""The bridge's own bookkeeping: which T3 thread serves an A2A context, and
which T3 run each A2A task follows. SQLite, so it survives restarts and the
tracker can pick up running tasks again."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ACTIVE_STATES = ("working", "input-required")


@dataclass
class TaskRecord:
    task_id: str
    context_id: str
    thread_id: str
    run_id: str | None
    task_dir: str
    output_schema: dict[str, Any] | None
    state: str
    link: str | None
    updated_at: float


class State:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._lock = threading.Lock()
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS contexts (
              context_id TEXT PRIMARY KEY,
              thread_id  TEXT NOT NULL,
              link       TEXT,
              created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
              task_id       TEXT PRIMARY KEY,
              context_id    TEXT NOT NULL,
              thread_id     TEXT NOT NULL,
              run_id        TEXT,
              task_dir      TEXT NOT NULL,
              output_schema TEXT,
              state         TEXT NOT NULL,
              link          TEXT,
              updated_at    REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS tasks_state ON tasks(state);
            """
        )

    def close(self) -> None:
        self._db.close()

    def context_thread(self, context_id: str) -> tuple[str, str | None] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT thread_id, link FROM contexts WHERE context_id = ?", (context_id,)
            ).fetchone()
        return (row[0], row[1]) if row else None

    def set_context_thread(self, context_id: str, thread_id: str, link: str | None) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO contexts VALUES (?, ?, ?, ?)",
                (context_id, thread_id, link, time.time()),
            )

    def put_task(self, rec: TaskRecord) -> None:
        rec.updated_at = time.time()
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rec.task_id,
                    rec.context_id,
                    rec.thread_id,
                    rec.run_id,
                    rec.task_dir,
                    json.dumps(rec.output_schema) if rec.output_schema is not None else None,
                    rec.state,
                    rec.link,
                    rec.updated_at,
                ),
            )

    def get_task(self, task_id: str) -> TaskRecord | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return _record(row) if row else None

    def set_task_state(self, task_id: str, state: str, run_id: str | None = None) -> None:
        with self._lock:
            if run_id is not None:
                self._db.execute(
                    "UPDATE tasks SET state = ?, run_id = ?, updated_at = ? WHERE task_id = ?",
                    (state, run_id, time.time(), task_id),
                )
            else:
                self._db.execute(
                    "UPDATE tasks SET state = ?, updated_at = ? WHERE task_id = ?",
                    (state, time.time(), task_id),
                )

    def active_tasks(self) -> list[TaskRecord]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM tasks WHERE state IN ({','.join('?' * len(ACTIVE_STATES))})",
                ACTIVE_STATES,
            ).fetchall()
        return [_record(r) for r in rows]


def _record(row: tuple) -> TaskRecord:
    return TaskRecord(
        task_id=row[0],
        context_id=row[1],
        thread_id=row[2],
        run_id=row[3],
        task_dir=row[4],
        output_schema=json.loads(row[5]) if row[5] else None,
        state=row[6],
        link=row[7],
        updated_at=row[8],
    )
