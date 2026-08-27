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

"""The paths that can lose words.

These run the whole session lifecycle headless — no microphone, no network, no
display — which is the entire reason the coordinator has injectable seams.
"""

from __future__ import annotations

import asyncio

from conftest import FakeCapture, FakeTranscription, empty_error, offline_error, settle

from jot.core.coordinator import Tuning
from jot.core.hotkey_grammar import HotkeyIntent
from jot.core.services import InsertionOutcome, TranscriptionError, TranscriptionErrorKind
from jot.core.session_meta import SessionMeta, Status
from jot.core.state_machine import DictationFailure, DictationOutcome, SilenceReason, StateKind


def run(coro):
    return asyncio.run(coro)


async def _dictate(coordinator, hold_seconds: float = 1.0, advance=None, capture=None):
    """begin -> (time passes) -> finalize -> everything settles.

    The trailing-speech loop keeps the mic open past key-up when the user is still
    audible, and it waits on REAL time. Tests that are not about that behaviour
    release on silence — which is also what a finished sentence looks like.
    """
    coordinator.handle(HotkeyIntent.BEGIN)
    await settle()
    if capture is not None:
        capture.emit_level(0.0)
    if advance is not None:
        advance(hold_seconds)
    coordinator.handle(HotkeyIntent.FINALIZE)
    await settle(12)


def test_happy_path_inserts_and_records_history(make_coordinator, capture, insertion):
    async def scenario():
        coordinator = make_coordinator()
        updates = []
        coordinator.on_session_update = lambda meta, folder: updates.append((meta.status, folder))
        await _dictate(coordinator, advance=make_coordinator.advance)
        return coordinator, updates

    coordinator, updates = run(scenario())
    assert coordinator.state.kind is StateKind.DONE
    assert coordinator.state.outcome is DictationOutcome.INSERTED
    assert insertion.inserted == ["Hello there."]
    assert capture.started and capture.stopped
    # meta.json is written at every transition, ending on inserted.
    assert [status for status, _folder in updates][-1] is Status.INSERTED
    folder = updates[-1][1]
    assert SessionMeta.read(folder).cleaned_transcript == "Hello there."


def test_begin_is_refused_while_a_password_prompt_is_up(make_coordinator):
    async def scenario():
        coordinator = make_coordinator(secure_input_active=lambda: True)
        hints = []
        coordinator.on_hint = hints.append
        accepted = coordinator.handle(HotkeyIntent.BEGIN)
        await settle()
        return coordinator, accepted, hints

    coordinator, accepted, hints = run(scenario())
    # The refusal MUST be reported: the grammar has to snap back, or a Space-lock
    # on the phantom session eats the next dictation.
    assert accepted is False
    assert coordinator.state.kind is StateKind.IDLE
    assert hints and "password" in hints[0].lower()


def test_second_begin_is_refused_while_a_session_is_live(make_coordinator):
    async def scenario():
        coordinator = make_coordinator()
        first = coordinator.handle(HotkeyIntent.BEGIN)
        await settle()
        second = coordinator.handle(HotkeyIntent.BEGIN)
        return first, second

    first, second = run(scenario())
    assert first is True
    assert second is False


def test_lock_arriving_during_warming_is_latched_not_dropped(make_coordinator):
    """Engine start is deferred a tick; a lock in that window must still apply."""

    async def scenario():
        coordinator = make_coordinator()
        coordinator.handle(HotkeyIntent.BEGIN)
        coordinator.handle(HotkeyIntent.LOCK_IN)  # before the engine reports started
        await settle()
        return coordinator

    coordinator = run(scenario())
    assert coordinator.state.kind is StateKind.RECORDING
    assert coordinator.state.locked is True


def test_short_tap_stops_a_hands_free_session_instead_of_destroying_it(make_coordinator):
    async def scenario():
        coordinator = make_coordinator()
        coordinator.handle(HotkeyIntent.BEGIN)
        await settle()
        coordinator.handle(HotkeyIntent.LOCK_IN)
        coordinator.handle(HotkeyIntent.SHORT_TAP_HINT)
        await settle(12)
        return coordinator

    coordinator = run(scenario())
    assert coordinator.state.outcome is DictationOutcome.INSERTED


def test_accidental_chord_is_ignored_once_a_session_is_in_flight(make_coordinator):
    """A stray keystroke must never destroy a transcript that already exists."""

    async def scenario():
        transcription = FakeTranscription()
        gate = asyncio.Event()

        async def slow(audio_path, duration, context):
            await gate.wait()
            return await FakeTranscription().transcribe(audio_path, duration, context)

        transcription.transcribe = slow
        coordinator = make_coordinator(transcription=transcription)
        coordinator.handle(HotkeyIntent.BEGIN)
        await settle()
        coordinator.handle(HotkeyIntent.FINALIZE)
        await settle(6)
        in_flight = coordinator.state.kind
        coordinator.handle(HotkeyIntent.ABORT_ACCIDENTAL)
        after = coordinator.state.kind
        gate.set()
        await settle(12)
        return in_flight, after, coordinator

    in_flight, after, coordinator = run(scenario())
    assert in_flight is StateKind.TRANSCRIBING
    assert after is StateKind.TRANSCRIBING
    assert coordinator.state.outcome is DictationOutcome.INSERTED


def test_blip_release_leaves_no_trace(make_coordinator):
    """Released before the first buffer landed: pill feedback only, no History row,
    no folder."""

    async def scenario():
        capture = FakeCapture(frames=0, duration=0.0)
        coordinator = make_coordinator(audio_factory=lambda: capture)
        discarded = []
        coordinator.on_session_discard = discarded.append
        coordinator.handle(HotkeyIntent.BEGIN)
        await settle()
        folder = coordinator.active_session_folder
        coordinator.handle(HotkeyIntent.FINALIZE)
        await settle(12)
        return coordinator, discarded, folder

    coordinator, discarded, folder = run(scenario())
    assert coordinator.state.outcome is DictationOutcome.SILENT
    assert discarded, "a discarded blip must remove its History row"
    assert not folder.exists()


def test_zero_frames_after_a_long_hold_is_an_honest_failure(make_coordinator):
    async def scenario():
        capture = FakeCapture(frames=0, duration=0.0)
        coordinator = make_coordinator(audio_factory=lambda: capture)
        coordinator.handle(HotkeyIntent.BEGIN)
        await settle()
        make_coordinator.advance(Tuning.BLIP_HOLD_THRESHOLD + 0.5)
        coordinator.handle(HotkeyIntent.FINALIZE)
        await settle(12)
        return coordinator

    coordinator = run(scenario())
    assert coordinator.state.kind is StateKind.FAILED
    assert coordinator.state.failure is DictationFailure.NO_AUDIO


def test_micro_clip_is_never_uploaded(make_coordinator, transcription):
    async def scenario():
        capture = FakeCapture(frames=3_000, duration=0.19)
        coordinator = make_coordinator(audio_factory=lambda: capture)
        await _dictate(coordinator, advance=make_coordinator.advance)
        return coordinator

    coordinator = run(scenario())
    assert coordinator.state.outcome is DictationOutcome.SILENT
    assert transcription.calls == [], "a 0.19s blip must never reach the API"


def test_quiet_peak_that_never_rose_above_the_room_is_silence(make_coordinator, transcription):
    """Both conditions are required. A quiet peak alone uploads — the SNR clause
    can only ever prevent a discard, never cause one."""

    async def scenario():
        capture = FakeCapture(peak=Tuning.SILENCE_PEAK_THRESHOLD - 0.01)
        coordinator = make_coordinator(audio_factory=lambda: capture)
        coordinator.handle(HotkeyIntent.BEGIN)
        await settle()
        for _ in range(20):
            capture.emit_level(0.02)  # a flat, quiet room: separation stays at 0
        make_coordinator.advance(1.0)
        coordinator.handle(HotkeyIntent.FINALIZE)
        await settle(12)
        return coordinator

    coordinator = run(scenario())
    assert coordinator.state.outcome is DictationOutcome.SILENT
    assert transcription.calls == []


def test_quiet_peak_that_rose_above_the_room_is_still_uploaded(make_coordinator, transcription):
    """Someone speaking softly in a very quiet place is not a dead mic."""

    async def scenario():
        capture = FakeCapture(peak=Tuning.SILENCE_PEAK_THRESHOLD - 0.01)
        coordinator = make_coordinator(audio_factory=lambda: capture)
        coordinator.handle(HotkeyIntent.BEGIN)
        await settle()
        for _ in range(12):
            capture.emit_level(0.001)  # a near-silent room...
        for _ in range(8):
            capture.emit_level(0.05)   # ...and a voice clearly above it
        capture.emit_level(0.0)
        make_coordinator.advance(1.0)
        coordinator.handle(HotkeyIntent.FINALIZE)
        await settle(12)
        return coordinator

    coordinator = run(scenario())
    assert len(transcription.calls) == 1
    assert coordinator.state.outcome is DictationOutcome.INSERTED


def test_trailing_capture_keeps_the_mic_open_when_still_speaking(make_coordinator):
    """Releasing the key a beat before the last word is finished is a NORMAL human
    gesture — the hand anticipates the mouth."""

    async def scenario():
        capture = FakeCapture()
        coordinator = make_coordinator(audio_factory=lambda: capture)
        coordinator.handle(HotkeyIntent.BEGIN)
        await settle()
        capture.emit_level(0.6)  # mid-word at key-up
        make_coordinator.advance(1.0)
        coordinator.handle(HotkeyIntent.FINALIZE)
        # Still talking: the loop must not have torn the engine down yet.
        await asyncio.sleep(0.2)
        mid_flight = capture.stopped
        capture.emit_level(0.0)  # they stop
        await asyncio.sleep(0.5)
        await settle(12)
        return mid_flight, capture, coordinator

    mid_flight, capture, coordinator = run(scenario())
    assert mid_flight is False, "the mic must stay open while the user is audible"
    assert capture.stopped is True
    assert coordinator.state.outcome is DictationOutcome.INSERTED


def test_unmeasured_loudness_uploads_rather_than_guessing(make_coordinator, transcription):
    """A wasted round trip costs a fraction of a cent; a discarded session costs
    the user's words."""

    async def scenario():
        capture = FakeCapture(peak=0.0, trustworthy=False)
        coordinator = make_coordinator(audio_factory=lambda: capture)
        await _dictate(coordinator, advance=make_coordinator.advance)
        return coordinator

    coordinator = run(scenario())
    assert len(transcription.calls) == 1
    assert coordinator.state.outcome is DictationOutcome.INSERTED


def test_offline_queues_instead_of_failing(make_coordinator):
    async def scenario():
        coordinator = make_coordinator(transcription=FakeTranscription(error=offline_error()))
        metas = []
        coordinator.on_session_update = lambda meta, folder: metas.append(meta.status)
        await _dictate(coordinator, advance=make_coordinator.advance)
        return coordinator, metas

    coordinator, metas = run(scenario())
    assert coordinator.state.outcome is DictationOutcome.QUEUED_FOR_RETRY
    assert Status.QUEUED_FOR_RETRY in metas


def test_empty_transcript_on_quiet_audio_reads_as_silence(make_coordinator):
    async def scenario():
        capture = FakeCapture(peak=0.02, duration=2.0)
        coordinator = make_coordinator(
            audio_factory=lambda: capture,
            transcription=FakeTranscription(error=empty_error()),
        )
        # A quiet peak means the discard gate fires before upload, so push the peak
        # above it and let the ENERGY check in the failure path do the work.
        capture.peak = Tuning.SILENCE_PEAK_THRESHOLD - 0.001
        await _dictate(coordinator, advance=make_coordinator.advance)
        return coordinator

    coordinator = run(scenario())
    assert coordinator.state.outcome is DictationOutcome.SILENT
    assert coordinator.last_silence_reason is SilenceReason.NO_SPEECH


def test_empty_transcript_on_loud_audio_is_a_real_failure(make_coordinator):
    """A loud one-second "Hi!" with a dropped transcript is F9a — retryable, not
    a shrug."""

    async def scenario():
        coordinator = make_coordinator(
            audio_factory=lambda: FakeCapture(peak=0.8, duration=2.0),
            transcription=FakeTranscription(error=empty_error()),
        )
        await _dictate(coordinator, advance=make_coordinator.advance)
        return coordinator

    coordinator = run(scenario())
    assert coordinator.state.kind is StateKind.FAILED
    assert coordinator.state.failure is DictationFailure.VALIDATION


def test_auth_failure_is_reported_as_auth(make_coordinator):
    async def scenario():
        error = TranscriptionError(TranscriptionErrorKind.AUTH)
        coordinator = make_coordinator(transcription=FakeTranscription(error=error))
        codes = []
        coordinator.on_session_update = lambda meta, folder: codes.append(meta.error_code)
        await _dictate(coordinator, advance=make_coordinator.advance)
        return coordinator, codes

    coordinator, codes = run(scenario())
    assert coordinator.state.failure is DictationFailure.AUTH
    assert "auth" in codes


def test_model_unavailable_carries_its_detail_to_history(make_coordinator):
    async def scenario():
        error = TranscriptionError(
            TranscriptionErrorKind.MODEL_UNAVAILABLE, "model is gated", model="gemini-x"
        )
        coordinator = make_coordinator(transcription=FakeTranscription(error=error))
        messages = []
        coordinator.on_session_update = lambda meta, folder: messages.append(meta.error_message)
        await _dictate(coordinator, advance=make_coordinator.advance)
        return coordinator, messages

    coordinator, messages = run(scenario())
    assert coordinator.state.failure is DictationFailure.MODEL_ACCESS
    assert "gated" in (messages[-1] or "")


def test_short_cancel_destroys_the_recording(make_coordinator):
    async def scenario():
        capture = FakeCapture(duration=2.0)
        coordinator = make_coordinator(audio_factory=lambda: capture)
        coordinator.handle(HotkeyIntent.BEGIN)
        await settle()
        folder = coordinator.active_session_folder
        coordinator.handle(HotkeyIntent.CANCEL)
        await settle(12)
        return coordinator, folder

    coordinator, folder = run(scenario())
    assert coordinator.state.kind is StateKind.CANCELLED
    assert not folder.exists(), "a short cancel leaves no hidden audio behind"


def test_long_cancel_stays_recoverable(make_coordinator):
    """An accidental Esc after minutes of dictation must not destroy the words."""

    async def scenario():
        capture = FakeCapture(duration=Tuning.CANCEL_KEEP_THRESHOLD + 5)
        coordinator = make_coordinator(audio_factory=lambda: capture)
        statuses = []
        coordinator.on_session_update = lambda meta, folder: statuses.append(meta.status)
        coordinator.handle(HotkeyIntent.BEGIN)
        await settle()
        folder = coordinator.active_session_folder
        coordinator.handle(HotkeyIntent.CANCEL)
        await settle(12)
        return statuses, folder

    statuses, folder = run(scenario())
    assert statuses[-1] is Status.CANCELLED
    assert folder.exists()


def test_cancel_during_transcription_keeps_the_persisted_duration(make_coordinator):
    """Esc after finalize has no live capture: reading 0 from a dead engine once
    destroyed recordings of ANY length."""

    async def scenario():
        gate = asyncio.Event()

        class Hanging:
            async def transcribe(self, audio_path, duration, context):
                await gate.wait()
                raise AssertionError("cancelled work must not complete")

        capture = FakeCapture(duration=Tuning.CANCEL_KEEP_THRESHOLD + 5)
        coordinator = make_coordinator(
            audio_factory=lambda: capture, transcription=Hanging()
        )
        statuses = []
        coordinator.on_session_update = lambda meta, folder: statuses.append(meta.status)
        coordinator.handle(HotkeyIntent.BEGIN)
        await settle()
        coordinator.handle(HotkeyIntent.FINALIZE)
        await settle(8)
        folder = coordinator.active_session_folder
        coordinator.handle(HotkeyIntent.CANCEL)
        await settle(8)
        gate.set()
        return statuses, folder

    statuses, folder = run(scenario())
    assert statuses[-1] is Status.CANCELLED
    assert folder is not None and folder.exists()


def test_engine_start_failure_stores_nothing(make_coordinator):
    async def scenario():
        failing = FakeCapture(fail_on_start=OSError("no device"))
        coordinator = make_coordinator(audio_factory=lambda: failing)
        coordinator.handle(HotkeyIntent.BEGIN)
        folder = coordinator.active_session_folder
        await settle(8)
        return coordinator, folder

    coordinator, folder = run(scenario())
    assert coordinator.state.kind is StateKind.FAILED
    assert coordinator.state.failure is DictationFailure.AUDIO
    assert not folder.exists(), "zero frames means nothing a Retry could transcribe"


def test_missing_microphone_is_named_honestly(make_coordinator):
    async def scenario():
        error = OSError("no input")
        error.no_input_device = True
        coordinator = make_coordinator(audio_factory=lambda: FakeCapture(fail_on_start=error))
        coordinator.handle(HotkeyIntent.BEGIN)
        await settle(8)
        return coordinator

    coordinator = run(scenario())
    assert coordinator.state.failure is DictationFailure.NO_MICROPHONE


def test_write_failure_finalizes_with_what_was_captured(make_coordinator):
    async def scenario():
        capture = FakeCapture()
        coordinator = make_coordinator(audio_factory=lambda: capture)
        codes = []
        coordinator.on_session_update = lambda meta, folder: codes.append(meta.error_code)
        coordinator.handle(HotkeyIntent.BEGIN)
        await settle()
        capture.on_write_failure()
        await settle(12)
        return coordinator, codes

    coordinator, codes = run(scenario())
    assert "disk_write" in codes
    assert coordinator.state.outcome is DictationOutcome.INSERTED


def test_engine_death_mid_recording_saves_the_words(make_coordinator):
    async def scenario():
        capture = FakeCapture()
        coordinator = make_coordinator(audio_factory=lambda: capture)
        hints = []
        coordinator.on_hint = hints.append
        coordinator.handle(HotkeyIntent.BEGIN)
        await settle()
        capture.on_engine_died("Microphone disappeared")
        await settle(12)
        return coordinator, hints

    coordinator, hints = run(scenario())
    assert coordinator.state.outcome is DictationOutcome.INSERTED
    assert any("Microphone disappeared" in hint for hint in hints)


def test_insertion_outcomes_map_to_history_status(make_coordinator):
    cases = {
        InsertionOutcome.FELL_BACK_TO_CLIPBOARD: (
            DictationOutcome.COPIED_TO_CLIPBOARD, Status.COPIED_TO_CLIPBOARD),
        InsertionOutcome.FRONTMOST_CHANGED: (
            DictationOutcome.AWAITING_CHIP, Status.AWAITING_CHIP),
        InsertionOutcome.BLOCKED_SECURE_FIELD: (
            DictationOutcome.HELD_FOR_SECURE_FIELD, Status.HELD_SECURE),
    }
    for insertion_outcome, (expected_outcome, expected_status) in cases.items():
        async def scenario(outcome=insertion_outcome):
            from conftest import FakeInsertion

            coordinator = make_coordinator(insertion=FakeInsertion(outcome))
            statuses = []
            coordinator.on_session_update = lambda meta, folder: statuses.append(meta.status)
            await _dictate(coordinator, advance=make_coordinator.advance)
            return coordinator, statuses

        coordinator, statuses = run(scenario())
        assert coordinator.state.outcome is expected_outcome
        assert statuses[-1] is expected_status


def test_level_stream_feeds_the_noise_floor(make_coordinator):
    async def scenario():
        capture = FakeCapture()
        coordinator = make_coordinator(audio_factory=lambda: capture)
        coordinator.handle(HotkeyIntent.BEGIN)
        await settle()
        for _ in range(20):
            capture.emit_level(0.4)
        return coordinator

    coordinator = run(scenario())
    assert coordinator.mic_level == 0.4
    assert coordinator._noise_floor.floor_db is not None


def test_noise_measurements_are_recorded_even_with_the_experiment_off(make_coordinator):
    """The calibration data has to exist before the behaviour that uses it."""

    async def scenario():
        capture = FakeCapture()
        coordinator = make_coordinator(
            audio_factory=lambda: capture, noise_handling_enabled=lambda: False
        )
        metas = []
        coordinator.on_session_update = lambda meta, folder: metas.append(meta)
        coordinator.handle(HotkeyIntent.BEGIN)
        await settle()
        for _ in range(20):
            capture.emit_level(0.3)
        capture.emit_level(0.0)
        make_coordinator.advance(1.0)
        coordinator.handle(HotkeyIntent.FINALIZE)
        await settle(12)
        return metas

    metas = run(scenario())
    recorded = [meta for meta in metas if meta.noise_floor_dbfs is not None]
    assert recorded, "noise floor must be written to meta.json regardless of settings"
