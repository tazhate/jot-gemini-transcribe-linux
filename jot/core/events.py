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

"""A tiny in-process notification bus — the stand-in for NotificationCenter.

Three named channels, matching the three the macOS app posted on:

SETTING_CHANGED   after any settings write and after API-key writes, carrying the
                  key name. Runtime surfaces that render a setting (pill, tray,
                  hotkey engine) subscribe so toggles take effect the moment they
                  are flipped — never "on the next unrelated transition".
AUTO_DEGRADED     the validation gate auto-disabled the opt-in tone pass, so the
                  app can tell the user instead of silently dropping it.
HISTORY_CHANGED   after any History write, so an open History pane refreshes as
                  dictations land, retries drain, or rows are deleted.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

SETTING_CHANGED = "setting-changed"
AUTO_DEGRADED = "auto-degraded"
HISTORY_CHANGED = "history-changed"

_lock = threading.RLock()
_subscribers: dict[str, list[Callable]] = {}


def subscribe(channel: str, callback: Callable) -> Callable[[], None]:
    """Register `callback`. Returns an unsubscribe function."""
    with _lock:
        _subscribers.setdefault(channel, []).append(callback)

    def unsubscribe() -> None:
        with _lock:
            handlers = _subscribers.get(channel, [])
            if callback in handlers:
                handlers.remove(callback)

    return unsubscribe


def post(channel: str, payload: object = None) -> None:
    """Fire every subscriber. A raising subscriber must not stop the others — a
    broken History pane cannot be allowed to break settings writes."""
    with _lock:
        handlers = list(_subscribers.get(channel, []))
    for handler in handlers:
        try:
            handler(payload)
        except Exception:  # noqa: BLE001 — one bad listener must not poison the bus
            from . import log

            log.ui.exception("event subscriber failed on %s", channel)


def reset_for_testing() -> None:
    with _lock:
        _subscribers.clear()
