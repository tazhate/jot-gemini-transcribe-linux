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

"""What a key-watching backend has to provide.

Both backends OBSERVE rather than intercept, which is the one behavioural
difference from the macOS original worth stating plainly:

macOS Jot ran a CGEventTap and could swallow the keystroke it had claimed — Esc
cancelled a dictation without also reaching the app underneath, and Space during
a hold locked hands-free without typing a space.

X11's XRecord and Linux's evdev both deliver a copy of the event stream and
neither can suppress an event. Suppression would mean taking an exclusive grab of
the whole keyboard and replaying everything the user types through a virtual
device — a far larger blast radius than a dictation tool has any business having.
So: Esc cancels the dictation AND reaches the focused app, and the Space of a
Space-lock is delivered as Ctrl+Space, which types nothing in almost every app.
"""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum, auto


class RawKey(Enum):
    """The four things the grammar needs to distinguish."""

    HOTKEY = auto()
    ESCAPE = auto()
    SPACE = auto()
    OTHER = auto()


class BackendError(Exception):
    """Raised when a backend cannot run at all. The message is shown to the user,
    so it names the fix — not the API that failed."""


class KeyBackend:
    """Base class. Subclasses call `_emit` from their own thread; the engine is
    responsible for marshalling onto the event loop."""

    def __init__(self, on_event: Callable[[RawKey, bool], None]) -> None:
        #: (key, pressed) — released events for anything but the hotkey are dropped
        #: by the backends, because the grammar only reacts to their key-DOWN.
        self._on_event = on_event

    def set_hotkey(self, key) -> None:
        raise NotImplementedError

    def start(self) -> None:
        raise NotImplementedError

    def stop(self) -> None:
        raise NotImplementedError

    def _emit(self, key: RawKey, pressed: bool) -> None:
        self._on_event(key, pressed)
