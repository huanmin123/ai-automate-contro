"""Durable AI plan execution reservations, independent of graph checkpoints."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
from typing import Iterator


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY NOT NULL,
    source_key TEXT NOT NULL, source TEXT NOT NULL, entry TEXT NOT NULL,
    signature TEXT NOT NULL, output_dir TEXT NOT NULL,
    thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, call_id TEXT NOT NULL,
    started_at TEXT NOT NULL, finished_at TEXT,
    status TEXT NOT NULL CHECK (status IN ('running','unknown','completed','not_started')),
    decision TEXT CHECK (decision IN ('no_effect','compensated')),
    evidence TEXT, reconciled_at TEXT,
    UNIQUE(thread_id, call_id)
)
"""
_PENDING = "decision IS NULL AND status IN ('running','unknown')"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_text(*values: str) -> None:
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError("运行身份与核实依据不能为空。")


class RunBlocked(RuntimeError):
    """A conflicting operation must not proceed."""


def latest_for_source(project_root: Path, source: Path) -> sqlite3.Row | None:
    """An unresolved source cannot reserve another run. Never skip the newest reservation."""
    directory = project_root.resolve() / ".keygen"
    path = directory / "ai-runs.sqlite"
    try:
        path.stat()
    except FileNotFoundError:
        try:
            (directory / "run-leases").stat()
        except FileNotFoundError:
            return None
        raise
    key = os.path.normcase(str(source.resolve()))
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return db.execute(
            f"SELECT *, ({_PENDING}) AS pending FROM runs WHERE source_key=? ORDER BY rowid DESC LIMIT 1",
            (key,),
        ).fetchone()


class Reservation:
    def __init__(self) -> None:
        self._status = "unknown"

    def _mark(self, status: str) -> None:
        if self._status != "unknown":
            raise RunBlocked("不能重复标记运行结果。")
        self._status = status

    def completed(self) -> None:
        self._mark("completed")

    def not_started(self) -> None:
        self._mark("not_started")


class RunJournal:
    def __init__(self, project_root: Path) -> None:
        self.directory = project_root.resolve() / ".keygen"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "ai-runs.sqlite"
        self.leases = self.directory / "run-leases"
        # Publish the lease directory only after the schema is durable and before
        # any reservation. Its presence rules out bootstrapping a missing ledger.
        try:
            self.leases.stat()
        except FileNotFoundError:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if not self.leases.exists():
                    db.execute(_SCHEMA)
                    db.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS pending_source ON runs(source_key) WHERE {_PENDING}")
            self.leases.mkdir(exist_ok=True)
        with self._transaction(read_only=True) as db:
            db.execute("SELECT run_id FROM runs LIMIT 0")

    @contextmanager
    def _transaction(self, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
        # Never silently recreate a removed ledger between reservation and settlement.
        mode = "ro" if read_only else "rw"
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True)) as db, db:
            db.row_factory = sqlite3.Row
            if not read_only:
                db.execute("BEGIN IMMEDIATE")
            yield db

    @contextmanager
    def _lease(self, key: str) -> Iterator[None]:
        path = self.leases / (sha256(key.encode()).hexdigest() + ".sqlite")
        # Hold only this source's writer lock. Closing (including process exit)
        # releases the lock without clearing the durable reservation.
        with closing(sqlite3.connect(path, timeout=0, check_same_thread=False)) as db:
            try:
                db.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                raise RunBlocked(f"源计划正在运行或核实中：{key} ({error})") from error
            yield

    @staticmethod
    def _get(db: sqlite3.Connection, run_id: str) -> dict:
        row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        return dict(row)

    @staticmethod
    @contextmanager
    def _existing(project_root: Path) -> Iterator[sqlite3.Connection]:
        """Read an existing journal without bootstrapping a project or acquiring a lease."""
        path = project_root.resolve() / ".keygen" / "ai-runs.sqlite"
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            yield db

    @classmethod
    def lookup(cls, project_root: Path, run_id: str) -> dict:
        with cls._existing(project_root) as db:
            return cls._get(db, run_id)

    def get(self, run_id: str) -> dict:
        with self._transaction(read_only=True) as db:
            return self._get(db, run_id)

    @staticmethod
    def _pending(db: sqlite3.Connection) -> list[dict]:
        return [dict(row) for row in db.execute(f"SELECT * FROM runs WHERE {_PENDING} ORDER BY rowid")]

    @classmethod
    def list_pending(cls, project_root: Path) -> list[dict]:
        with cls._existing(project_root) as db:
            db.execute("SELECT run_id FROM runs LIMIT 0")
            return cls._pending(db)

    def pending(self) -> list[dict]:
        with self._transaction(read_only=True) as db:
            return self._pending(db)

    @contextmanager
    def reserve(
        self, *, run_id: str, source: Path, entry: Path, signature: str, output_dir: Path,
        thread_id: str, turn_id: str, call_id: str,
    ) -> Iterator[Reservation]:
        _require_text(run_id, signature, thread_id, turn_id, call_id)
        if not all(path.is_absolute() for path in (source, entry, output_dir)):
            raise ValueError("运行记录必须使用绝对路径。")
        source = source.resolve()
        key = os.path.normcase(str(source))
        with self._lease(key):
            with self._transaction() as db:
                conflict = db.execute(
                    f"SELECT run_id FROM runs WHERE (source_key=? AND {_PENDING}) "
                    "OR (thread_id=? AND call_id=?) OR run_id=? LIMIT 1",
                    (key, thread_id, call_id, run_id),
                ).fetchone()
                if conflict:
                    raise RunBlocked(f"同源运行尚未核实或调用已登记，禁止重复执行：{conflict['run_id']}")
                db.execute(
                    "INSERT INTO runs (run_id,source_key,source,entry,signature,output_dir,"
                    "thread_id,turn_id,call_id,started_at,status) VALUES (?,?,?,?,?,?,?,?,?,?,'running')",
                    (run_id, key, str(source), str(entry.resolve()), signature, str(output_dir.resolve()),
                     thread_id, turn_id, call_id, _now()),
                )
            reservation = Reservation()
            status = "unknown"
            try:
                yield reservation
                status = reservation._status
            finally:
                with self._transaction() as db:
                    updated = db.execute(
                        "UPDATE runs SET status=?,finished_at=? WHERE run_id=? AND status='running' "
                        "AND decision IS NULL AND source_key=?",
                        (status, _now(), run_id, key),
                    )
                    if updated.rowcount != 1:
                        raise RunBlocked(f"运行记录丢失或已改变：{run_id}")

    def reconcile(self, run_id: str, decision: str, evidence: str) -> dict:
        _require_text(run_id, evidence)
        if decision not in ("no_effect", "compensated"):
            raise ValueError("仅可核实为未生效或已补偿。")
        key = self.get(run_id)["source_key"]
        with self._lease(key), self._transaction() as db:
            record = self._get(db, run_id)
            if record["decision"] == decision and record["evidence"] == evidence:
                return record
            changed = db.execute(
                f"UPDATE runs SET decision=?,evidence=?,reconciled_at=? WHERE run_id=? AND source_key=? AND {_PENDING}",
                (decision, evidence, _now(), run_id, key),
            )
            if changed.rowcount != 1:
                raise RunBlocked(f"该运行已结束或核实内容冲突：{run_id}")
            return self._get(db, run_id)
