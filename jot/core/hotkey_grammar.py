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

"""The pure hotkey grammar:

  hold >= 0.3s            -> push-to-talk: key-up finalizes
  tap, tap (<= 0.5s gap)  -> hands-free lock: press again finalizes
  single tap              -> coaching hint, session quietly cancelled
  Esc                     -> cancel
  other key < 1s in       -> accidental chord, silent abort

Recording ALWAYS starts on the first key-down (`begin`) so no audio is ever lost
while the grammar disambiguates. Between the taps of a double-tap the session
keeps recording.

Pure and clock-free: callers pass monotonic timestamps; timers are returned as
effects and fed back in as `DOUBLE_TAP_TIMEOUT`. Exhaustively unit-tested.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto


class HotkeyIntent(Enum):
    """What the hotkey layer asks the session coordinator to do."""

    #: Key went down — start recording NOW (audio from t=0, before classification).
    BEGIN = auto()
    #: Double-tap (or Space-while-holding) detected — lock into hands-free recording.
    LOCK_IN = auto()
    #: Hold released (or stop requested while locked) — finalize and transcribe.
    FINALIZE = auto()
    #: Esc — cancel the session (audio still saved per retention policy).
    CANCEL = auto()
    #: Single short tap with no second tap — cancel quietly and show the coaching
    #: hint (never an error sound).
    SHORT_TAP_HINT = auto()
    #: Another key was typed within the interruption window — accidental chord.
    ABORT_ACCIDENTAL = auto()


class HotkeyEvent(Enum):
    HOTKEY_DOWN = auto()
    HOTKEY_UP = auto()
    ESC_DOWN = auto()
    OTHER_KEY_DOWN = auto()
    #: Space pressed while the hotkey is physically held — the timing-free
    #: hands-free gesture ("hold, tap Space, let go").
    SPACE_LOCK = auto()
    #: The double-tap window expired (fed back by the timer the caller armed).
    DOUBLE_TAP_TIMEOUT = auto()


class HotkeyTuning:
    """Timing constants for the hotkey grammar."""

    #: Press shorter than this is a "tap"; at/above is a hold (push-to-talk).
    HOLD_THRESHOLD = 0.30
    #: Max gap between the first tap's key-up and the second tap's key-down.
    #: The gesture is opt-in; the timing-free hands-free path is Space-while-holding.
    DOUBLE_TAP_WINDOW = 0.50
    #: A non-hotkey keystroke within this window of session start aborts as accidental.
    INTERRUPTION_WINDOW = 1.0


@dataclass
class Effects:
    intents: list[HotkeyIntent] = field(default_factory=list)
    #: Arm the double-tap timer to fire after this many seconds (None = leave as-is).
    arm_timer: float | None = None
    disarm_timer: bool = False


class Phase(Enum):
    IDLE = auto()
    #: Key physically down, classification pending (hold vs tap).
    PRESSED = auto()
    #: First short tap released; waiting for a possible second tap. Still recording.
    PENDING_SECOND_TAP = auto()
    #: Hands-free.
    LOCKED = auto()


class HotkeyProcessor:
    def __init__(self) -> None:
        self.phase = Phase.IDLE
        #: When off, a short tap hints immediately and never arms the double-tap
        #: window — for users who find tap-tap colliding with quick holds.
        #: Default OFF: firm taps routinely exceed the hold threshold, misreading
        #: tap-tap as hold->finalize. Space-while-holding replaced it.
        self.double_tap_lock_enabled = False
        self._down_at = 0.0
        self._session_start_at = 0.0
        #: When set, the next key-up of the hotkey belongs to an already-classified
        #: press (lock stop, cancel, abort) and must be swallowed without effects.
        self._swallow_next_up = False

    def reset(self) -> None:
        """Snap back to idle after the coordinator REFUSES a begin (secure field,
        busy) — otherwise a Space-lock on the phantom session strands the grammar
        in LOCKED and silently eats the next dictation attempt."""
        self.phase = Phase.IDLE
        self._swallow_next_up = False

    @property
    def is_key_held(self) -> bool:
        """True while the hotkey is physically down (the Space-lock gesture window)."""
        return self.phase is Phase.PRESSED

    @property
    def is_session_active(self) -> bool:
        """True whenever a dictation session is in flight from the hotkey's
        perspective — the input backend uses this to decide whether to grab Esc."""
        return self.phase is not Phase.IDLE

    def handle(self, event: HotkeyEvent, now: float) -> Effects:
        fx = Effects()
        phase = self.phase

        if phase is Phase.IDLE:
            if event is HotkeyEvent.HOTKEY_DOWN:
                self.phase = Phase.PRESSED
                self._down_at = now
                self._session_start_at = now
                self._swallow_next_up = False
                fx.intents = [HotkeyIntent.BEGIN]
            elif event is HotkeyEvent.HOTKEY_UP:
                # Residual up from a press we already classified (lock stop, cancel...).
                self._swallow_next_up = False
            return fx

        if phase is Phase.PRESSED:
            if event is HotkeyEvent.HOTKEY_UP:
                if self._swallow_next_up:
                    self._swallow_next_up = False
                    return fx
                if now - self._down_at >= HotkeyTuning.HOLD_THRESHOLD:
                    self.phase = Phase.IDLE
                    fx.intents = [HotkeyIntent.FINALIZE]
                elif self.double_tap_lock_enabled:
                    self.phase = Phase.PENDING_SECOND_TAP
                    fx.arm_timer = HotkeyTuning.DOUBLE_TAP_WINDOW
                else:
                    self.phase = Phase.IDLE
                    fx.intents = [HotkeyIntent.SHORT_TAP_HINT]
            elif event is HotkeyEvent.ESC_DOWN:
                self.phase = Phase.IDLE
                self._swallow_next_up = True
                fx.intents = [HotkeyIntent.CANCEL]
            elif event is HotkeyEvent.OTHER_KEY_DOWN:
                if now - self._session_start_at < HotkeyTuning.INTERRUPTION_WINDOW:
                    self.phase = Phase.IDLE
                    self._swallow_next_up = True
                    fx.intents = [HotkeyIntent.ABORT_ACCIDENTAL]
                # After the window: the user is deliberately chording/typing
                # mid-hold — keep going.
            elif event is HotkeyEvent.SPACE_LOCK:
                # Hold + tap Space = hands-free, no timing window. The hotkey
                # release that follows belongs to this gesture and must not finalize.
                self.phase = Phase.LOCKED
                self._swallow_next_up = True
                fx.intents = [HotkeyIntent.LOCK_IN]
            return fx

        if phase is Phase.PENDING_SECOND_TAP:
            if event is HotkeyEvent.HOTKEY_DOWN:
                self.phase = Phase.LOCKED
                self._swallow_next_up = True
                fx.intents = [HotkeyIntent.LOCK_IN]
                fx.disarm_timer = True
            elif event is HotkeyEvent.DOUBLE_TAP_TIMEOUT:
                self.phase = Phase.IDLE
                fx.intents = [HotkeyIntent.SHORT_TAP_HINT]
            elif event is HotkeyEvent.ESC_DOWN:
                self.phase = Phase.IDLE
                fx.intents = [HotkeyIntent.CANCEL]
                fx.disarm_timer = True
            elif event is HotkeyEvent.OTHER_KEY_DOWN:
                self.phase = Phase.IDLE
                fx.disarm_timer = True
                accidental = now - self._session_start_at < HotkeyTuning.INTERRUPTION_WINDOW
                fx.intents = [
                    HotkeyIntent.ABORT_ACCIDENTAL if accidental else HotkeyIntent.CANCEL
                ]
            elif event is HotkeyEvent.HOTKEY_UP:
                self._swallow_next_up = False
            # SPACE_LOCK: key not held — Space types normally.
            return fx

        # Phase.LOCKED (hands-free)
        if event is HotkeyEvent.HOTKEY_DOWN:
            self.phase = Phase.IDLE
            self._swallow_next_up = True
            fx.intents = [HotkeyIntent.FINALIZE]
        elif event is HotkeyEvent.ESC_DOWN:
            self.phase = Phase.IDLE
            fx.intents = [HotkeyIntent.CANCEL]
        elif event is HotkeyEvent.HOTKEY_UP:
            self._swallow_next_up = False
        return fx
