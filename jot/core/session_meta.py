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

"""Per-dictation metadata, persisted as meta.json in the session folder.

Written at every status transition so crash recovery can tell exactly how far a
session got. Terminal-status writes are the source of truth for "was anything
lost?"
"""

from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from . import file_layout, log


class Status(StrEnum):
    RECORDING = "recording"
    #: Audio finalized on disk; transcription not yet complete.
    RECORDED = "recorded"
    TRANSCRIBING = "transcribing"
    INSERTED = "inserted"
    COPIED_TO_CLIPBOARD = "copiedToClipboard"
    AWAITING_CHIP = "awaitingChip"
    HELD_SECURE = "heldSecure"
    QUEUED_FOR_RETRY = "queuedForRetry"
    #: Transcribed after a crash/offline drain — the text was NEVER put on the
    #: clipboard, so no UI may promise "Ready to paste".
    RECOVERED = "recovered"
    SILENT = "silent"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass
class SessionMeta:
    id: uuid.UUID
    started_at: dt.datetime
    status: Status
    target_app_id: str | None = None
    target_app_name: str | None = None
    audio_duration_seconds: float | None = None
    #: Device-change gap markers: seconds-from-start where audio may have a seam.
    gap_markers: list[float] = field(default_factory=list)
    raw_transcript: str | None = None
    cleaned_transcript: str | None = None
    error_code: str | None = None
    #: Human-relevant API error detail (e.g. the 404 body naming the model).
    error_message: str | None = None
    model_id: str | None = None
    #: Key-up -> terminal-state latency, for the local stats overlay.
    pipeline_seconds: float | None = None
    #: How loud the room was and how loud the speech got. Recorded on EVERY
    #: session regardless of settings: these are the numbers that let the noise
    #: thresholds be calibrated from real dictations instead of guessed.
    noise_floor_dbfs: float | None = None
    speech_peak_dbfs: float | None = None

    def to_dict(self) -> dict:
        return {
            "id": str(self.id),
            "startedAt": self.started_at.isoformat(),
            "status": self.status.value,
            "targetAppID": self.target_app_id,
            "targetAppName": self.target_app_name,
            "audioDurationSeconds": self.audio_duration_seconds,
            "gapMarkers": self.gap_markers,
            "rawTranscript": self.raw_transcript,
            "cleanedTranscript": self.cleaned_transcript,
            "errorCode": self.error_code,
            "errorMessage": self.error_message,
            "modelID": self.model_id,
            "pipelineSeconds": self.pipeline_seconds,
            "noiseFloorDBFS": self.noise_floor_dbfs,
            "speechPeakDBFS": self.speech_peak_dbfs,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> SessionMeta:
        return cls(
            id=uuid.UUID(raw["id"]),
            started_at=dt.datetime.fromisoformat(raw["startedAt"]),
            status=Status(raw["status"]),
            target_app_id=raw.get("targetAppID"),
            target_app_name=raw.get("targetAppName"),
            audio_duration_seconds=raw.get("audioDurationSeconds"),
            gap_markers=list(raw.get("gapMarkers") or []),
            raw_transcript=raw.get("rawTranscript"),
            cleaned_transcript=raw.get("cleanedTranscript"),
            error_code=raw.get("errorCode"),
            error_message=raw.get("errorMessage"),
            model_id=raw.get("modelID"),
            pipeline_seconds=raw.get("pipelineSeconds"),
            noise_floor_dbfs=raw.get("noiseFloorDBFS"),
            speech_peak_dbfs=raw.get("speechPeakDBFS"),
        )

    def write(self, folder: Path) -> None:
        """Atomic: temp file in the same directory, fsync, rename. A half-written
        meta.json after a crash would make recovery misjudge how far the session got.
        """
        target = file_layout.meta_json(folder)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=str(folder), prefix=".meta-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(self.to_dict(), handle, indent=2, sort_keys=True)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, target)
            except BaseException:
                Path(tmp_path).unlink(missing_ok=True)
                raise
        except OSError as error:
            log.history.error("SessionMeta: write failed for %s: %s", self.id, error)

    @staticmethod
    def read(folder: Path) -> SessionMeta | None:
        try:
            raw = json.loads(file_layout.meta_json(folder).read_text(encoding="utf-8"))
            return SessionMeta.from_dict(raw)
        except (OSError, ValueError, KeyError):
            return None
