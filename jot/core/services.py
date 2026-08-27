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

"""The seams the coordinator talks through: transcription, insertion, capture.

Every one is a Protocol so the whole session lifecycle can be exercised headless
with fakes — no microphone, no network, no X server.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Protocol, runtime_checkable


class TranscriptionErrorKind(Enum):
    OFFLINE = auto()
    NETWORK = auto()
    #: Permanent request failure (400) — retrying is pointless.
    BAD_REQUEST = auto()
    #: 401 — the key itself was rejected.
    AUTH = auto()
    #: 403/404 — the key is fine but this model is gated, renamed, or unknown.
    #: Distinct from AUTH: "fix your key" is the WRONG advice here.
    MODEL_UNAVAILABLE = auto()
    #: 429 that is a real daily/hard quota.
    RATE_LIMITED_DAILY = auto()
    #: 429 per-minute throttle — clears on its own; retryable.
    RATE_LIMITED_TRANSIENT = auto()
    TIMEOUT = auto()
    EMPTY_TRANSCRIPT = auto()
    SAFETY_BLOCKED = auto()


class TranscriptionError(Exception):
    def __init__(
        self,
        kind: TranscriptionErrorKind,
        detail: str | None = None,
        model: str | None = None,
    ) -> None:
        super().__init__(detail or kind.name.lower())
        self.kind = kind
        self.detail = detail
        self.model = model

    def __repr__(self) -> str:
        return f"TranscriptionError({self.kind.name.lower()})"

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, TranscriptionError)
            and other.kind is self.kind
            and other.detail == self.detail
        )

    def __hash__(self) -> int:
        return hash((self.kind, self.detail))


@dataclass
class TranscriptionResult:
    raw_transcript: str
    cleaned_transcript: str
    model_id: str


@dataclass
class DictationContext:
    """Snapshot of where the user was dictating, captured at hotkey-down.

    macOS keyed this off the bundle identifier; on Linux the stable equivalent is
    the window's WM_CLASS (`code`, `org.gnome.Console`, `firefox`), with the X11
    window id standing in for the PID check that guards against focus theft.
    """

    #: WM_CLASS of the focused window at key-down — the tone map's key.
    target_app_id: str | None = None
    target_app_name: str | None = None
    target_pid: int | None = None
    #: X11 window id, or None on Wayland where no such handle is exposed.
    target_window: int | None = None


class InsertionOutcome(Enum):
    INSERTED = auto()
    FRONTMOST_CHANGED = auto()
    FELL_BACK_TO_CLIPBOARD = auto()
    #: A password field held focus — the text stays in History only, never on
    #: the clipboard.
    BLOCKED_SECURE_FIELD = auto()


@runtime_checkable
class TranscriptionServicing(Protocol):
    async def transcribe(
        self, audio_path: Path, duration_seconds: float, context: DictationContext
    ) -> TranscriptionResult:
        """Returns raw + cleaned transcript. Raises TranscriptionError."""
        ...


@runtime_checkable
class TextInserting(Protocol):
    async def insert(self, text: str, context: DictationContext) -> InsertionOutcome: ...


@dataclass
class AudioCaptureResult:
    """Result of a completed (or stopped) capture."""

    frames_written: int
    duration_seconds: float
    #: Seconds-from-start positions where a device change may have left a seam.
    gap_markers: list[float] = field(default_factory=list)
    #: Peak metered level (same 0..1 scale as `on_level`). Distinguishes "held the
    #: key in silence" from "spoke but transcription came back empty" (F9a vs F9b).
    peak_level: float = 1.0
    #: The same peak, computed from the bytes actually written to disk rather than
    #: from the tap. Logged alongside `peak_level` so the two can be compared.
    written_peak_level: float = 1.0
    #: False when NOTHING measured this session's loudness — no metered buffer, no
    #: written buffer. Callers must then assume speech and upload: a wasted
    #: round-trip costs a fraction of a cent, a discarded session costs the words.
    peak_is_trustworthy: bool = True


@runtime_checkable
class AudioCapturing(Protocol):
    """Seam for the coordinator so it can be tested headless with a fake recorder.

    Callbacks are plain attributes, assigned by the coordinator:

    on_level        ~10 Hz RMS level in 0..1, delivered on the capture thread.
    on_device_change  input device changed mid-recording (informational).
    on_write_failure  disk writes failed persistently (F22) — audio up to that
                      point is preserved; the coordinator finalizes early.
    on_engine_died    the engine died mid-recording and could not be revived. A
                      pill that keeps "listening" while nothing records is the
                      worst kind of word loss, so the coordinator finalizes with
                      what exists. The message describes the cause for the user.
    """

    on_level: object
    on_device_change: object
    on_write_failure: object
    on_engine_died: object

    def start(self, path: Path) -> None:
        """Starts the engine and begins writing WAV to `path` immediately."""
        ...

    async def stop(self) -> AudioCaptureResult:
        """Stops and finalizes the file, first draining the in-flight buffer so the
        tail of the last word is not discarded. Safe to call once."""
        ...
