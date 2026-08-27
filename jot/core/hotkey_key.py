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

"""The dictation key.

macOS Jot defaulted to `fn`. That key does not exist as far as Linux is
concerned: laptop firmware handles it internally and never emits a scancode, so
neither X11 nor evdev can see it held. Right Ctrl is the closest thing available
— a bare modifier nothing binds by default, on both sides of every keyboard
layout, which can be held the same way.

The keysym/evdev codes live with their backends; this enum is what Settings
stores and what the grammar is configured with.
"""

from __future__ import annotations

from enum import StrEnum


class HotkeyKey(StrEnum):
    RIGHT_CTRL = "right_ctrl"
    RIGHT_ALT = "right_alt"
    RIGHT_SUPER = "right_super"
    RIGHT_SHIFT = "right_shift"
    CAPS_LOCK = "caps_lock"
    MENU = "menu"
    SCROLL_LOCK = "scroll_lock"

    @property
    def display_name(self) -> str:
        return {
            HotkeyKey.RIGHT_CTRL: "Right Ctrl",
            HotkeyKey.RIGHT_ALT: "Right Alt",
            HotkeyKey.RIGHT_SUPER: "Right Super",
            HotkeyKey.RIGHT_SHIFT: "Right Shift",
            HotkeyKey.CAPS_LOCK: "Caps Lock",
            HotkeyKey.MENU: "Menu",
            HotkeyKey.SCROLL_LOCK: "Scroll Lock",
        }[self]

    @property
    def caveat(self) -> str | None:
        """What the user should know before picking this key. Shown in Settings —
        a key that silently breaks their keyboard layout is worse than no choice."""
        return {
            HotkeyKey.RIGHT_ALT: "AltGr on many layouts — typing accented characters will interrupt a dictation.",
            HotkeyKey.RIGHT_SUPER: "GNOME opens the Activities overview on Super; disable that binding first.",
            HotkeyKey.RIGHT_SHIFT: "Shift is used constantly while typing; expect accidental starts.",
            HotkeyKey.CAPS_LOCK: "Jot cannot suppress the caps toggle — remap Caps Lock to nothing in your desktop settings first.",
        }.get(self)

    @classmethod
    def parse(cls, raw: str | None) -> HotkeyKey:
        try:
            return cls(raw) if raw else cls.RIGHT_CTRL
        except ValueError:
            return cls.RIGHT_CTRL
