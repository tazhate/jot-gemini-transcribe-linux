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

"""Key watching through evdev — the Wayland path.

Wayland has no protocol for a client to observe global input; that is a deliberate
security property, not an oversight. The remaining route is the kernel's own
event devices, which means membership in the `input` group.

This reads the raw scancode stream, BELOW the keyboard layout. That has one real
consequence: the dictation key is a physical key, not a layout position, which is
actually what hold-to-talk wants. It also means these devices see everything the
user types, so the reader is deliberately narrow — it classifies each event into
one of four buckets and keeps no key history.
"""

from __future__ import annotations

import contextlib
import os
import selectors
import threading

from ..core import log
from ..core.hotkey_key import HotkeyKey
from .backend import BackendError, KeyBackend, RawKey

#: Linux input event codes for the selectable dictation keys.
_KEY_CODES = {
    HotkeyKey.RIGHT_CTRL: 97,    # KEY_RIGHTCTRL
    HotkeyKey.RIGHT_ALT: 100,    # KEY_RIGHTALT
    HotkeyKey.RIGHT_SUPER: 126,  # KEY_RIGHTMETA
    HotkeyKey.RIGHT_SHIFT: 54,   # KEY_RIGHTSHIFT
    HotkeyKey.CAPS_LOCK: 58,     # KEY_CAPSLOCK
    HotkeyKey.MENU: 127,         # KEY_COMPOSE
    HotkeyKey.SCROLL_LOCK: 70,   # KEY_SCROLLLOCK
}
_KEY_ESC = 1
_KEY_SPACE = 57
#: Modifiers are never "another key" for the accidental-chord guard.
_MODIFIERS = {
    29,   # KEY_LEFTCTRL
    42,   # KEY_LEFTSHIFT
    54,   # KEY_RIGHTSHIFT
    56,   # KEY_LEFTALT
    97,   # KEY_RIGHTCTRL
    100,  # KEY_RIGHTALT
    125,  # KEY_LEFTMETA
    126,  # KEY_RIGHTMETA
    58,   # KEY_CAPSLOCK
}


class EvdevKeyBackend(KeyBackend):
    def __init__(self, on_event, hotkey: HotkeyKey = HotkeyKey.RIGHT_CTRL) -> None:
        super().__init__(on_event)
        self._hotkey = hotkey
        self._devices: list = []
        self._thread: threading.Thread | None = None
        self._running = False
        self._wake_read = -1
        self._wake_write = -1

    def set_hotkey(self, key: HotkeyKey) -> None:
        self._hotkey = key

    def start(self) -> None:
        try:
            import evdev
        except ImportError as error:
            raise BackendError("python-evdev is not installed") from error

        try:
            paths = evdev.list_devices()
        except OSError as error:
            raise BackendError(_permission_hint()) from error
        if not paths:
            raise BackendError(_permission_hint())

        devices = []
        for path in paths:
            try:
                device = evdev.InputDevice(path)
            except OSError:
                continue  # a device we may not open is not an error by itself
            if _is_keyboard(device, evdev):
                devices.append(device)
            else:
                device.close()
        if not devices:
            raise BackendError(_permission_hint())

        self._devices = devices
        self._wake_read, self._wake_write = os.pipe()
        self._running = True
        self._thread = threading.Thread(target=self._run, name="jot-evdev", daemon=True)
        self._thread.start()
        log.hotkey.info("watching %s via evdev on %d keyboard(s)",
                        self._hotkey.display_name, len(devices))

    def stop(self) -> None:
        self._running = False
        if self._wake_write >= 0:
            with contextlib.suppress(OSError):
                os.write(self._wake_write, b"x")
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        for device in self._devices:
            with contextlib.suppress(OSError):
                device.close()
        self._devices = []
        for fd in (self._wake_read, self._wake_write):
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)
        self._wake_read = self._wake_write = -1

    def _run(self) -> None:
        import evdev

        selector = selectors.DefaultSelector()
        for device in self._devices:
            selector.register(device, selectors.EVENT_READ)
        selector.register(self._wake_read, selectors.EVENT_READ, data="wake")

        try:
            while self._running:
                for key, _mask in selector.select():
                    if key.data == "wake":
                        return
                    try:
                        for event in key.fileobj.read():
                            if event.type == evdev.ecodes.EV_KEY:
                                self._classify(event)
                    except OSError:
                        # Unplugged mid-session. Drop it and keep the others.
                        with contextlib.suppress(KeyError, ValueError):
                            selector.unregister(key.fileobj)
        finally:
            selector.close()

    def _classify(self, event) -> None:
        # value: 0 = release, 1 = press, 2 = autorepeat. Autorepeat is a held key
        # re-announcing itself and must never re-trigger the grammar.
        if event.value == 2:
            return
        pressed = event.value == 1
        code = event.code
        if code == _KEY_CODES[self._hotkey]:
            self._emit(RawKey.HOTKEY, pressed)
        elif not pressed:
            return
        elif code == _KEY_ESC:
            self._emit(RawKey.ESCAPE, True)
        elif code == _KEY_SPACE:
            self._emit(RawKey.SPACE, True)
        elif code not in _MODIFIERS:
            self._emit(RawKey.OTHER, True)


def _is_keyboard(device, evdev) -> bool:
    """A keyboard is a device that can report the letter keys. Filtering on
    EV_KEY alone would pick up mice, lid switches and power buttons."""
    capabilities = device.capabilities().get(evdev.ecodes.EV_KEY, [])
    return evdev.ecodes.KEY_A in capabilities and evdev.ecodes.KEY_Z in capabilities


def _permission_hint() -> str:
    return (
        "Jot cannot read the keyboard. On Wayland this needs membership in the "
        "'input' group: sudo usermod -aG input $USER, then log out and back in."
    )
