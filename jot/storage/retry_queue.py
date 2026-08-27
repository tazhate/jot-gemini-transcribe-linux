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

"""The offline queue (F1): drains on network-restored and on launch; one session
at a time; drained results NOTIFY and land in History — never auto-insert (focus
is long gone). Simple policy: no exponential ladders; the connectivity signal IS
the retry signal.
"""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum, auto

from ..core import file_layout, log
from ..core.services import (
    DictationContext,
    TranscriptionError,
    TranscriptionErrorKind,
    TranscriptionServicing,
)
from ..core.session_meta import SessionMeta, Status
from ..platform.network import ConnectivityWatcher
from .history import DictationRecord, HistoryStore


class RetryOutcome(Enum):
    """User-facing outcome of a manual Retry — a silent no-op reads as broken."""

    RECOVERED = auto()
    STILL_OFFLINE = auto()
    BLOCKED = auto()
    FAILED = auto()
    ALREADY_DONE = auto()
    BUSY = auto()


class _ProcessResult(Enum):
    RECOVERED = auto()
    STILL_OFFLINE = auto()
    BLOCKED = auto()
    FAILED = auto()
    SKIPPED = auto()


class RetryQueue:
    def __init__(self, store: HistoryStore, transcription: TranscriptionServicing) -> None:
        self._store = store
        self._transcription = transcription
        self._draining = False
        self._watcher: ConnectivityWatcher | None = None

        self.on_drained: Callable[[int], None] | None = None
        #: Fired once per blocked drain: the queue hit an account-level wall
        #: (auth / daily quota) — rows KEEP their queued promise and retry on the
        #: next external signal (launch, network flap, key change).
        self.on_drain_blocked: Callable[[TranscriptionError], None] | None = None

    def start(self) -> None:
        import asyncio

        loop = asyncio.get_running_loop()
        self._watcher = ConnectivityWatcher(lambda: loop.create_task(self.drain()))
        self._watcher.start()
        loop.create_task(self.drain())  # launch drain

    def stop(self) -> None:
        if self._watcher is not None:
            self._watcher.stop()
            self._watcher = None

    async def drain(self) -> None:
        if self._draining:
            return
        self._draining = True
        try:
            retryable = self._store.retryable_records()
            if not retryable:
                return
            recovered = 0
            for record in retryable:
                result, error = await self._process(record)
                if result is _ProcessResult.RECOVERED:
                    recovered += 1
                elif result is _ProcessResult.STILL_OFFLINE:
                    log.history.info("still offline — pausing drain")
                    if recovered and self.on_drained:
                        self.on_drained(recovered)
                    return
                elif result is _ProcessResult.BLOCKED:
                    # Auth / daily-quota walls apply to every remaining row: stop,
                    # keep their queued status, tell the user ONCE — never silently
                    # convert "will retry automatically" into permanent failures.
                    log.history.warning("drain blocked (%r) — keeping queue intact", error)
                    if recovered and self.on_drained:
                        self.on_drained(recovered)
                    if self.on_drain_blocked and error is not None:
                        self.on_drain_blocked(error)
                    return
            if recovered and self.on_drained:
                self.on_drained(recovered)
        finally:
            self._draining = False

    async def retry_single(self, record: DictationRecord) -> RetryOutcome:
        """Manual per-item retry (History context menu) — works on any record.
        Shares the draining guard so a manual retry can't double-process a record
        the drain is already sending."""
        if self._draining:
            return RetryOutcome.BUSY
        self._draining = True
        try:
            result, error = await self._process(record)
        finally:
            self._draining = False

        if result is _ProcessResult.RECOVERED:
            if self.on_drained:
                self.on_drained(1)
            return RetryOutcome.RECOVERED
        if result is _ProcessResult.STILL_OFFLINE:
            return RetryOutcome.STILL_OFFLINE
        if result is _ProcessResult.BLOCKED:
            if self.on_drain_blocked and error is not None:
                self.on_drain_blocked(error)
            return RetryOutcome.BLOCKED
        if result is _ProcessResult.FAILED:
            return RetryOutcome.FAILED
        return RetryOutcome.ALREADY_DONE

    async def _process(
        self, record: DictationRecord
    ) -> tuple[_ProcessResult, TranscriptionError | None]:
        folder = record.folder_path
        meta = SessionMeta.read(folder)
        if meta is None:
            return _ProcessResult.SKIPPED, None
        # Re-read status from disk: a concurrent path may have finished it already.
        if meta.status in (Status.AWAITING_CHIP, Status.INSERTED, Status.RECOVERED):
            return _ProcessResult.SKIPPED, None
        # Transcript already exists (crash after transcription, audio since purged):
        # recover the WORDS instead of dead-ending on missing audio.
        if meta.raw_transcript is not None:
            meta.status = Status.RECOVERED
            meta.error_code = None
            self._persist(meta, folder)
            return _ProcessResult.RECOVERED, None

        audio = file_layout.audio_wav(folder)
        if not audio.exists():
            meta.status = Status.FAILED
            meta.error_code = "audio_purged"
            self._persist(meta, folder)
            return _ProcessResult.FAILED, None

        try:
            result = await self._transcription.transcribe(
                audio,
                meta.audio_duration_seconds or file_layout.estimated_duration(audio) or 60.0,
                DictationContext(
                    target_app_id=meta.target_app_id, target_app_name=meta.target_app_name
                ),
            )
        except TranscriptionError as error:
            return self._handle_error(error, meta, folder)
        except Exception as error:  # noqa: BLE001
            # Non-TranscriptionError (a corrupt WAV the encoder rejects): mark it
            # failed so the queue never spins on it.
            log.history.error("unexpected error: %s", error)
            meta.status = Status.FAILED
            meta.error_code = "retry_unexpected"
            self._persist(meta, folder)
            return _ProcessResult.FAILED, None

        meta.raw_transcript = result.raw_transcript
        meta.cleaned_transcript = result.cleaned_transcript
        meta.model_id = result.model_id
        # RECOVERED, not AWAITING_CHIP: the text was never put on the clipboard, so
        # no chip may promise "Ready to paste".
        meta.status = Status.RECOVERED
        self._persist(meta, folder)
        return _ProcessResult.RECOVERED, None

    def _handle_error(
        self, error: TranscriptionError, meta: SessionMeta, folder
    ) -> tuple[_ProcessResult, TranscriptionError | None]:
        kind = error.kind
        if kind in (
            TranscriptionErrorKind.OFFLINE,
            TranscriptionErrorKind.NETWORK,
            TranscriptionErrorKind.TIMEOUT,
            TranscriptionErrorKind.RATE_LIMITED_TRANSIENT,
        ):
            return _ProcessResult.STILL_OFFLINE, error
        if kind in (TranscriptionErrorKind.AUTH, TranscriptionErrorKind.RATE_LIMITED_DAILY):
            # Account-level wall: NOT this row's fault. Keep its queued status
            # untouched so the promise survives to the next drain.
            return _ProcessResult.BLOCKED, error
        if kind is TranscriptionErrorKind.MODEL_UNAVAILABLE:
            meta.status = Status.FAILED
            meta.error_code = "model"
            meta.error_message = error.detail or f"model {error.model} not accessible"
        elif kind is TranscriptionErrorKind.BAD_REQUEST:
            # Permanent: mark failed so the queue never spins on it.
            meta.status = Status.FAILED
            meta.error_code = "bad_request"
            meta.error_message = error.detail
            log.history.warning("permanent failure for %s", meta.id)
        else:
            meta.status = Status.FAILED
            meta.error_code = f"retry_{kind.name.lower()}"
        self._persist(meta, folder)
        return _ProcessResult.FAILED, error

    def _persist(self, meta: SessionMeta, folder) -> None:
        meta.write(folder)
        self._store.upsert(meta, folder)
