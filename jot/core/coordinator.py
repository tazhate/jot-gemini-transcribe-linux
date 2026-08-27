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

"""The brain: translates hotkey intents into session lifecycle via the pure state
machine, drives audio -> transcription -> insertion, and owns the per-session
folder and meta.json writes.

Everything here runs on ONE asyncio event loop. The hotkey backends live on their
own threads and hand intents over with `loop.call_soon_threadsafe`; the GTK layer
observes through the `on_*` callbacks and marshals to the UI thread itself. That
keeps this file free of GTK, X11 and network imports, which is what makes the
whole session lifecycle testable headless.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import shutil
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from . import file_layout, log
from .audio_level import (
    level_from_rms,  # noqa: F401  (re-exported for callers)
    rms_from_level,
)
from .hotkey_grammar import HotkeyIntent
from .noise_floor import NoiseFloorEstimator
from .services import (
    AudioCaptureResult,
    AudioCapturing,
    DictationContext,
    InsertionOutcome,
    TextInserting,
    TranscriptionError,
    TranscriptionErrorKind,
    TranscriptionServicing,
)
from .session_meta import SessionMeta, Status
from .state_machine import (
    CANCELLED,
    IDLE,
    DictationFailure,
    DictationOutcome,
    DictationState,
    EventKind,
    SilenceReason,
    StateKind,
    event,
    transition,
)

COACH_TIP = "Hold to talk · tap Space while holding for hands-free"


class Tuning:
    """Every threshold the session lifecycle turns on, in one place."""

    #: Below this metered peak the user simply didn't speak (F9b). The scale
    #: matches the capture engine's on_level; whisper-quiet speech peaks well above it.
    SILENCE_PEAK_THRESHOLD = 0.06
    #: Clips shorter than this can't contain a word — never sent to the API
    #: (a 0.19s blip once got uploaded, errored, and showed as Failed).
    MINIMUM_SENDABLE_DURATION = 0.4
    #: Zero frames on a hold shorter than this is an accidental blip, not an
    #: engine failure — the first buffer simply hadn't arrived yet.
    BLIP_HOLD_THRESHOLD = 0.8
    #: Releasing the key a beat before the last word is finished is a NORMAL human
    #: gesture — the hand anticipates the mouth. When the user is still speaking at
    #: key-up, keep capturing until they actually stop. Costs nothing in the common
    #: case: already-quiet releases stop instantly.
    TRAILING_SPEECH_THRESHOLD = 0.08
    #: Quiet this long => they finished the word.
    TRAILING_QUIET_TO_STOP = 0.25
    #: Hard cap so a noisy room can never hold a session open.
    TRAILING_CAPTURE_CAP = 1.5
    #: How far above the measured room a level must sit to still read as speech.
    #: Only ever raises the bar from TRAILING_SPEECH_THRESHOLD, never lowers it.
    TRAILING_FLOOR_MARGIN_DB = 3.0
    #: The session must have shown at least this much separation between speech and
    #: room before we trust its energy readings enough to stop early.
    TRAILING_TRUST_SNR = 12.0
    #: A mis-estimated floor must never make ordinary speech read as quiet.
    TRAILING_RELATIVE_CAP = 0.30
    #: Nothing rose this far above the room => nobody spoke, whatever the absolute
    #: peak says. Used to classify an empty transcript honestly.
    EMPTY_TRANSCRIPT_SNR_THRESHOLD = 8.0
    #: A discard needs BOTH a quiet absolute peak and no separation from the room.
    #: This clause can only ever prevent a discard, never cause one.
    DISCARD_SNR_THRESHOLD = 6.0
    #: F20: soft warning at 9:00, hard stop + transcribe at 10:00.
    RECORDING_WARN_SECONDS = 540.0
    RECORDING_CAP_SECONDS = 600.0
    #: Cancelled recordings at least this long stay recoverable in History — an
    #: accidental Esc after minutes of dictation must not destroy the words.
    CANCEL_KEEP_THRESHOLD = 10.0


class Session:
    def __init__(self, session_id: uuid.UUID, folder: Path, started_at: dt.datetime,
                 context: DictationContext, meta: SessionMeta) -> None:
        self.id = session_id
        self.folder = folder
        self.started_at = started_at
        self.context = context
        self.meta = meta
        #: Peak mic level from capture — silence vs dropped-transcript evidence.
        self.peak_level = 1.0


class DictationCoordinator:
    def __init__(
        self,
        audio_factory: Callable[[], AudioCapturing],
        transcription: TranscriptionServicing,
        insertion: TextInserting,
        context_provider: Callable[[], DictationContext] = DictationContext,
        now: Callable[[], dt.datetime] = dt.datetime.now,
        noise_handling_enabled: Callable[[], bool] = lambda: False,
        secure_input_active: Callable[[], bool] = lambda: False,
    ) -> None:
        self._audio_factory = audio_factory
        self._transcription = transcription
        self._insertion = insertion
        self._context_provider = context_provider
        #: Injectable clock so hold-duration classification is testable.
        self._now = now
        #: Injectable so the noise behaviours can be exercised both ways headlessly.
        self._noise_handling_enabled = noise_handling_enabled
        #: Injectable because the real check reads the focused window's state —
        #: left un-injected, every begin-a-session test would depend on whatever
        #: happens to be focused on a contributor's machine.
        self._secure_input_active = secure_input_active

        self.state: DictationState = IDLE
        self.mic_level = 0.0
        self.last_result: str | None = None
        self.last_silence_reason = SilenceReason.NO_SPEECH

        # Observable surface for the HUD / tray. Assigned by the UI layer.
        self.on_state_change: Callable[[DictationState], None] | None = None
        self.on_level: Callable[[float], None] | None = None
        self.on_hint: Callable[[str], None] | None = None
        #: Fired after every meta.json write — the app mirrors sessions into HistoryStore.
        self.on_session_update: Callable[[SessionMeta, Path], None] | None = None
        #: Fired when a session's artifacts were discarded entirely (blips, no-speech,
        #: short cancels) — the app removes its History row. Disk mirrors the UI:
        #: what History doesn't show, we don't store.
        self.on_session_discard: Callable[[uuid.UUID], None] | None = None

        self._session: Session | None = None
        self._capture: AudioCapturing | None = None
        #: Most recent metered level — decides whether the user was mid-word when
        #: they released the key.
        self._latest_level = 0.0
        #: How loud the room is. Always measured, never in charge: what it feeds is
        #: gated on `_noise_handling_active`, what it records is not.
        self._noise_floor = NoiseFloorEstimator()
        #: The experiment's state, read ONCE at key-down. A toggle flipped while the
        #: pill is up must not change the rules the live recording is judged by.
        self._noise_handling_active = False
        #: Space-lock (or UI hands-free) that arrived while the engine was still
        #: coming up — applied on engine-started, cleared when the session ends.
        self._pending_lock_in = False
        self._cap_warn_task: asyncio.Task | None = None
        self._cap_stop_task: asyncio.Task | None = None
        #: The in-flight transcription task — cancelled when the user cancels the
        #: session (Esc previously left the network work running).
        self._in_flight_task: asyncio.Task | None = None
        self._start_task: asyncio.Task | None = None

    # MARK: - Observable surface

    @property
    def active_session_folder(self) -> Path | None:
        """Folder of the live session, if any — Delete All must not sweep it."""
        return self._session.folder if self._session else None

    def clear_last_result(self) -> None:
        """"Delete All History" should also forget the paste-last buffer — a user
        wiping their words expects them gone from everywhere we hold them."""
        self.last_result = None

    def _set_state(self, state: DictationState) -> None:
        self.state = state
        if self.on_state_change:
            self.on_state_change(state)

    def _hint(self, message: str | None) -> None:
        if message and self.on_hint:
            self.on_hint(message)

    # MARK: - Hotkey entry point

    def handle(self, intent: HotkeyIntent) -> bool:
        """Returns whether the intent was ACCEPTED — a refused BEGIN (secure field,
        session already active) must reach the hotkey grammar, or a Space-lock on
        the refused session strands it in LOCKED and eats the next dictation."""
        if intent is HotkeyIntent.BEGIN:
            return self._begin_session()
        if intent is HotkeyIntent.LOCK_IN:
            # Engine start is deferred a tick (and Bluetooth mics take longer): a
            # lock arriving during warming must not be dropped — latch it and apply
            # the moment the engine reports started.
            if self.state.kind is StateKind.WARMING:
                self._pending_lock_in = True
                return True
            return self._apply(event(EventKind.LOCK_IN))
        if intent is HotkeyIntent.FINALIZE:
            self._finalize_session()
            return True
        if intent is HotkeyIntent.CANCEL:
            self._cancel_session(hint=None)
            return True
        if intent is HotkeyIntent.SHORT_TAP_HINT:
            self._handle_short_tap()
            return True
        if intent is HotkeyIntent.ABORT_ACCIDENTAL:
            self._handle_accidental_chord()
            return True
        return False

    def _handle_accidental_chord(self) -> None:
        """An accidental chord is context-sensitive for the same reason as a short
        tap (a chord must NEVER destroy someone else's session):
          - hands-free recording -> the press was a stop gesture on a UI-started
            session (grammar-locked sessions finalize on key-down and never reach
            here) — finalize, don't destroy the words
          - the chord's own young session (warming / unlocked) -> silent cancel
          - a session in flight -> ignored; the transcript is sacred
        """
        kind = self.state.kind
        if kind is StateKind.RECORDING and self.state.locked:
            self._finalize_session()
        elif kind in (StateKind.WARMING, StateKind.RECORDING):
            self._cancel_session(hint=None)
        elif kind in (StateKind.FINALIZING, StateKind.TRANSCRIBING, StateKind.INSERTING):
            log.session.info("accidental chord ignored — session in flight")

    def _handle_short_tap(self) -> None:
        """A quick tap is context-sensitive (a tap must NEVER destroy someone
        else's session):
          - hands-free recording -> the tap STOPS it (finalize)
          - the tap's own young session (warming / unlocked recording) -> cancel + coach
          - a session in flight -> ignored; the transcript is sacred
          - idle/terminal -> just the coaching hint
        """
        kind = self.state.kind
        if kind is StateKind.RECORDING and self.state.locked:
            self._finalize_session()
        elif kind in (StateKind.WARMING, StateKind.RECORDING):
            self._cancel_session(hint=COACH_TIP)
        elif kind in (StateKind.FINALIZING, StateKind.TRANSCRIBING, StateKind.INSERTING):
            log.session.info("short tap ignored — session in flight")
        else:
            self._hint(COACH_TIP)

    # MARK: - Session lifecycle

    def _begin_session(self) -> bool:
        if not (self.state.kind is StateKind.IDLE or self.state.is_terminal):
            log.session.info("begin ignored: session already active (%r)", self.state)
            return False
        # F18: never record over a password field.
        if self._secure_input_active():
            self._hint("Can't dictate here — a password field has focus")
            log.session.info("begin refused: password field focused")
            return False

        self._set_state(IDLE)
        self._pending_lock_in = False  # never inherit a stale latch from a dead session
        self._apply(event(EventKind.HOTKEY_BEGIN))

        session_id = uuid.uuid4()
        started_at = self._now()
        try:
            folder = file_layout.make_session_folder(session_id, started_at)
            context = self._context_provider()
            meta = SessionMeta(id=session_id, started_at=started_at, status=Status.RECORDING)
            meta.target_app_id = context.target_app_id
            meta.target_app_name = context.target_app_name
            meta.write(folder)
            self._session = Session(session_id, folder, started_at, context, meta)

            self._noise_floor = NoiseFloorEstimator()
            self._noise_handling_active = self._noise_handling_enabled()

            capture = self._audio_factory()
            self._capture = capture
            capture.on_level = self._on_capture_level
            capture.on_device_change = self._on_device_change
            capture.on_write_failure = self._handle_write_failure
            capture.on_engine_died = self._handle_engine_death
            # Prewarm-on-keydown: the engine starts before grammar classification so
            # t=0 audio is never lost. Deferred one loop turn because engine start
            # can block for hundreds of ms on a freshly-connected Bluetooth mic, and
            # the pill cannot paint until this function returns — the key press must
            # be acknowledged instantly.
            loop = asyncio.get_running_loop()
            self._start_task = loop.create_task(
                self._start_capture_if_still_warming(capture, session_id, folder)
            )
            return True
        except OSError as error:
            log.audio.error("session setup failed: %s", error)
            self._apply(event(EventKind.ENGINE_FAILED, DictationFailure.AUDIO))
            self._capture = None
            self._discard_session_artifacts()
            self._session = None
            return False

    async def _start_capture_if_still_warming(
        self, capture: AudioCapturing, session_id: uuid.UUID, folder: Path
    ) -> None:
        """The deferred half of _begin_session. The session may already be gone by
        the time this runs (Esc during warming, a blip release) — starting the mic
        for a dead session would record with no session to own the audio."""
        await asyncio.sleep(0)
        if (
            self._session is None
            or self._session.id != session_id
            or self._capture is not capture
            or self.state.kind is not StateKind.WARMING
        ):
            log.audio.info("engine start skipped — session moved on before the mic came up")
            return
        try:
            capture.start(file_layout.audio_wav(folder))
        except Exception as error:  # noqa: BLE001 — every backend failure lands here
            log.audio.error("audio engine failed to start: %s", error)
            # Honest failure taxonomy: "Mic didn't start" is wrong advice on a
            # machine with no input device at all. And zero frames were captured, so
            # there is NOTHING to store — a "Failed" History row with a dead-end
            # Retry would be a lie.
            failure = (
                DictationFailure.NO_MICROPHONE
                if getattr(error, "no_input_device", False)
                else DictationFailure.AUDIO
            )
            self._apply(event(EventKind.ENGINE_FAILED, failure))
            failed_engine, self._capture = self._capture, None
            if failed_engine is not None:
                # Release the failed engine and its open file handle.
                asyncio.get_running_loop().create_task(_quietly_stop(failed_engine))
            self._discard_session_artifacts()
            self._session = None
            return

        self._apply(event(EventKind.ENGINE_STARTED))
        if self._pending_lock_in:
            self._pending_lock_in = False
            self._apply(event(EventKind.LOCK_IN))
        self._start_cap_timers()

    # MARK: - Recording cap (F20) and disk failure (F22)

    def _start_cap_timers(self) -> None:
        loop = asyncio.get_running_loop()
        self._cap_warn_task = loop.create_task(self._cap_warn())
        self._cap_stop_task = loop.create_task(self._cap_stop())

    async def _cap_warn(self) -> None:
        await asyncio.sleep(Tuning.RECORDING_WARN_SECONDS)
        if self.state.kind is StateKind.RECORDING:
            self._hint("One minute left — 10-minute limit")

    async def _cap_stop(self) -> None:
        await asyncio.sleep(Tuning.RECORDING_CAP_SECONDS)
        if self.state.kind is StateKind.RECORDING:
            log.session.info("recording cap reached — finalizing")
            self._finalize_session()

    def _stop_cap_timers(self) -> None:
        for task in (self._cap_warn_task, self._cap_stop_task):
            if task is not None:
                task.cancel()
        self._cap_warn_task = None
        self._cap_stop_task = None

    def _handle_write_failure(self) -> None:
        if self.state.kind is not StateKind.RECORDING:
            return
        log.audio.error("sustained WAV write failures — finalizing with what we have (F22)")
        self._update_meta(lambda meta: setattr(meta, "error_code", "disk_write"))
        self._finalize_session()

    def _handle_engine_death(self, message: str) -> None:
        """Engine died mid-recording and could not be revived: a pill that keeps
        "listening" while nothing records loses every word after the seam. Finalize
        with the partial audio — same shape as _handle_write_failure."""
        if self.state.kind is not StateKind.RECORDING:
            return
        log.audio.error("audio engine died mid-recording (%s) — finalizing with what we have",
                        message)
        self._update_meta(lambda meta: setattr(meta, "error_code", "engine_died"))
        self._hint(f"{message} — dictating what was captured")
        self._finalize_session()

    def _on_device_change(self, message: str) -> None:
        log.audio.info("device change surfaced: %s", message)
        # A mid-recording mic switch must be VISIBLE — a headset auto-connect
        # changes what is being recorded.
        if self.state.kind is StateKind.RECORDING:
            self._hint(message)

    def _on_capture_level(self, level: float) -> None:
        self._ingest_level(level, updating_meter=True)

    def _ingest_level(self, level: float, updating_meter: bool) -> None:
        """The ONE place levels enter the coordinator.

        `_capture_trailing_speech` reassigns capture.on_level, replacing the
        callback installed at session start. Both paths must feed the estimator or
        it starves in exactly the window that needs it most — the moment after
        key-up when we are deciding whether the user is still talking.
        """
        if updating_meter:
            self.mic_level = level
            if self.on_level:
                self.on_level(level)
        self._latest_level = level
        self._noise_floor.ingest(level)

    def _current_trailing_threshold(self) -> float:
        """The level below which the user has stopped talking.

        Absolute by default. With the experiment on it rises to sit just above a
        loud room — but only UPWARD from the absolute threshold, and only when the
        session has proved it can tell speech from the room at all. Without that
        separation the energy signal is not trustworthy, so we keep today's
        behaviour and pay the full cap rather than risk clipping a word.
        """
        floor_db = self._noise_floor.floor_db
        snr = self._noise_floor.measured_snr
        if (
            not self._noise_handling_active
            or floor_db is None
            or snr is None
            or snr < Tuning.TRAILING_TRUST_SNR
        ):
            return Tuning.TRAILING_SPEECH_THRESHOLD
        target_db = floor_db + Tuning.TRAILING_FLOOR_MARGIN_DB
        relative = level_from_rms(10 ** (target_db / 20))
        return min(Tuning.TRAILING_RELATIVE_CAP,
                   max(Tuning.TRAILING_SPEECH_THRESHOLD, relative))

    def _finalize_session(self) -> None:
        if self._session is None:
            return
        # The machine decides first; side effects only on an ACCEPTED finalize. A
        # second stop while a session is in flight must not stop capture or clobber
        # meta.
        if not self._apply(event(EventKind.FINALIZE)):
            return
        self._stop_cap_timers()
        # Hand the engine off and release it immediately: stop() drains the
        # in-flight buffer (~50ms mean of real speech) and tears the graph down —
        # tens to hundreds of ms that must not freeze the loop. The pill is already
        # showing finalizing, so the wait is visually covered.
        engine, self._capture = self._capture, None
        was_speaking = self._latest_level >= self._current_trailing_threshold()
        self.mic_level = 0.0
        if self.on_level:
            self.on_level(0.0)
        asyncio.get_running_loop().create_task(self._finish_capture(engine, was_speaking))

    async def _finish_capture(self, engine: AudioCapturing | None, was_speaking: bool) -> None:
        if was_speaking and engine is not None:
            await self._capture_trailing_speech(engine)
        result = await engine.stop() if engine is not None else AudioCaptureResult(0, 0.0)
        self._complete_finalize(result)

    async def _capture_trailing_speech(self, engine: AudioCapturing) -> None:
        """Keep the mic open past key-up until the user actually stops talking.
        Returns as soon as they are quiet — capped so it can never hang."""
        # Real elapsed time, not the injectable session clock: this is about how
        # long actual audio keeps arriving.
        start = time.monotonic()
        quiet_since: float | None = None
        # The engine keeps reporting levels after key-up; watch them directly.
        # updating_meter=False — the pill already shows finalizing; this is about
        # hearing whether they are still talking, not drawing bars.
        engine.on_level = lambda level: self._ingest_level(level, updating_meter=False)
        while time.monotonic() - start < Tuning.TRAILING_CAPTURE_CAP:
            await asyncio.sleep(0.06)
            if self._latest_level < self._current_trailing_threshold():
                quiet_since = quiet_since if quiet_since is not None else time.monotonic()
                if time.monotonic() - quiet_since >= Tuning.TRAILING_QUIET_TO_STOP:
                    break
            else:
                quiet_since = None
        carried = time.monotonic() - start
        log.audio.info("carried capture %.0fms past key-up — you were still talking",
                       carried * 1000)

    def _complete_finalize(self, result: AudioCaptureResult) -> None:
        session = self._session
        if session is None:
            return

        held_for = (self._now() - session.started_at).total_seconds()
        if result.frames_written <= 0:
            if held_for < Tuning.BLIP_HOLD_THRESHOLD:
                # Accidental blip: released before the first buffer landed. Not an
                # error — and not worth storing (pill feedback only).
                self.last_silence_reason = SilenceReason.NO_SPEECH
                self._apply(event(EventKind.SILENCE_ONLY))
                self._discard_session_artifacts()
                self._session = None
                return
            # Zero frames = nothing a Retry could ever transcribe. Show the error in
            # the pill, store no dead-end row.
            self._apply(event(EventKind.NO_AUDIO_CAPTURED))
            self._discard_session_artifacts()
            self._session = None
            return

        session.peak_level = result.peak_level
        # Only meaningful together: a peak with no floor to compare it against says
        # nothing about the room, and would read as a measurement.
        room_floor_db = self._noise_floor.floor_db
        speech_peak_db = None if room_floor_db is None else self._noise_floor.peak_db
        separation = self._noise_floor.measured_snr

        def stamp(meta: SessionMeta) -> None:
            meta.status = Status.RECORDED
            meta.audio_duration_seconds = result.duration_seconds
            meta.gap_markers = list(result.gap_markers)
            # Recorded unconditionally — this is the data that will calibrate the
            # thresholds, and it has to exist before the behaviour that uses it.
            meta.noise_floor_dbfs = room_floor_db
            meta.speech_peak_dbfs = speech_peak_db

        self._update_meta(stamp)
        if room_floor_db is not None and speech_peak_db is not None and separation is not None:
            log.audio.info(
                "room %.1fdBFS, speech %.1fdBFS, separation %.1fdB%s",
                room_floor_db, speech_peak_db, separation,
                " [experiment on]" if self._noise_handling_active else "",
            )

        # Micro-clips can't contain a word — classify locally, never upload (the API
        # errors on them, which used to surface as Failed).
        if result.duration_seconds < Tuning.MINIMUM_SENDABLE_DURATION:
            self.last_silence_reason = SilenceReason.NO_SPEECH
            self._apply(event(EventKind.SILENCE_ONLY))
            self._discard_session_artifacts()
            self._session = None
            return

        # Digital silence (muted mic, zero input volume) can't transcribe either:
        # the peak gate that classifies the FAILURE response also decides BEFORE
        # upload. Two further clauses, both of which can only ever PREVENT a discard:
        #  - unmeasured loudness => upload. A wasted round-trip costs a fraction of a
        #    cent; a discarded session costs the user's words.
        #  - a quiet absolute peak that still rose clearly above the room is someone
        #    speaking softly in a quiet place, not a dead mic.
        rose_above_room = (
            separation is None or separation >= Tuning.DISCARD_SNR_THRESHOLD
        )
        if not result.peak_is_trustworthy:
            log.audio.info("peak unmeasured — uploading rather than guessing silence")
        elif result.peak_level < Tuning.SILENCE_PEAK_THRESHOLD and not rose_above_room:
            self.last_silence_reason = SilenceReason.NO_SPEECH
            self._apply(event(EventKind.SILENCE_ONLY))
            self._discard_session_artifacts()
            self._session = None
            return

        self._apply(event(EventKind.AUDIO_FINALIZED))

        loop = asyncio.get_running_loop()
        self._in_flight_task = loop.create_task(
            self._run_transcription(session, result.duration_seconds)
        )

    async def _run_transcription(self, session: Session, duration_seconds: float) -> None:
        started_at = time.monotonic()
        try:
            outcome = await self._transcription.transcribe(
                file_layout.audio_wav(session.folder), duration_seconds, session.context
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 — mapped below into the failure matrix
            await self._fail_transcription(session.id, error)
            return
        await self._complete_transcription(session.id, outcome, started_at)

    async def _complete_transcription(self, session_id: uuid.UUID, outcome, started_at: float) -> None:
        if self._session is None or self._session.id != session_id:
            return  # stale completion

        def stamp(meta: SessionMeta) -> None:
            meta.raw_transcript = outcome.raw_transcript
            meta.cleaned_transcript = outcome.cleaned_transcript
            meta.model_id = outcome.model_id
            meta.status = Status.TRANSCRIBING

        self._update_meta(stamp)
        self._apply(event(EventKind.TRANSCRIPT_READY))

        context = self._session.context if self._session else DictationContext()
        insertion_outcome = await self._insertion.insert(outcome.cleaned_transcript, context)
        pipeline_seconds = time.monotonic() - started_at

        status_map = {
            InsertionOutcome.INSERTED: (Status.INSERTED, EventKind.INSERTED),
            InsertionOutcome.FRONTMOST_CHANGED: (
                Status.AWAITING_CHIP, EventKind.FRONTMOST_CHANGED_AWAITING_CHIP),
            InsertionOutcome.FELL_BACK_TO_CLIPBOARD: (
                Status.COPIED_TO_CLIPBOARD, EventKind.INSERTION_FELL_BACK_TO_CLIPBOARD),
            InsertionOutcome.BLOCKED_SECURE_FIELD: (
                Status.HELD_SECURE, EventKind.INSERTION_BLOCKED_SECURE),
        }
        status, ev = status_map[insertion_outcome]

        def finish(meta: SessionMeta) -> None:
            meta.status = status
            meta.pipeline_seconds = pipeline_seconds

        self._update_meta(finish)
        self._apply(event(ev))
        self.last_result = outcome.cleaned_transcript
        self._session = None

    async def _fail_transcription(self, session_id: uuid.UUID, error: Exception) -> None:
        if self._session is None or self._session.id != session_id:
            return
        kind = error.kind if isinstance(error, TranscriptionError) else None

        if kind is TranscriptionErrorKind.EMPTY_TRANSCRIPT:
            # Empty transcript: silence is judged by AUDIO ENERGY, not duration — a
            # long quiet hold is "no speech", never "Failed" (F9b). Speech energy
            # present but no transcript = real failure, retryable (F9a).
            peak = self._session.peak_level
            duration = self._session.meta.audio_duration_seconds or 0.0
            # Energy decides; the duration escape hatch only covers true blips — a
            # LOUD 1s "Hi!" with a dropped transcript is a real failure (F9a).
            if peak < Tuning.SILENCE_PEAK_THRESHOLD or duration < 0.6:
                self.last_silence_reason = SilenceReason.NO_SPEECH
                self._apply(event(EventKind.SILENCE_ONLY))
                self._discard_session_artifacts()
                self._session = None
                return
            snr = self._noise_floor.measured_snr
            if (
                self._noise_handling_active
                and snr is not None
                and snr < Tuning.EMPTY_TRANSCRIPT_SNR_THRESHOLD
            ):
                # Loud room, nothing rising above it. The model is right that there
                # is no speech here, and calling it a failure hands the user an error
                # earcon, a red pill and a Retry that can never succeed — for the
                # same gesture that reads as a soft "didn't catch that" in a quiet
                # room. Classify honestly, but KEEP the recording: a high absolute
                # peak means we might be wrong, and Retry has to still exist then.
                log.audio.info(
                    "empty transcript with only %.1fdB above the room — no speech, not a failure",
                    snr,
                )
                # NOT silent: History's visible filter ends with `status != 'silent'`
                # and RetentionPolicy treats silent as purge-eligible — so a silent
                # row is invisible AND its audio is deleted, while the pill says
                # "saved to History". failed is in the visible set and gets a Retry
                # button, and "tooNoisy" is not in retryable_records()'s auto-drain
                # list, so nothing re-uploads on its own.
                def mark(meta: SessionMeta) -> None:
                    meta.status = Status.FAILED
                    meta.error_code = "tooNoisy"

                self._update_meta(mark)
                self.last_silence_reason = SilenceReason.TOO_NOISY
                self._apply(event(EventKind.SILENCE_ONLY))
                self._session = None
                return

        # Offline is not a failure — the audio queues and drains on reconnect (F1).
        if kind is TranscriptionErrorKind.OFFLINE:
            def queue(meta: SessionMeta) -> None:
                meta.status = Status.QUEUED_FOR_RETRY
                meta.error_code = "offline"

            self._update_meta(queue)
            self._apply(event(EventKind.QUEUED_FOR_RETRY))
            self._session = None
            return

        failure, code, detail = _map_failure(error, kind)

        def mark_failed(meta: SessionMeta) -> None:
            meta.status = Status.FAILED
            meta.error_code = code
            meta.error_message = detail

        self._update_meta(mark_failed)
        self._apply(event(EventKind.TRANSCRIPT_FAILED, failure))
        self._session = None

    def _cancel_session(self, hint: str | None) -> None:
        # The machine decides first; side effects only on an ACCEPTED cancel — a
        # rejected cancel must not corrupt meta/session.
        if not self._apply(event(EventKind.CANCEL)):
            self._hint(hint)
            return
        if self._in_flight_task is not None:
            self._in_flight_task.cancel()  # stop the network work too
            self._in_flight_task = None
        self.mic_level = 0.0
        if self.on_level:
            self.on_level(0.0)
        self._stop_cap_timers()
        self._hint(hint)  # feedback is immediate; the bookkeeping can wait

        # Teardown is async (it drains the tail), so the keep-or-discard decision —
        # which needs the real recorded duration — completes after it. The pill is
        # already showing cancelled, so nothing visible waits.
        engine, self._capture = self._capture, None
        if engine is not None:
            asyncio.get_running_loop().create_task(self._finish_cancel(engine))
            return
        self._complete_cancel(None)

    async def _finish_cancel(self, engine: AudioCapturing) -> None:
        result = await engine.stop()
        self._complete_cancel(result)

    def _complete_cancel(self, result: AudioCaptureResult | None) -> None:
        session = self._session
        if session is None:
            return
        # Post-finalize cancels have no live capture — fall back to the duration
        # _finalize_session already persisted, or Esc-during-transcription reads 0
        # and destroys a recording of ANY length.
        duration = (
            result.duration_seconds
            if result is not None
            else (session.meta.audio_duration_seconds or 0.0)
        )
        has_transcript = session.meta.raw_transcript is not None
        if has_transcript or duration >= Tuning.CANCEL_KEEP_THRESHOLD:
            # Long cancels stay recoverable — History shows them with Retry.
            def keep(meta: SessionMeta) -> None:
                meta.status = Status.CANCELLED
                if meta.audio_duration_seconds is None:
                    meta.audio_duration_seconds = duration

            self._update_meta(keep)
        else:
            # Blips and short deliberate cancels leave no trace: the pill already
            # gave feedback in the moment; hidden audio is pure liability.
            self._discard_session_artifacts()
        self._session = None

    def _discard_session_artifacts(self) -> None:
        """Removes the session folder and asks the app to drop its History row."""
        session = self._session
        if session is None:
            return
        shutil.rmtree(session.folder, ignore_errors=True)
        if self.on_session_discard:
            self.on_session_discard(session.id)

    # MARK: - Machine plumbing

    def _apply(self, ev) -> bool:
        nxt = transition(self.state, ev)
        if nxt is None:
            log.session.debug("ignored event %r in %r", ev, self.state)
            return False
        self._set_state(nxt)
        log.session.info("state -> %r", nxt)
        return True

    def _update_meta(self, mutate: Callable[[SessionMeta], None]) -> None:
        session = self._session
        if session is None:
            return
        mutate(session.meta)
        session.meta.write(session.folder)
        if self.on_session_update:
            self.on_session_update(session.meta, session.folder)


def _map_failure(
    error: Exception, kind: TranscriptionErrorKind | None
) -> tuple[DictationFailure, str, str | None]:
    """TranscriptionError -> (failure, error code, human detail)."""
    if kind is TranscriptionErrorKind.BAD_REQUEST:
        return DictationFailure.BAD_REQUEST, "bad_request", getattr(error, "detail", None)
    if kind is TranscriptionErrorKind.MODEL_UNAVAILABLE:
        model = getattr(error, "model", None)
        detail = getattr(error, "detail", None) or f"model {model} not accessible"
        return DictationFailure.MODEL_ACCESS, "model", detail
    if kind is TranscriptionErrorKind.NETWORK:
        return DictationFailure.NETWORK, "network", None
    if kind is TranscriptionErrorKind.AUTH:
        return DictationFailure.AUTH, "auth", None
    if kind is TranscriptionErrorKind.RATE_LIMITED_DAILY:
        return DictationFailure.QUOTA_EXHAUSTED, "quota", None
    if kind is TranscriptionErrorKind.RATE_LIMITED_TRANSIENT:
        return DictationFailure.RATE_LIMITED, "rate_limit", None
    if kind is TranscriptionErrorKind.TIMEOUT:
        return DictationFailure.TIMEOUT, "timeout", None
    if kind is TranscriptionErrorKind.EMPTY_TRANSCRIPT:
        return DictationFailure.VALIDATION, "empty", None
    if kind is TranscriptionErrorKind.SAFETY_BLOCKED:
        return DictationFailure.SAFETY_BLOCKED, "safety", None
    if kind is TranscriptionErrorKind.OFFLINE:
        return DictationFailure.NETWORK, "offline", None
    return DictationFailure.NETWORK, "unknown", str(error) or None


async def _quietly_stop(engine: AudioCapturing) -> None:
    try:
        await engine.stop()
    except Exception as error:  # noqa: BLE001 — teardown must never raise onward
        log.audio.debug("engine teardown after failed start: %s", error)


__all__ = [
    "COACH_TIP",
    "DictationCoordinator",
    "DictationOutcome",
    "Session",
    "Tuning",
    "rms_from_level",
    "CANCELLED",
]
