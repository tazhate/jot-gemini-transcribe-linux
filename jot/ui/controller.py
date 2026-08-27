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

"""App-side glue: hotkey engine -> coordinator -> pill, earcons and tray.

All HUD timing lives here. The coordinator decides what happened; this file
decides how long the user sees it.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

from gi.repository import GLib

from ..audio.capture import WarmEnginePool
from ..audio.devices import DefaultInputMonitor
from ..core import events, file_layout, log
from ..core.coordinator import COACH_TIP, DictationCoordinator
from ..core.hotkey_grammar import HotkeyIntent
from ..core.state_machine import (
    DictationFailure,
    DictationOutcome,
    DictationState,
    SilenceReason,
    StateKind,
)
from ..input.engine import HotkeyEngine
from ..insertion.coordinator import InsertionCoordinator
from ..platform import advisories, focus, secure_input
from ..storage import secrets
from ..storage.history import HistoryStore
from ..storage.recovery import RecoveryScanner
from ..storage.retention import RetentionPolicy
from ..storage.retry_queue import RetryOutcome, RetryQueue
from ..storage.settings import SettingsStore
from ..transcription.gemini_client import GeminiClient
from ..transcription.service import GeminiTranscriptionService
from ..transcription.timeout_policy import SLOW_STATE_UI
from . import pill_model
from .earcons import Earcon, EarconPlayer
from .pill import PillWindow
from .runtime import Runtime
from .tray import Tray, VisualState

#: Retention shouldn't depend on relaunches: purge every six hours.
_RETENTION_INTERVAL_SECONDS = 6 * 3600


class DictationController:
    def __init__(self, runtime: Runtime) -> None:
        self._runtime = runtime
        self._settings = SettingsStore()
        self._client = GeminiClient(api_key=secrets.load_api_key)
        self._service = GeminiTranscriptionService(self._client, self._settings)
        self._history: HistoryStore | None = None
        try:
            self._history = HistoryStore()
        except Exception as error:  # noqa: BLE001
            log.history.error("HistoryStore unavailable — history features disabled: %s", error)

        #: Idle-time capture preparation — the key press pays as little as possible.
        self._warm = WarmEnginePool()
        self._coordinator = DictationCoordinator(
            audio_factory=self._warm.take,
            transcription=self._service,
            insertion=InsertionCoordinator(),
            context_provider=focus.current_context,
            noise_handling_enabled=lambda: self._settings.experimental_noise_handling,
            secure_input_active=secure_input.is_active,
        )
        self._engine = HotkeyEngine(
            on_intent=self._on_intent, key=self._settings.hotkey_key
        )
        self.pill = PillWindow(
            on_stop=lambda: runtime.call(self._coordinator.handle, HotkeyIntent.FINALIZE),
            on_dot_clicked=self.start_hands_free,
        )
        self._earcons = EarconPlayer(self._settings)
        self._input_monitor = DefaultInputMonitor(lambda _name: self._warm.refresh())
        self._retry_queue: RetryQueue | None = None

        self.tray: Tray | None = None
        self.on_open_window: Callable[[str], None] | None = None
        self.on_open_onboarding: Callable[[], None] | None = None

        self._previous_state = DictationState(StateKind.IDLE)
        self._session_started_at: float | None = None
        self._elapsed_source: int | None = None
        self._slow_source: int | None = None
        self._dismiss_source: int | None = None
        self._engine_active = False
        #: Consecutive no-speech outcomes — two in a row means the MIC is the
        #: problem, and the user deserves better advice than a shrug.
        self._consecutive_silent = 0
        #: Notices about BACKGROUND events (retry drain, recovery, auto-degrade)
        #: must never hijack a live session's pill — they wait for it to end.
        self._pending_notice: tuple[str, float, Earcon | None] | None = None

        self._coordinator.on_state_change = lambda state: Runtime.on_ui(self._transition, state)
        self._coordinator.on_level = lambda level: Runtime.on_ui(self.pill.set_level, level)
        self._coordinator.on_hint = lambda hint: Runtime.on_ui(self._show_notice, hint, 3.0, None)

    # MARK: - Startup

    @property
    def needs_onboarding(self) -> bool:
        # A deliberate "I'll add it later" is remembered — the wizard must not
        # re-trap that user every launch; the tray carries the key nudge.
        return secrets.load_api_key() is None and not self._settings.has_completed_onboarding

    def start(self) -> None:
        self._apply_hotkey_settings()
        events.subscribe(events.SETTING_CHANGED, self._on_setting_changed)
        events.subscribe(events.AUTO_DEGRADED, self._on_auto_degraded)
        self._input_monitor.start()
        self._start_history_services()
        GLib.timeout_add_seconds(_RETENTION_INTERVAL_SECONDS, self._purge_retention)

        if self.needs_onboarding:
            if self.on_open_onboarding:
                self.on_open_onboarding()
            self._report_setup_incomplete()
        else:
            self.activate_engine()
            self._announce_platform_gaps()

    def _announce_platform_gaps(self) -> None:
        """Say what this machine cannot do, before the user finds out mid-sentence.

        Only the single most important gap, and only once per launch: a stack of
        toasts at login is how people learn to ignore them.
        """
        advisory = advisories.startup_advisory()
        if advisory is None:
            return
        log.ui.warning("%s", advisory.one_line)
        if advisory.severity is advisories.Severity.BLOCKING:
            self._status(advisory.one_line)
            self._visual(VisualState.ATTENTION)
        # Deferred: the pill is still being built when start() runs, and a notice
        # painted into it now is overwritten by the first idle-state transition.
        GLib.timeout_add_seconds(3, self._show_platform_notice, advisory)

    def _show_platform_notice(self, advisory) -> bool:
        self._show_background_notice(advisory.one_line, 9.0, None)
        return GLib.SOURCE_REMOVE

    def activate_engine(self) -> None:
        started, reason = (False, "not started")
        future = asyncio.run_coroutine_threadsafe(self._start_engine(), self._runtime.loop)
        try:
            started, reason = future.result(timeout=10)
        except Exception as error:  # noqa: BLE001
            reason = str(error)

        if not started:
            self._status(reason or "Cannot watch the dictation key")
            self._visual(VisualState.ATTENTION)
            return

        self._engine_active = True
        if secrets.load_api_key() is None:
            # New-user path: dictation can't work yet — say exactly where to go.
            self._status("Add your Gemini API key in Settings → Advanced")
            self._visual(VisualState.ATTENTION)
        else:
            self._status(f"Ready — hold {self._settings.hotkey_key.display_name} to dictate")
            # Clear a lingering attention icon (auth failure, missing key).
            self._visual(VisualState.IDLE)
            self._runtime.call(self._warm.prewarm)
        self._set_pill(pill_model.IDLE_DOT)

    async def _start_engine(self) -> tuple[bool, str | None]:
        return self._engine.start()

    def _report_setup_incomplete(self) -> None:
        """Names the first missing prerequisite — never leaves the construction
        placeholder in the tray."""
        self._status("Add your Gemini API key to start dictating")
        self._visual(VisualState.ATTENTION)

    def _apply_hotkey_settings(self) -> None:
        self._engine.set_key(self._settings.hotkey_key)
        self._engine.set_double_tap_lock_enabled(self._settings.double_tap_lock_enabled)

    def shutdown(self) -> None:
        """Ctrl-Q mid-recording must not strand the words until next launch —
        finalize so the WAV is complete and meta says recorded; the next launch's
        RecoveryScanner picks the transcript up."""
        if self._coordinator.state.kind is StateKind.RECORDING:
            log.session.info("terminating — finalizing active dictation")
            self._runtime.call(self._coordinator.handle, HotkeyIntent.FINALIZE)
            time.sleep(0.4)
        self._engine.stop()
        self._input_monitor.stop()
        if self._retry_queue is not None:
            self._retry_queue.stop()
        if self.tray is not None:
            self.tray.stop()
        self._runtime.spawn(self._client.aclose())

    # MARK: - Intents

    def _on_intent(self, intent: HotkeyIntent) -> None:
        accepted = self._coordinator.handle(intent)
        if not accepted and intent is HotkeyIntent.BEGIN:
            # Refused begin (password prompt / busy): the grammar armed a phantom
            # session — snap it back or a Space-lock on it strands the lock and
            # eats the next dictation.
            self._engine.reset_grammar()

    def start_hands_free(self) -> None:
        """UI-initiated hands-free session (idle-dot click, tray menu)."""
        # No session without a visible pill and a working stop path: before the
        # engine is active there is no fn stop gesture — a hot mic with no way out.
        if not self._engine_active:
            if self.needs_onboarding and self.on_open_onboarding:
                self.on_open_onboarding()
            else:
                self._show_notice("Finish setup first — the dictation key isn't armed",
                                  3.0, None)
            return
        self._runtime.call(self._begin_hands_free)

    def _begin_hands_free(self) -> None:
        if self._coordinator.handle(HotkeyIntent.BEGIN):
            self._coordinator.handle(HotkeyIntent.LOCK_IN)

    def paste_last_transcript(self) -> None:
        text = self._coordinator.last_result
        if not text:
            # A silent no-op reads as a broken menu item.
            self._show_notice("Nothing to paste yet — dictate something first", 2.5, None)
            return
        self._runtime.spawn(self._paste(text))

    async def _paste(self, text: str) -> None:
        from ..core.services import InsertionOutcome

        outcome = await InsertionCoordinator().insert(text, focus.current_context())
        if outcome is InsertionOutcome.INSERTED:
            return
        message = {
            InsertionOutcome.FELL_BACK_TO_CLIPBOARD: "Copied — press Ctrl+V to paste",
            InsertionOutcome.FRONTMOST_CHANGED: "Copied — press Ctrl+V to paste",
            InsertionOutcome.BLOCKED_SECURE_FIELD: "A password prompt is up — can't paste here",
        }[outcome]
        Runtime.on_ui(self._show_notice, message, 3.0, None)

    # MARK: - History services

    def _start_history_services(self) -> None:
        history = self._history
        if history is None:
            return

        def on_discard(session_id) -> None:
            history.delete(str(session_id), remove_folder=False)

        def on_update(meta, folder) -> None:
            history.upsert(meta, folder)
            # "Never keep audio": purge the moment a transcript exists.
            if self._settings.audio_retention_days < 0 and (
                meta.raw_transcript is not None or meta.status.value == "silent"
            ):
                for audio in (file_layout.audio_wav(folder), file_layout.audio_flac(folder)):
                    audio.unlink(missing_ok=True)

        self._coordinator.on_session_discard = on_discard
        self._coordinator.on_session_update = on_update

        scanner = RecoveryScanner(history, self._service)
        scanner.on_recovered = lambda message: Runtime.on_ui(
            self._show_background_notice, message, 4.0, Earcon.SUCCESS
        )
        queue = RetryQueue(history, self._service)
        queue.on_drained = lambda count: Runtime.on_ui(
            self._show_background_notice,
            "Your queued dictation is ready — it's in History"
            if count == 1
            else f"{count} queued dictations are ready — they're in History",
            4.0,
            Earcon.SUCCESS,
        )
        queue.on_drain_blocked = lambda error: Runtime.on_ui(
            self._show_background_notice, _blocked_message(error), 5.0, None
        )
        self._retry_queue = queue

        # Both walk EVERY recording folder and read every meta.json. That grows
        # without bound as history grows, and the hotkey is already armed.
        self._runtime.spawn(self._run_history_services(scanner, queue))

    async def _run_history_services(self, scanner: RecoveryScanner, queue: RetryQueue) -> None:
        await scanner.scan_and_recover()
        queue.start()
        await asyncio.to_thread(RetentionPolicy().purge_expired_audio)

    def _purge_retention(self) -> bool:
        self._runtime.spawn(asyncio.to_thread(RetentionPolicy().purge_expired_audio))
        return GLib.SOURCE_CONTINUE

    def retry_record(self, record) -> None:
        if self._retry_queue is None:
            return
        self._runtime.spawn(self._retry(record))

    async def _retry(self, record) -> None:
        assert self._retry_queue is not None
        outcome = await self._retry_queue.retry_single(record)
        messages = {
            RetryOutcome.STILL_OFFLINE:
                "Still offline — will retry automatically when you're back",
            RetryOutcome.BUSY: "Already retrying your queued dictations…",
            RetryOutcome.FAILED: "Retry didn't work — the row has the details",
        }
        message = messages.get(outcome)
        if message:
            Runtime.on_ui(self._show_notice, message, 4.0, None)

    def delete_all_history(self) -> None:
        if self._history is not None:
            self._history.delete_all(
                remove_folders=True, sparing=self._coordinator.active_session_folder
            )
        # Wiping history also forgets the paste-last buffer.
        self._runtime.call(self._coordinator.clear_last_result)

    @property
    def history(self) -> HistoryStore | None:
        return self._history

    @property
    def client(self) -> GeminiClient:
        return self._client

    # MARK: - Settings changes

    def _on_setting_changed(self, key) -> None:
        Runtime.on_ui(self._apply_setting_change, key)

    def _apply_setting_change(self, key) -> None:
        if key == "showIdleIndicator":
            # Re-apply only when resting — never touch an active session's pill.
            if self.pill.model.state.kind in (
                pill_model.PillKind.IDLE_DOT, pill_model.PillKind.HIDDEN
            ):
                self._set_pill(pill_model.IDLE_DOT)
        elif key in ("hotkeyKey", "doubleTapLock"):
            self._apply_hotkey_settings()
            # The tray status line names the key — keep it truthful, but never
            # overwrite an attention message.
            if self._engine_active and secrets.load_api_key() is not None:
                self._status(
                    f"Ready — hold {self._settings.hotkey_key.display_name} to dictate"
                )
        elif key == "apiKey":
            if secrets.load_api_key() is not None:
                # Covers the "I'll add it later" path, where the engine was never
                # started: a key arriving in Settings must bring the whole app to
                # life, not just flip a badge.
                if not self._engine_active:
                    self.activate_engine()
                else:
                    self._status(
                        f"Ready — hold {self._settings.hotkey_key.display_name} to dictate"
                    )
                    self._visual(VisualState.IDLE)
            else:
                self._status("Add your Gemini API key in Settings → Advanced")
                self._visual(VisualState.ATTENTION)

    def _on_auto_degraded(self, _payload) -> None:
        # Deferred: this fires MID-SESSION (inside the cleanup call) and a direct
        # notice would be stomped by the session's own transitions. Don't assert
        # what we haven't read: with Smart transcription off, "still on" is a lie.
        still_smart = (
            self._settings.smart_transcription_enabled
            and not self._settings.uses_legacy_transcribe_endpoint
        )
        tail = (
            "Smart transcription is still on."
            if still_smart
            else "Re-enable it in Settings → Dictation."
        )
        Runtime.on_ui(
            self._show_background_notice,
            f"Turned off tone matching — the second model kept misfiring. {tail}",
            5.0,
            None,
        )

    # MARK: - State -> HUD / earcons / tray

    def _transition(self, state: DictationState) -> None:
        previous, self._previous_state = self._previous_state, state
        self._cancel_dismiss()

        # Esc must reach us even when the grammar is idle: in-flight transcription
        # and UI-started hands-free are "externally active". NOT inserting: cancel
        # is rejected there by design, so consuming Esc would eat the keystroke.
        self._engine.set_external_session_active(
            state.kind in (StateKind.FINALIZING, StateKind.TRANSCRIBING, StateKind.RECORDING)
        )

        # Background notices deferred during a live session flush once it ends.
        if state.kind is StateKind.IDLE or state.is_terminal:
            self._flush_pending_notice()

        kind = state.kind
        if kind is StateKind.IDLE:
            self._set_pill(pill_model.IDLE_DOT)
            self._visual(VisualState.IDLE)
        elif kind is StateKind.WARMING:
            self._session_started_at = time.monotonic()
            self._earcons.play(Earcon.START)
            self.pill.reposition_to_active_monitor()  # follow the dictation display
            self._set_pill(pill_model.listening(locked=False))
            self._start_elapsed_timer()
            self._visual(VisualState.LISTENING)
        elif kind is StateKind.RECORDING:
            if state.locked and previous.kind is StateKind.RECORDING and not previous.locked:
                self._earcons.play(Earcon.LOCK)
            self._set_pill(pill_model.listening(locked=state.locked))
            self._visual(VisualState.LISTENING)
        elif kind is StateKind.FINALIZING:
            self._earcons.play(Earcon.STOP)
            self._stop_elapsed_timer()
            self._set_pill(pill_model.PROCESSING)
            self._arm_slow_timer()
            self._visual(VisualState.PROCESSING)
        elif kind in (StateKind.TRANSCRIBING, StateKind.INSERTING):
            self._set_pill(pill_model.PROCESSING)
            self._visual(VisualState.PROCESSING)
        elif kind is StateKind.DONE:
            self._clear_slow_timer()
            self._visual(VisualState.IDLE)
            self._handle_outcome(state.outcome)
        elif kind is StateKind.CANCELLED:
            self._clear_slow_timer()
            self._stop_elapsed_timer()
            self._visual(VisualState.IDLE)
            # Short accidental taps stay silent; deliberate cancels get the damp.
            if self._session_started_at and time.monotonic() - self._session_started_at > 0.5:
                self._earcons.play(Earcon.CANCEL)
            self._set_pill(pill_model.IDLE_DOT)
        elif kind is StateKind.FAILED:
            self._clear_slow_timer()
            self._stop_elapsed_timer()
            self._earcons.play(Earcon.ERROR)
            # Key/permission problems persist beyond the toast — the tray icon
            # carries the attention state until resolved.
            self._visual(
                VisualState.ATTENTION
                if state.failure in (DictationFailure.AUTH, DictationFailure.MODEL_ACCESS)
                else VisualState.IDLE
            )
            self._show_error(self._copy_for(state.failure))

    def _handle_outcome(self, outcome: DictationOutcome | None) -> None:
        if outcome is DictationOutcome.INSERTED:
            self._earcons.play(Earcon.SUCCESS)
            words = len(self._coordinator.last_result.split()) if self._coordinator.last_result else None
            self._set_pill(pill_model.success(words))
            self._dismiss_after(0.7)
        elif outcome is DictationOutcome.COPIED_TO_CLIPBOARD:
            self._earcons.play(Earcon.SUCCESS)
            self._show_notice("Copied — press Ctrl+V to paste", 4.0, None)
        elif outcome is DictationOutcome.AWAITING_CHIP:
            self._show_notice("You switched windows — press Ctrl+V to paste", 5.0, None)
        elif outcome is DictationOutcome.HELD_FOR_SECURE_FIELD:
            self._show_notice("A password prompt was up — saved to History", 4.0, None)
        elif outcome is DictationOutcome.QUEUED_FOR_RETRY:
            self._show_notice("You're offline — saved to History", 4.0, None)
        elif outcome is DictationOutcome.SILENT:
            self._consecutive_silent += 1
            if self._coordinator.last_silence_reason is SilenceReason.TOO_NOISY:
                # A loud room with nothing above it. The recording is kept, so say
                # where it went — the one no-speech case with a Retry.
                self._show_notice("Too noisy to make out speech — saved to History", 4.0, None)
            elif self._consecutive_silent >= 2:
                # Twice in a row is a muted mic, not a quiet user.
                self._show_notice(
                    "Didn't catch any speech — check your input volume in Sound settings",
                    5.0, None,
                )
            else:
                self._show_notice("Didn't catch any speech", 2.0, None)
        if outcome is not DictationOutcome.SILENT:
            self._consecutive_silent = 0

    # MARK: - Pill helpers

    def _set_pill(self, state) -> None:
        # "Only while dictating" preference: the resting dot becomes nothing.
        if state.kind is pill_model.PillKind.IDLE_DOT and not self._settings.show_idle_indicator:
            self.pill.apply(pill_model.HIDDEN)
        else:
            self.pill.apply(state)
        if state.kind is not pill_model.PillKind.PROCESSING:
            self.pill.set_slow(False)

    def _show_notice(self, message: str, seconds: float, sound: Earcon | None) -> None:
        if sound is not None:
            self._earcons.play(sound)
        self._set_pill(pill_model.notice(message))
        self._dismiss_after(seconds)

    def _show_background_notice(self, message: str, seconds: float, sound: Earcon | None) -> None:
        if self._coordinator.state.kind is StateKind.IDLE or self._coordinator.state.is_terminal:
            self._show_notice(message, seconds, sound)
        else:
            self._pending_notice = (message, seconds, sound)

    def _flush_pending_notice(self) -> None:
        notice, self._pending_notice = self._pending_notice, None
        if notice is None:
            return
        # Give the terminal pill (success check / error chip) its moment first.
        GLib.timeout_add(1800, self._deliver_pending, notice)

    def _deliver_pending(self, notice) -> bool:
        state = self._coordinator.state
        if state.kind is StateKind.IDLE or state.is_terminal:
            self._show_notice(*notice)
        elif self._pending_notice is None:
            self._pending_notice = notice  # a new session started — re-queue
        return GLib.SOURCE_REMOVE

    def _show_error(self, message: str) -> None:
        self._set_pill(pill_model.error(message))
        self._dismiss_after(6.0)

    def _dismiss_after(self, seconds: float) -> None:
        self._cancel_dismiss()
        self._dismiss_source = GLib.timeout_add(int(seconds * 1000), self._dismiss)

    def _dismiss(self) -> bool:
        self._dismiss_source = None
        # Re-derive from coordinator state — a hardcoded resting dot after the
        # 9-minute cap warning once stranded a HOT MIC behind the dot.
        self._set_pill(_resting_pill(self._coordinator.state))
        return GLib.SOURCE_REMOVE

    def _cancel_dismiss(self) -> None:
        if self._dismiss_source is not None:
            GLib.source_remove(self._dismiss_source)
            self._dismiss_source = None

    # MARK: - Timers

    def _start_elapsed_timer(self) -> None:
        self._stop_elapsed_timer()
        self.pill.set_elapsed(0)
        self._elapsed_source = GLib.timeout_add(500, self._tick_elapsed)

    def _tick_elapsed(self) -> bool:
        if self._session_started_at is None:
            return GLib.SOURCE_REMOVE
        self.pill.set_elapsed(time.monotonic() - self._session_started_at)
        return GLib.SOURCE_CONTINUE

    def _stop_elapsed_timer(self) -> None:
        if self._elapsed_source is not None:
            GLib.source_remove(self._elapsed_source)
            self._elapsed_source = None

    def _arm_slow_timer(self) -> None:
        self._clear_slow_timer()
        self._slow_source = GLib.timeout_add(int(SLOW_STATE_UI * 1000), self._mark_slow)

    def _mark_slow(self) -> bool:
        self._slow_source = None
        self.pill.set_slow(True)
        return GLib.SOURCE_REMOVE

    def _clear_slow_timer(self) -> None:
        if self._slow_source is not None:
            GLib.source_remove(self._slow_source)
            self._slow_source = None
        self.pill.set_slow(False)

    # MARK: - Tray plumbing

    def _status(self, text: str) -> None:
        if self.tray is not None:
            self.tray.set_status_line(text)

    def _visual(self, state: VisualState) -> None:
        if self.tray is not None:
            self.tray.set_visual_state(state)

    # MARK: - Copy

    def _copy_for(self, failure: DictationFailure | None) -> str:
        has_key = secrets.load_api_key() is not None
        pinned_model = self._settings.transcribe_model_override is not None
        return {
            DictationFailure.NETWORK: "Couldn't reach Gemini — saved to History",
            DictationFailure.AUTH: (
                "API key isn't working — saved to History"
                if has_key
                else "Add your Gemini API key in Settings — recording saved to History"
            ),
            DictationFailure.MODEL_ACCESS: (
                "That model isn't available to your key — check Settings → Advanced. "
                "Saved to History"
                if pinned_model
                else "Your key can't use the transcription model yet — "
                     "recording saved to History"
            ),
            DictationFailure.BAD_REQUEST: "Gemini rejected the request — saved to History",
            DictationFailure.RATE_LIMITED: "Rate limited — History will retry it shortly",
            DictationFailure.NO_MICROPHONE: "No microphone found — connect one to dictate",
            DictationFailure.QUOTA_EXHAUSTED: (
                "Daily quota reached for your key — check Google AI Studio. Saved to History"
            ),
            DictationFailure.TIMEOUT: "Timed out — saved to History",
            DictationFailure.VALIDATION: "Couldn't transcribe — saved to History",
            DictationFailure.SAFETY_BLOCKED: "The API declined this one — saved to History",
            DictationFailure.NO_AUDIO: "Mic didn't start in time — try again",
            DictationFailure.AUDIO: "Mic didn't start — try again",
            DictationFailure.STORAGE: "Disk problem — couldn't save the audio",
        }.get(failure, "Something went wrong — saved to History")


def _resting_pill(state: DictationState):
    kind = state.kind
    if kind is StateKind.WARMING:
        return pill_model.listening(locked=False)
    if kind is StateKind.RECORDING:
        return pill_model.listening(locked=state.locked)
    if kind in (StateKind.FINALIZING, StateKind.TRANSCRIBING, StateKind.INSERTING):
        return pill_model.PROCESSING
    return pill_model.IDLE_DOT


def _blocked_message(error) -> str:
    from ..core.services import TranscriptionErrorKind

    if getattr(error, "kind", None) is TranscriptionErrorKind.AUTH:
        return "Queued dictations are waiting — fix your API key in Settings → Advanced"
    return "Daily quota reached — queued dictations will retry later"


# Re-exported so controller consumers don't import the model module directly.
PillKind = pill_model.PillKind
COACHING_TIP = COACH_TIP
