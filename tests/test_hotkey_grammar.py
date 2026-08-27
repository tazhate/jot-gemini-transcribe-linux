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

"""The hold/lock/cancel grammar, exhaustively."""

from __future__ import annotations

from jot.core.hotkey_grammar import (
    HotkeyEvent as E,
)
from jot.core.hotkey_grammar import (
    HotkeyIntent as I,
)
from jot.core.hotkey_grammar import (
    HotkeyProcessor,
    HotkeyTuning,
    Phase,
)


def intents(processor: HotkeyProcessor, event: E, now: float) -> list[I]:
    return processor.handle(event, now).intents


def test_key_down_always_begins_immediately():
    """Recording starts on the first key-down so no audio is lost while the
    grammar is still deciding what gesture this is."""
    processor = HotkeyProcessor()
    assert intents(processor, E.HOTKEY_DOWN, 0.0) == [I.BEGIN]
    assert processor.phase is Phase.PRESSED


def test_hold_past_threshold_finalizes_on_release():
    processor = HotkeyProcessor()
    intents(processor, E.HOTKEY_DOWN, 0.0)
    assert intents(processor, E.HOTKEY_UP, HotkeyTuning.HOLD_THRESHOLD) == [I.FINALIZE]
    assert processor.phase is Phase.IDLE


def test_short_tap_coaches_instead_of_finalizing():
    processor = HotkeyProcessor()
    intents(processor, E.HOTKEY_DOWN, 0.0)
    assert intents(processor, E.HOTKEY_UP, 0.1) == [I.SHORT_TAP_HINT]


def test_space_while_holding_locks_and_swallows_the_release():
    """The release that follows a Space-lock belongs to that gesture — treating it
    as a hold release would finalize the dictation the user just made hands-free."""
    processor = HotkeyProcessor()
    intents(processor, E.HOTKEY_DOWN, 0.0)
    assert intents(processor, E.SPACE_LOCK, 0.2) == [I.LOCK_IN]
    assert intents(processor, E.HOTKEY_UP, 0.4) == []
    assert processor.phase is Phase.LOCKED


def test_press_while_locked_finalizes():
    processor = HotkeyProcessor()
    intents(processor, E.HOTKEY_DOWN, 0.0)
    intents(processor, E.SPACE_LOCK, 0.2)
    intents(processor, E.HOTKEY_UP, 0.4)
    assert intents(processor, E.HOTKEY_DOWN, 5.0) == [I.FINALIZE]
    assert intents(processor, E.HOTKEY_UP, 5.05) == []


def test_escape_cancels_from_every_live_phase():
    for setup in ("pressed", "locked"):
        processor = HotkeyProcessor()
        intents(processor, E.HOTKEY_DOWN, 0.0)
        if setup == "locked":
            intents(processor, E.SPACE_LOCK, 0.1)
            intents(processor, E.HOTKEY_UP, 0.2)
        assert intents(processor, E.ESC_DOWN, 1.0) == [I.CANCEL]
        assert processor.phase is Phase.IDLE


def test_other_key_inside_the_window_is_an_accidental_chord():
    processor = HotkeyProcessor()
    intents(processor, E.HOTKEY_DOWN, 0.0)
    assert intents(processor, E.OTHER_KEY_DOWN, 0.5) == [I.ABORT_ACCIDENTAL]


def test_other_key_after_the_window_is_deliberate_typing():
    """Past the interruption window the user is chording on purpose — a dictation
    that survives the user reaching for a modifier is the whole point."""
    processor = HotkeyProcessor()
    intents(processor, E.HOTKEY_DOWN, 0.0)
    assert intents(processor, E.OTHER_KEY_DOWN, HotkeyTuning.INTERRUPTION_WINDOW + 0.1) == []
    assert processor.phase is Phase.PRESSED


def test_double_tap_lock_is_off_by_default():
    processor = HotkeyProcessor()
    intents(processor, E.HOTKEY_DOWN, 0.0)
    effects = processor.handle(E.HOTKEY_UP, 0.1)
    assert effects.arm_timer is None
    assert effects.intents == [I.SHORT_TAP_HINT]


def test_double_tap_lock_arms_a_timer_and_locks_on_the_second_tap():
    processor = HotkeyProcessor()
    processor.double_tap_lock_enabled = True
    intents(processor, E.HOTKEY_DOWN, 0.0)
    effects = processor.handle(E.HOTKEY_UP, 0.1)
    assert effects.arm_timer == HotkeyTuning.DOUBLE_TAP_WINDOW
    assert processor.phase is Phase.PENDING_SECOND_TAP

    second = processor.handle(E.HOTKEY_DOWN, 0.3)
    assert second.intents == [I.LOCK_IN]
    assert second.disarm_timer


def test_double_tap_window_expiry_coaches():
    processor = HotkeyProcessor()
    processor.double_tap_lock_enabled = True
    intents(processor, E.HOTKEY_DOWN, 0.0)
    intents(processor, E.HOTKEY_UP, 0.1)
    assert intents(processor, E.DOUBLE_TAP_TIMEOUT, 0.6) == [I.SHORT_TAP_HINT]
    assert processor.phase is Phase.IDLE


def test_reset_clears_a_phantom_session():
    """A refused begin must not leave the grammar armed, or the next Space-lock
    strands it in LOCKED and silently eats a dictation."""
    processor = HotkeyProcessor()
    intents(processor, E.HOTKEY_DOWN, 0.0)
    processor.reset()
    assert processor.phase is Phase.IDLE
    assert intents(processor, E.SPACE_LOCK, 0.1) == []


def test_residual_release_after_a_classified_press_is_silent():
    processor = HotkeyProcessor()
    assert intents(processor, E.HOTKEY_UP, 0.0) == []


def test_is_key_held_tracks_the_space_lock_window():
    processor = HotkeyProcessor()
    assert not processor.is_key_held
    intents(processor, E.HOTKEY_DOWN, 0.0)
    assert processor.is_key_held
    intents(processor, E.HOTKEY_UP, 0.5)
    assert not processor.is_key_held


def test_session_active_covers_every_non_idle_phase():
    processor = HotkeyProcessor()
    assert not processor.is_session_active
    intents(processor, E.HOTKEY_DOWN, 0.0)
    assert processor.is_session_active
    intents(processor, E.SPACE_LOCK, 0.1)
    assert processor.is_session_active
