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

"""Launch-time crash recovery (F14).

The MOST RECENT interrupted session is auto-transcribed (that is the one the user
actually lost mid-flow); older interrupted folders become manual "Recovered —
Retry" rows. Never auto-insert — the focus context is gone.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from ..audio.wav import repair_header
from ..core import file_layout, log
from ..core.services import DictationContext, TranscriptionServicing
from ..core.session_meta import SessionMeta, Status
from .history import HistoryStore


class RecoveryScanner:
    def __init__(self, store: HistoryStore, transcription: TranscriptionServicing) -> None:
        self._store = store
        self._transcription = transcription
        self.on_recovered: Callable[[str], None] | None = None

    async def scan_and_recover(self) -> None:
        # The reindex walks every recording folder and decodes every meta.json —
        # unbounded as history grows, and the hotkey is already armed by now, so a
        # key press would queue behind it on the event loop.
        await asyncio.to_thread(self._store.reindex)
        interrupted = self._store.interrupted_records()
        if not interrupted:
            return
        log.history.info("%d interrupted session(s) found", len(interrupted))

        for index, record in enumerate(interrupted):
            folder = record.folder_path
            meta = SessionMeta.read(folder)
            if meta is None:
                continue

            # Crashed AFTER the transcript was stored (mid-insertion): the text
            # exists — surface it without re-uploading anything. MUST come before
            # the audio check: under "Never keep audio" the WAV is already purged,
            # and the old order buried the recovered WORDS as a dead-end
            # "no_audio_file" failure.
            if meta.raw_transcript is not None:
                meta.status = Status.RECOVERED
                self._persist(meta, folder)
                if index == 0:
                    self._announce("Recovered your last dictation — it's in History")
                continue

            audio = file_layout.audio_wav(folder)
            if not audio.exists():
                meta.status = Status.FAILED
                meta.error_code = "no_audio_file"
                self._persist(meta, folder)
                continue

            # The WAV still carries the streaming size fields — a `kill -9` never
            # got to patch them. Fix them before anything tries to decode it.
            repair_header(audio)

            if index != 0:
                # Older interruptions: keep the audio, mark for manual retry.
                meta.status = Status.QUEUED_FOR_RETRY
                meta.error_code = meta.error_code or "recovered"
                self._persist(meta, folder)
                continue

            # Auto-transcribe only the most recent (quota-respectful).
            try:
                # Crashed sessions never wrote a duration — estimate from the file
                # so the network deadline scales properly.
                duration = (
                    meta.audio_duration_seconds
                    or file_layout.estimated_duration(audio)
                    or 60.0
                )
                result = await self._transcription.transcribe(
                    audio,
                    duration,
                    DictationContext(
                        target_app_id=meta.target_app_id,
                        target_app_name=meta.target_app_name,
                    ),
                )
            except Exception as error:  # noqa: BLE001 — any failure just queues it
                meta.status = Status.QUEUED_FOR_RETRY
                self._persist(meta, folder)
                log.history.warning("recovery transcription failed — queued (%r)", error)
                continue

            meta.raw_transcript = result.raw_transcript
            meta.cleaned_transcript = result.cleaned_transcript
            meta.model_id = result.model_id
            # Text ready, the user decides in History — never on the clipboard.
            meta.status = Status.RECOVERED
            self._persist(meta, folder)
            self._announce("Recovered your last dictation — it's in History")
            log.history.info("recovered %s", record.id)

    def _persist(self, meta: SessionMeta, folder) -> None:
        meta.write(folder)
        self._store.upsert(meta, folder)

    def _announce(self, message: str) -> None:
        if self.on_recovered:
            self.on_recovered(message)
