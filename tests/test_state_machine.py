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

"""The session lifecycle transition table."""

from __future__ import annotations

import pytest

from jot.core.state_machine import (
    CANCELLED,
    FINALIZING,
    IDLE,
    INSERTING,
    TRANSCRIBING,
    WARMING,
    DictationFailure,
    DictationOutcome,
    EventKind,
    StateKind,
    done,
    event,
    failed,
    recording,
    transition,
)


def test_hotkey_begin_warms():
    assert transition(IDLE, event(EventKind.HOTKEY_BEGIN)) == WARMING


def test_engine_started_begins_recording_unlocked():
    assert transition(WARMING, event(EventKind.ENGINE_STARTED)) == recording(locked=False)


def test_release_during_warming_still_finalizes():
    """Prewarm means audio runs from t=0, so a key released before the engine
    reported ready is still a real dictation."""
    assert transition(WARMING, event(EventKind.FINALIZE)) == FINALIZING


def test_lock_in_only_applies_to_an_unlocked_recording():
    assert transition(recording(False), event(EventKind.LOCK_IN)) == recording(True)
    assert transition(recording(True), event(EventKind.LOCK_IN)) is None


def test_engine_death_mid_recording_finalizes_rather_than_failing():
    """Whatever reached the WAV is preserved; the finalize path decides between
    transcribing the partial audio and surfacing the error."""
    assert transition(
        recording(True), event(EventKind.ENGINE_FAILED, DictationFailure.AUDIO)
    ) == FINALIZING


def test_no_audio_captured_is_a_failure_not_an_empty_transcript():
    assert transition(FINALIZING, event(EventKind.NO_AUDIO_CAPTURED)) == failed(
        DictationFailure.NO_AUDIO
    )


def test_silence_is_a_done_outcome_not_a_failure():
    assert transition(FINALIZING, event(EventKind.SILENCE_ONLY)) == done(
        DictationOutcome.SILENT
    )
    assert transition(TRANSCRIBING, event(EventKind.SILENCE_ONLY)) == done(
        DictationOutcome.SILENT
    )


def test_cancel_is_refused_during_insertion():
    """The text exists by then and History has it regardless — consuming the Esc
    would just eat the user's keystroke."""
    assert transition(INSERTING, event(EventKind.CANCEL)) is None


@pytest.mark.parametrize(
    ("insertion_event", "outcome"),
    [
        (EventKind.INSERTED, DictationOutcome.INSERTED),
        (EventKind.INSERTION_FELL_BACK_TO_CLIPBOARD, DictationOutcome.COPIED_TO_CLIPBOARD),
        (EventKind.FRONTMOST_CHANGED_AWAITING_CHIP, DictationOutcome.AWAITING_CHIP),
        (EventKind.INSERTION_BLOCKED_SECURE, DictationOutcome.HELD_FOR_SECURE_FIELD),
    ],
)
def test_every_insertion_result_has_a_terminal_state(insertion_event, outcome):
    assert transition(INSERTING, event(insertion_event)) == done(outcome)


def test_cancel_reaches_every_cancellable_state():
    for state in (WARMING, recording(False), recording(True), FINALIZING, TRANSCRIBING):
        assert transition(state, event(EventKind.CANCEL)) == CANCELLED


def test_stale_events_are_dropped_rather_than_crashing():
    assert transition(IDLE, event(EventKind.TRANSCRIPT_READY)) is None
    assert transition(done(DictationOutcome.INSERTED), event(EventKind.INSERTED)) is None


def test_terminal_states_are_marked_terminal():
    assert done(DictationOutcome.INSERTED).is_terminal
    assert CANCELLED.is_terminal
    assert failed(DictationFailure.NETWORK).is_terminal
    assert not recording(False).is_terminal
    assert not IDLE.is_terminal


def test_state_repr_is_readable_in_logs():
    assert repr(recording(True)) == "recording(locked=True)"
    assert repr(done(DictationOutcome.SILENT)) == "done(silent)"
    assert repr(failed(DictationFailure.AUTH)) == "failed(auth)"
    assert IDLE.kind is StateKind.IDLE
