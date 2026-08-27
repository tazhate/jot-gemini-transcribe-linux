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

"""A single dictation session's lifecycle as a pure transition function."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto


class DictationFailure(Enum):
    """Why a dictation session ended unsuccessfully. Copy for each case lives with
    the failure matrix (docs/design/product-reliability.md, F1-F24)."""

    #: Audio engine failed to start or died.
    AUDIO = auto()
    #: No input device exists at all.
    NO_MICROPHONE = auto()
    #: Zero buffers captured (engine race, F21) — never shown as an empty transcript.
    NO_AUDIO = auto()
    #: Transport-level failure after the silent retry (F1/F2/F6/F7/F8).
    NETWORK = auto()
    #: 401 — key invalid or revoked (F4/F19).
    AUTH = auto()
    #: 403/404 — key fine, model gated/renamed (points at Settings -> Advanced).
    MODEL_ACCESS = auto()
    #: 400 — permanent request failure.
    BAD_REQUEST = auto()
    #: 429 per-minute throttle — clears on its own, retryable from History.
    RATE_LIMITED = auto()
    #: 429 with a hard (daily) quota (F5).
    QUOTA_EXHAUSTED = auto()
    #: Deadline exceeded per TimeoutPolicy (F7).
    TIMEOUT = auto()
    #: Validation gate failed even after the verbatim retry (F9a/F10).
    VALIDATION = auto()
    #: API refused via safety block after verbatim retry (F12).
    SAFETY_BLOCKED = auto()
    #: Disk write failure (F22).
    STORAGE = auto()


class DictationOutcome(Enum):
    """Terminal outcome of a successful-enough session."""

    #: Text landed at the cursor via the insertion ladder.
    INSERTED = auto()
    #: Focus changed mid-flight; the user was offered a chip instead of a blind
    #: paste (F17).
    AWAITING_CHIP = auto()
    #: Ladder exhausted; text left on the clipboard with a visible hint (F16).
    COPIED_TO_CLIPBOARD = auto()
    #: A password field held focus at insert time — text lives in History only (F18).
    HELD_FOR_SECURE_FIELD = auto()
    #: Offline or transient failure; recording queued for auto-retry (F1).
    QUEUED_FOR_RETRY = auto()
    #: Silence-only audio (F9b) — kept in History, no error theatrics.
    SILENT = auto()


class StateKind(Enum):
    IDLE = auto()
    #: Hotkey went down: session folder created, audio engine starting.
    WARMING = auto()
    RECORDING = auto()
    #: Key released / stop pressed: engine stopping, WAV flushed, FLAC encoding.
    FINALIZING = auto()
    TRANSCRIBING = auto()
    INSERTING = auto()
    DONE = auto()
    CANCELLED = auto()
    FAILED = auto()


@dataclass(frozen=True)
class DictationState:
    """The state, plus the one payload each kind carries.

    `locked` is only meaningful for RECORDING, `outcome` for DONE, `failure` for
    FAILED — modelled as a frozen dataclass so states compare by value the way the
    Swift enum's associated values do.
    """

    kind: StateKind
    locked: bool = False
    outcome: DictationOutcome | None = None
    failure: DictationFailure | None = None

    @property
    def is_terminal(self) -> bool:
        return self.kind in (StateKind.DONE, StateKind.CANCELLED, StateKind.FAILED)

    def __repr__(self) -> str:  # readable logs; the dataclass default is noisy
        if self.kind is StateKind.RECORDING:
            return f"recording(locked={self.locked})"
        if self.kind is StateKind.DONE:
            return f"done({self.outcome.name.lower()})"
        if self.kind is StateKind.FAILED:
            return f"failed({self.failure.name.lower()})"
        return self.kind.name.lower()


IDLE = DictationState(StateKind.IDLE)
WARMING = DictationState(StateKind.WARMING)
FINALIZING = DictationState(StateKind.FINALIZING)
TRANSCRIBING = DictationState(StateKind.TRANSCRIBING)
INSERTING = DictationState(StateKind.INSERTING)
CANCELLED = DictationState(StateKind.CANCELLED)


def recording(locked: bool = False) -> DictationState:
    return DictationState(StateKind.RECORDING, locked=locked)


def done(outcome: DictationOutcome) -> DictationState:
    return DictationState(StateKind.DONE, outcome=outcome)


def failed(failure: DictationFailure) -> DictationState:
    return DictationState(StateKind.FAILED, failure=failure)


class EventKind(Enum):
    # Hotkey intents
    HOTKEY_BEGIN = auto()
    LOCK_IN = auto()
    FINALIZE = auto()
    CANCEL = auto()
    #: A non-modifier key was typed within the interruption window.
    ABORT_ACCIDENTAL = auto()

    # Audio
    ENGINE_STARTED = auto()
    ENGINE_FAILED = auto()
    AUDIO_FINALIZED = auto()
    NO_AUDIO_CAPTURED = auto()
    SILENCE_ONLY = auto()

    # Transcription
    TRANSCRIPT_READY = auto()
    TRANSCRIPT_FAILED = auto()
    QUEUED_FOR_RETRY = auto()

    # Insertion
    INSERTED = auto()
    INSERTION_FELL_BACK_TO_CLIPBOARD = auto()
    FRONTMOST_CHANGED_AWAITING_CHIP = auto()
    INSERTION_BLOCKED_SECURE = auto()


@dataclass(frozen=True)
class DictationEvent:
    kind: EventKind
    failure: DictationFailure | None = None

    def __repr__(self) -> str:
        if self.failure is not None:
            return f"{self.kind.name.lower()}({self.failure.name.lower()})"
        return self.kind.name.lower()


def event(kind: EventKind, failure: DictationFailure | None = None) -> DictationEvent:
    return DictationEvent(kind, failure)


def transition(state: DictationState, ev: DictationEvent) -> DictationState | None:
    """Pure transition function — the only place session-lifecycle rules live.

    Returns None for events that are invalid/ignored in the given state (stale
    completions, double events); callers log-and-drop those.
    """
    kind, ek = state.kind, ev.kind

    if kind is StateKind.IDLE:
        if ek is EventKind.HOTKEY_BEGIN:
            return WARMING
        return None

    if kind is StateKind.WARMING:
        if ek is EventKind.ENGINE_STARTED:
            return recording(locked=False)
        if ek is EventKind.ENGINE_FAILED:
            return failed(ev.failure or DictationFailure.AUDIO)
        if ek in (EventKind.CANCEL, EventKind.ABORT_ACCIDENTAL):
            return CANCELLED
        # Key released before the engine even reported started: still a real
        # dictation — finalize with whatever was captured (prewarm means audio
        # runs from t=0).
        if ek is EventKind.FINALIZE:
            return FINALIZING
        return None

    if kind is StateKind.RECORDING:
        if ek is EventKind.LOCK_IN and not state.locked:
            return recording(locked=True)
        if ek is EventKind.FINALIZE:
            return FINALIZING
        if ek in (EventKind.CANCEL, EventKind.ABORT_ACCIDENTAL):
            return CANCELLED
        if ek is EventKind.ENGINE_FAILED:
            # Mid-recording engine death: whatever hit the WAV is preserved; the
            # finalize path decides between transcribing the partial audio and
            # surfacing the error.
            return FINALIZING
        return None

    if kind is StateKind.FINALIZING:
        if ek is EventKind.AUDIO_FINALIZED:
            return TRANSCRIBING
        if ek is EventKind.NO_AUDIO_CAPTURED:
            return failed(DictationFailure.NO_AUDIO)
        if ek is EventKind.SILENCE_ONLY:
            return done(DictationOutcome.SILENT)
        if ek is EventKind.CANCEL:
            return CANCELLED
        return None

    if kind is StateKind.TRANSCRIBING:
        if ek is EventKind.TRANSCRIPT_READY:
            return INSERTING
        if ek is EventKind.SILENCE_ONLY:
            # Empty transcript on a very short clip = silence, not an error (F9b).
            return done(DictationOutcome.SILENT)
        if ek is EventKind.TRANSCRIPT_FAILED:
            return failed(ev.failure or DictationFailure.NETWORK)
        if ek is EventKind.QUEUED_FOR_RETRY:
            return done(DictationOutcome.QUEUED_FOR_RETRY)
        if ek is EventKind.CANCEL:
            return CANCELLED
        return None

    if kind is StateKind.INSERTING:
        # No cancel here: the text exists, History has it regardless.
        if ek is EventKind.INSERTED:
            return done(DictationOutcome.INSERTED)
        if ek is EventKind.INSERTION_FELL_BACK_TO_CLIPBOARD:
            return done(DictationOutcome.COPIED_TO_CLIPBOARD)
        if ek is EventKind.FRONTMOST_CHANGED_AWAITING_CHIP:
            return done(DictationOutcome.AWAITING_CHIP)
        if ek is EventKind.INSERTION_BLOCKED_SECURE:
            return done(DictationOutcome.HELD_FOR_SECURE_FIELD)
        return None

    return None


class SilenceReason(Enum):
    """Why a session ended with no speech.

    Deliberately NOT a payload on DictationOutcome.SILENT: the only thing that
    differs is the sentence shown in the pill, and widening the state machine for
    a copy change would be the wrong trade.
    """

    #: Genuinely quiet — a held key in a quiet room, or a muted mic.
    NO_SPEECH = auto()
    #: A loud room with nothing rising above it. The recording is KEPT, because a
    #: high absolute peak means the judgement could be wrong.
    TOO_NOISY = auto()
