# Copyright 2026 Google LLC
# Copyright 2026 Jot for Linux contributors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Queryable index over the session folders.

The folders remain the source of truth (one meta.json each); the database only
makes History fast to search and stats cheap. That is what makes `reindex()`
safe to run at launch and quarantine-and-rebuild a reasonable answer to
corruption.
"""

from __future__ import annotations

import datetime as dt
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from ..core import events, file_layout, log
from ..core.session_meta import SessionMeta, Status

#: History is a library of words plus things needing attention — never an event
#: log. Visible: anything with a transcript; retryable failures and offline-queued
#: items; long cancelled recordings (recoverable). Silent rows and short cancels
#: are discarded at the source and filtered here for legacy data. In-flight
#: statuses are NOT visible: the live session would surface in the attention shelf
#: with Retry/Discard controls that double-upload or destroy it mid-flight; crash
#: recovery reads them via interrupted_records() and normalizes each at launch.
_VISIBLE = """
    (raw_transcript IS NOT NULL OR cleaned_transcript IS NOT NULL
     OR status IN ('failed','queuedForRetry')
     OR (status = 'cancelled' AND duration_seconds >= 10))
    AND status != 'silent'
"""


@dataclass
class DictationRecord:
    id: str
    folder: str
    started_at: dt.datetime
    status: str
    target_app_name: str | None = None
    target_app_id: str | None = None
    duration_seconds: float | None = None
    raw_transcript: str | None = None
    cleaned_transcript: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    pipeline_seconds: float | None = None

    @property
    def display_text(self) -> str:
        return self.cleaned_transcript or self.raw_transcript or ""

    @property
    def folder_path(self) -> Path:
        return Path(self.folder)

    @classmethod
    def from_meta(cls, meta: SessionMeta, folder: Path) -> DictationRecord:
        return cls(
            id=str(meta.id),
            folder=str(folder),
            started_at=meta.started_at,
            status=meta.status.value,
            target_app_name=meta.target_app_name,
            target_app_id=meta.target_app_id,
            duration_seconds=meta.audio_duration_seconds,
            raw_transcript=meta.raw_transcript,
            cleaned_transcript=meta.cleaned_transcript,
            error_code=meta.error_code,
            error_message=meta.error_message,
            pipeline_seconds=meta.pipeline_seconds,
        )

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> DictationRecord:
        started = row["started_at"]
        try:
            when = dt.datetime.fromisoformat(started)
        except (TypeError, ValueError):
            when = dt.datetime.now()
        return cls(
            id=row["id"],
            folder=row["folder"],
            started_at=when,
            status=row["status"],
            target_app_name=row["target_app_name"],
            target_app_id=row["target_app_id"],
            duration_seconds=row["duration_seconds"],
            raw_transcript=row["raw_transcript"],
            cleaned_transcript=row["cleaned_transcript"],
            error_code=row["error_code"],
            error_message=row["error_message"],
            pipeline_seconds=row["pipeline_seconds"],
        )


@dataclass(frozen=True)
class Stats:
    total_words: int
    total_dictations: int
    average_wpm: int


class HistoryStore:
    def __init__(self, database_path: Path | None = None) -> None:
        self.path = database_path or file_layout.history_db()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = self._open_or_recreate()
        self._migrate()

    def _open_or_recreate(self) -> sqlite3.Connection:
        """A corrupt index must not disable history and recovery forever — the
        folders are the source of truth and reindex() rebuilds from them, so
        quarantine and start clean."""
        try:
            connection = self._connect()
            # Probe readability so corruption surfaces here, not at first query.
            connection.execute("PRAGMA schema_version").fetchone()
            return connection
        except sqlite3.DatabaseError as error:
            log.history.error("open failed (%s) — quarantining and recreating index", error)
            quarantine = self.path.with_suffix(f".corrupt-{int(time.time())}.sqlite")
            try:
                shutil.move(str(self.path), str(quarantine))
            except OSError:
                self.path.unlink(missing_ok=True)
            return self._connect()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), check_same_thread=False)
        connection.row_factory = sqlite3.Row
        # WAL + NORMAL: the folders are the source of truth and reindex() rebuilds
        # the index from them, so a rollback journal's per-write fsync buys nothing
        # but launch stalls.
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
        return connection

    def _migrate(self) -> None:
        with self._lock, self._connection as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS dictation (
                    id TEXT PRIMARY KEY,
                    folder TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    target_app_name TEXT,
                    target_app_id TEXT,
                    duration_seconds REAL,
                    raw_transcript TEXT,
                    cleaned_transcript TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    pipeline_seconds REAL
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS dictation_started_at ON dictation(started_at)"
            )
            connection.execute("CREATE INDEX IF NOT EXISTS dictation_status ON dictation(status)")

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    # MARK: - Writes

    def upsert(self, meta: SessionMeta, folder: Path) -> None:
        record = DictationRecord.from_meta(meta, folder)
        try:
            with self._lock, self._connection as connection:
                connection.execute(
                    """
                    INSERT INTO dictation (id, folder, started_at, status, target_app_name,
                        target_app_id, duration_seconds, raw_transcript, cleaned_transcript,
                        error_code, error_message, pipeline_seconds)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET
                        folder=excluded.folder, started_at=excluded.started_at,
                        status=excluded.status, target_app_name=excluded.target_app_name,
                        target_app_id=excluded.target_app_id,
                        duration_seconds=excluded.duration_seconds,
                        raw_transcript=excluded.raw_transcript,
                        cleaned_transcript=excluded.cleaned_transcript,
                        error_code=excluded.error_code, error_message=excluded.error_message,
                        pipeline_seconds=excluded.pipeline_seconds
                    """,
                    (
                        record.id, record.folder, record.started_at.isoformat(), record.status,
                        record.target_app_name, record.target_app_id, record.duration_seconds,
                        record.raw_transcript, record.cleaned_transcript, record.error_code,
                        record.error_message, record.pipeline_seconds,
                    ),
                )
        except sqlite3.Error as error:
            log.history.error("upsert failed: %s", error)
            return
        events.post(events.HISTORY_CHANGED)

    def delete(self, record_id: str, remove_folder: bool) -> None:
        try:
            with self._lock, self._connection as connection:
                row = connection.execute(
                    "SELECT folder FROM dictation WHERE id = ?", (record_id,)
                ).fetchone()
                connection.execute("DELETE FROM dictation WHERE id = ?", (record_id,))
        except sqlite3.Error as error:
            log.history.error("delete failed: %s", error)
            return
        if remove_folder and row is not None:
            shutil.rmtree(row["folder"], ignore_errors=True)
        events.post(events.HISTORY_CHANGED)

    def delete_all(self, remove_folders: bool, sparing: Path | None = None) -> None:
        try:
            with self._lock, self._connection as connection:
                connection.execute("DELETE FROM dictation")
        except sqlite3.Error as error:
            log.history.error("delete_all failed: %s", error)
        events.post(events.HISTORY_CHANGED)
        if not remove_folders:
            return
        # Sweep the DIRECTORY, not the query — the visible-records filter hides
        # cancelled sessions whose audio would otherwise survive. The live
        # session's folder is spared.
        spared = sparing.resolve() if sparing else None
        for folder in _folders():
            if spared is not None and folder.resolve() == spared:
                continue
            shutil.rmtree(folder, ignore_errors=True)

    def reindex(self, recordings_root: Path | None = None) -> None:
        """Rebuild the index from the folders on disk (launch reconciliation).

        Folders are the source of truth: rows whose folders vanished (external
        cleanup, a file manager deletion) are pruned, never shown as ghosts.
        """
        for folder in _folders(recordings_root):
            meta = SessionMeta.read(folder)
            if meta is not None:
                self.upsert(meta, folder)
        # Prune orphaned rows — from the UNFILTERED table. records() hides
        # silent/short-cancelled rows, and exactly those would otherwise linger
        # forever as invisible ghosts after external folder cleanup.
        try:
            with self._lock:
                rows = self._connection.execute("SELECT id, folder FROM dictation").fetchall()
        except sqlite3.Error:
            return
        orphans = [row["id"] for row in rows if not Path(row["folder"]).exists()]
        for orphan in orphans:
            self.delete(orphan, remove_folder=False)
        if orphans:
            log.history.info("reindex pruned %d orphaned row(s)", len(orphans))

    # MARK: - Reads

    def records(self, query: str | None = None, limit: int = 500) -> list[DictationRecord]:
        try:
            with self._lock:
                if query and query.strip():
                    # Escape LIKE wildcards so "100%" finds "100%".
                    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    pattern = f"%{escaped}%"
                    rows = self._connection.execute(
                        f"""SELECT * FROM dictation WHERE
                            (raw_transcript LIKE ? ESCAPE '\\'
                             OR cleaned_transcript LIKE ? ESCAPE '\\'
                             OR target_app_name LIKE ? ESCAPE '\\')
                            AND {_VISIBLE}
                            ORDER BY started_at DESC LIMIT ?""",
                        (pattern, pattern, pattern, limit),
                    ).fetchall()
                else:
                    rows = self._connection.execute(
                        f"SELECT * FROM dictation WHERE {_VISIBLE} "
                        "ORDER BY started_at DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
        except sqlite3.Error as error:
            log.history.error("query failed: %s", error)
            return []
        return [DictationRecord.from_row(row) for row in rows]

    def all_ids(self) -> list[str]:
        """Every row id, visibility filter bypassed — test-only observability."""
        with self._lock:
            rows = self._connection.execute(
                "SELECT id FROM dictation ORDER BY started_at"
            ).fetchall()
        return [row["id"] for row in rows]

    def retryable_records(self) -> list[DictationRecord]:
        """Sessions the RetryQueue should drain: offline-queued plus transient
        failures. Deliberately NOT every failure — "tooNoisy" and permanent
        rejections must never re-upload on their own."""
        with self._lock:
            rows = self._connection.execute(
                """SELECT * FROM dictation
                   WHERE status = ? OR (status = ? AND error_code IN (?,?,?))
                   ORDER BY started_at ASC""",
                (Status.QUEUED_FOR_RETRY.value, Status.FAILED.value,
                 "network", "timeout", "rate_limit"),
            ).fetchall()
        return [DictationRecord.from_row(row) for row in rows]

    def interrupted_records(self) -> list[DictationRecord]:
        """Non-terminal sessions found at launch = the app died mid-flight."""
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM dictation WHERE status IN (?,?,?) ORDER BY started_at DESC",
                (Status.RECORDING.value, Status.RECORDED.value, Status.TRANSCRIBING.value),
            ).fetchall()
        return [DictationRecord.from_row(row) for row in rows]

    def stats(self) -> Stats:
        try:
            with self._lock:
                rows = self._connection.execute(
                    "SELECT cleaned_transcript, duration_seconds FROM dictation "
                    "WHERE cleaned_transcript IS NOT NULL"
                ).fetchall()
        except sqlite3.Error:
            return Stats(0, 0, 0)
        words = 0
        timed_words = 0
        speech = 0.0
        for row in rows:
            # Whitespace-aware split (newlines count too).
            count = len((row["cleaned_transcript"] or "").split())
            words += count
            duration = row["duration_seconds"]
            if duration and duration > 0:
                timed_words += count
                speech += duration
        # WPM only over rows that actually have a duration.
        wpm = int(timed_words / (speech / 60)) if speech > 10 else 0
        return Stats(total_words=words, total_dictations=len(rows), average_wpm=wpm)


def _folders(recordings_root: Path | None = None) -> list[Path]:
    root = recordings_root or file_layout.recordings_root()
    try:
        return [entry for entry in root.iterdir() if entry.is_dir()]
    except OSError:
        return []
