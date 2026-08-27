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

"""Backend key events -> grammar -> intents.

The engine owns the one HotkeyProcessor and the double-tap timer it arms, picks
the right backend for the session type, and delivers intents on the coordinator's
event loop in the order they were produced. Ordering is the point: independent
task hops have no ordering guarantee under load, and a LOCK_IN that overtakes its
own BEGIN silently eats the dictation.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

from ..core import log
from ..core.hotkey_grammar import HotkeyEvent, HotkeyIntent, HotkeyProcessor
from ..core.hotkey_key import HotkeyKey
from ..platform import is_wayland
from .backend import BackendError, KeyBackend, RawKey

_RAW_TO_EVENT = {
    RawKey.ESCAPE: HotkeyEvent.ESC_DOWN,
    RawKey.SPACE: HotkeyEvent.SPACE_LOCK,
    RawKey.OTHER: HotkeyEvent.OTHER_KEY_DOWN,
}


class HotkeyEngine:
    def __init__(
        self,
        on_intent: Callable[[HotkeyIntent], None],
        key: HotkeyKey = HotkeyKey.RIGHT_CTRL,
        backend: KeyBackend | None = None,
    ) -> None:
        self._on_intent = on_intent
        self._processor = HotkeyProcessor()
        self._key = key
        self._loop: asyncio.AbstractEventLoop | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._backend = backend or _make_backend(self._dispatch, key)
        #: True while a session is alive that the grammar does NOT know about — an
        #: in-flight transcription, or hands-free started from the UI. Esc has to
        #: reach the coordinator in both cases.
        self._external_session_active = False
        self.started = False

    # MARK: - Lifecycle

    def start(self) -> tuple[bool, str | None]:
        """Returns (started, human-readable reason it did not)."""
        self._loop = asyncio.get_running_loop()
        try:
            self._backend.set_hotkey(self._key)
            self._backend.start()
        except BackendError as error:
            log.hotkey.error("input backend unavailable: %s", error)
            return False, str(error)
        self.started = True
        return True, None

    def stop(self) -> None:
        self._disarm_timer()
        if self.started:
            self._backend.stop()
            self.started = False

    def set_key(self, key: HotkeyKey) -> None:
        if key is self._key:
            return
        self._key = key
        self._processor.reset()
        self._backend.set_hotkey(key)
        log.hotkey.info("dictation key is now %s", key.display_name)

    def set_double_tap_lock_enabled(self, enabled: bool) -> None:
        self._processor.double_tap_lock_enabled = enabled

    def set_external_session_active(self, active: bool) -> None:
        self._external_session_active = active

    def reset_grammar(self) -> None:
        """Called when the coordinator REFUSES a begin — otherwise the grammar sits
        on a phantom session and the next dictation is swallowed."""
        self._disarm_timer()
        self._processor.reset()

    @property
    def is_session_active(self) -> bool:
        return self._processor.is_session_active or self._external_session_active

    # MARK: - Event plumbing

    def _dispatch(self, key: RawKey, pressed: bool) -> None:
        """Called on the backend's thread."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._handle, key, pressed, time.monotonic())

    def _handle(self, key: RawKey, pressed: bool, now: float) -> None:
        if key is RawKey.HOTKEY:
            event = HotkeyEvent.HOTKEY_DOWN if pressed else HotkeyEvent.HOTKEY_UP
        else:
            if key is RawKey.ESCAPE and not self.is_session_active:
                return  # not ours; the app underneath owns that Esc
            if key is RawKey.SPACE and not self._processor.is_key_held:
                return  # a plain space types normally
            event = _RAW_TO_EVENT[key]
        self._feed(event, now)

    def _feed(self, event: HotkeyEvent, now: float) -> None:
        effects = self._processor.handle(event, now)
        if effects.disarm_timer:
            self._disarm_timer()
        if effects.arm_timer is not None:
            self._arm_timer(effects.arm_timer)
        for intent in effects.intents:
            self._on_intent(intent)

    def _arm_timer(self, seconds: float) -> None:
        self._disarm_timer()
        loop = self._loop
        if loop is None:
            return
        self._timer = loop.call_later(seconds, self._fire_timeout)

    def _fire_timeout(self) -> None:
        self._timer = None
        self._feed(HotkeyEvent.DOUBLE_TAP_TIMEOUT, time.monotonic())

    def _disarm_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None


def _make_backend(on_event, key: HotkeyKey) -> KeyBackend:
    if is_wayland():
        from .evdev_backend import EvdevKeyBackend

        return EvdevKeyBackend(on_event, key)
    from .x11_backend import X11KeyBackend

    return X11KeyBackend(on_event, key)
