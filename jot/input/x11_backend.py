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

"""X11 key watching through the RECORD extension.

XGrabKey — the obvious first idea — cannot do this job: it delivers a grabbed
combination, not a bare modifier, and it never reports the RELEASE of a modifier
pressed on its own. Hold-to-talk needs exactly that release. RECORD hands over a
copy of the server's event stream, modifiers and all.

The extension needs its OWN display connection, kept separate from the one used
for queries, because `record_enable_context` blocks for the lifetime of the
recording. That connection lives on a dedicated thread.
"""

from __future__ import annotations

import threading

from ..core import log
from ..core.hotkey_key import HotkeyKey
from .backend import BackendError, KeyBackend, RawKey

#: X keysyms for the selectable dictation keys.
_KEYSYMS = {
    HotkeyKey.RIGHT_CTRL: 0xFFE4,    # XK_Control_R
    HotkeyKey.RIGHT_ALT: 0xFFEA,     # XK_Alt_R
    HotkeyKey.RIGHT_SUPER: 0xFFEC,   # XK_Super_R
    HotkeyKey.RIGHT_SHIFT: 0xFFE2,   # XK_Shift_R
    HotkeyKey.CAPS_LOCK: 0xFFE5,     # XK_Caps_Lock
    HotkeyKey.MENU: 0xFF67,          # XK_Menu
    HotkeyKey.SCROLL_LOCK: 0xFF14,   # XK_Scroll_Lock
}
_XK_ESCAPE = 0xFF1B
_XK_SPACE = 0x0020

#: Modifier keysyms that are never "another key" for the accidental-chord guard —
#: reaching for Shift mid-hold is not a typo, it is someone about to capitalise.
_MODIFIER_KEYSYMS = {
    0xFFE1, 0xFFE2,  # Shift L/R
    0xFFE3, 0xFFE4,  # Control L/R
    0xFFE7, 0xFFE8,  # Meta L/R
    0xFFE9, 0xFFEA,  # Alt L/R
    0xFFEB, 0xFFEC,  # Super L/R
    0xFFED, 0xFFEE,  # Hyper L/R
    0xFFE5,          # Caps Lock
    0xFF7E,          # Mode_switch (AltGr on many layouts)
    0xFF20,          # Multi_key (Compose)
}


class X11KeyBackend(KeyBackend):
    def __init__(self, on_event, hotkey: HotkeyKey = HotkeyKey.RIGHT_CTRL) -> None:
        super().__init__(on_event)
        self._hotkey = hotkey
        self._hotkey_codes: set[int] = set()
        self._escape_codes: set[int] = set()
        self._space_codes: set[int] = set()
        self._modifier_codes: set[int] = set()
        self._thread: threading.Thread | None = None
        self._context = None
        self._record_display = None
        self._query_display = None
        self._running = False

    # MARK: - Lifecycle

    def set_hotkey(self, key: HotkeyKey) -> None:
        self._hotkey = key
        if self._query_display is not None:
            self._resolve_keycodes()

    def start(self) -> None:
        try:
            from Xlib import display
            from Xlib.ext import record
        except ImportError as error:
            raise BackendError("python-xlib is not installed") from error

        try:
            self._query_display = display.Display()
            self._record_display = display.Display()
        except Exception as error:  # noqa: BLE001
            raise BackendError(
                "Cannot connect to the X server — is DISPLAY set?"
            ) from error

        if not self._record_display.has_extension("RECORD"):
            raise BackendError(
                "This X server has no RECORD extension, so Jot cannot see the "
                "dictation key. Install the x11-xserver-utils / xorg-x11-server-extra "
                "package for your distribution."
            )

        self._resolve_keycodes()
        if not self._hotkey_codes:
            raise BackendError(
                f"{self._hotkey.display_name} is not on your keyboard layout — "
                "pick another dictation key in Settings."
            )

        from Xlib import X

        self._context = self._record_display.record_create_context(
            0,
            [record.AllClients],
            [{
                "core_requests": (0, 0),
                "core_replies": (0, 0),
                "ext_requests": (0, 0, 0, 0),
                "ext_replies": (0, 0, 0, 0),
                "delivered_events": (0, 0),
                # An inclusive range of EVENT TYPE numbers, not event codes:
                # KeyPress is 2 and KeyRelease is 3. Anything wider hands us mouse
                # motion to throw away sixty times a second.
                "device_events": (X.KeyPress, X.KeyRelease),
                "errors": (0, 0),
                "client_started": False,
                "client_died": False,
            }],
        )
        self._running = True
        self._thread = threading.Thread(target=self._run, name="jot-xrecord", daemon=True)
        self._thread.start()
        log.hotkey.info("watching %s via XRecord", self._hotkey.display_name)

    def stop(self) -> None:
        self._running = False
        if self._context is not None and self._query_display is not None:
            try:
                # Disabling from the OTHER connection is what unblocks the reader —
                # the recording connection is inside record_enable_context and
                # cannot service a request of its own.
                self._query_display.record_disable_context(self._context)
                self._query_display.flush()
            except Exception as error:  # noqa: BLE001
                log.hotkey.debug("record_disable_context failed: %s", error)
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        self._context = None

    # MARK: - Internals

    def _resolve_keycodes(self) -> None:
        """Keysym -> keycode, every mapping. A keysym can sit on more than one
        physical key, and the layout can change while we run."""
        display = self._query_display
        if display is None:
            return
        self._hotkey_codes = _codes_for(display, _KEYSYMS[self._hotkey])
        self._escape_codes = _codes_for(display, _XK_ESCAPE)
        self._space_codes = _codes_for(display, _XK_SPACE)
        modifiers: set[int] = set()
        for keysym in _MODIFIER_KEYSYMS:
            modifiers |= _codes_for(display, keysym)
        self._modifier_codes = modifiers

    def _run(self) -> None:
        try:
            self._record_display.record_enable_context(self._context, self._handle)
        except Exception as error:  # noqa: BLE001
            if self._running:
                log.hotkey.error("XRecord stream ended: %s", error)
        finally:
            try:
                if self._context is not None and self._record_display is not None:
                    self._record_display.record_free_context(self._context)
            except Exception:  # noqa: BLE001
                pass

    def _handle(self, reply) -> None:
        if not self._running or reply.category != 0 or reply.client_swapped:
            return
        if not reply.data or reply.data[0] < 2:
            return
        from Xlib.protocol import rq

        data = reply.data
        while data:
            event, data = rq.EventField(None).parse_binary_value(
                data, self._record_display.display, None, None
            )
            # 2 = KeyPress, 3 = KeyRelease
            if event.type not in (2, 3):
                continue
            pressed = event.type == 2
            code = event.detail
            if code in self._hotkey_codes:
                self._emit(RawKey.HOTKEY, pressed)
            elif not pressed:
                continue  # the grammar only reacts to key-DOWN for everything else
            elif code in self._escape_codes:
                self._emit(RawKey.ESCAPE, True)
            elif code in self._space_codes:
                self._emit(RawKey.SPACE, True)
            elif code not in self._modifier_codes:
                self._emit(RawKey.OTHER, True)


def _codes_for(display, keysym: int) -> set[int]:
    codes: set[int] = set()
    try:
        for code, index in display.keysym_to_keycodes(keysym):
            # Only the unshifted level: a keysym that needs Shift is a different
            # physical gesture and must not arm the dictation key.
            if index == 0:
                codes.add(code)
    except Exception as error:  # noqa: BLE001
        from ..core import log as _log

        _log.hotkey.debug("keysym %#x lookup failed: %s", keysym, error)
    return codes
