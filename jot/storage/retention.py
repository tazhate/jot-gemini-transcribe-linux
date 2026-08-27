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

"""Audio retention: purge audio files after N days while KEEPING transcripts and
meta forever (until the user deletes them). Audio is never deleted before a
transcript exists — that would break Retry.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from ..core import file_layout, log
from ..core.session_meta import SessionMeta, Status
from .settings import SettingsStore


class RetentionPolicy:
    def __init__(self, audio_retention_days: int | None = None) -> None:
        self.audio_retention_days = (
            audio_retention_days
            if audio_retention_days is not None
            else SettingsStore().audio_retention_days
        )

    def purge_expired_audio(
        self, recordings_root: Path | None = None, now: dt.datetime | None = None
    ) -> int:
        """Returns the number of audio files removed."""
        # 0 = keep forever; -1 = "Never keep audio": purge immediately once a
        # transcript exists.
        if self.audio_retention_days == 0:
            return 0
        moment = now or dt.datetime.now()
        cutoff = (
            moment + dt.timedelta(seconds=60)  # everything eligible, incl. just-finished
            if self.audio_retention_days < 0
            else moment - dt.timedelta(days=self.audio_retention_days)
        )
        root = recordings_root or file_layout.recordings_root()
        try:
            folders = [entry for entry in root.iterdir() if entry.is_dir()]
        except OSError:
            return 0

        purged = 0
        for folder in folders:
            meta = SessionMeta.read(folder)
            if meta is None:
                continue
            # Transcript-less cancelled rows are retention-IMMUNE: their audio is
            # the only artifact (the >=10s keep rule preserved it precisely so Retry
            # works), and History advertises "audio kept". Purging it made that row
            # a lie with a dead-end Retry.
            if meta.raw_transcript is None and meta.status is not Status.SILENT:
                continue
            started = meta.started_at
            if started.tzinfo is not None and cutoff.tzinfo is None:
                started = started.replace(tzinfo=None)
            if started >= cutoff:
                continue
            for audio in (file_layout.audio_wav(folder), file_layout.audio_flac(folder)):
                if audio.exists():
                    audio.unlink(missing_ok=True)
                    purged += 1
        if purged:
            log.history.info("purged %d audio file(s) older than %dd",
                             purged, self.audio_retention_days)
        return purged
