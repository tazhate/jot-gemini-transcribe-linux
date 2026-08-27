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

"""Two loops, one app.

GTK owns the main thread; asyncio owns a thread of its own. Everything in
`jot.core`, `jot.transcription` and `jot.storage` runs on the asyncio loop and
never touches a widget; everything in `jot.ui` runs on the GTK thread and never
blocks.

This module is the only place the two are allowed to see each other, so there is
exactly one file to look at when something updates from the wrong thread.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Coroutine
from typing import Any

from gi.repository import GLib

from ..core import log


class Runtime:
    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="jot-asyncio", daemon=True)
        self._ready = threading.Event()

    def start(self) -> None:
        self._thread.start()
        self._ready.wait(timeout=5)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.call_soon(self._ready.set)
        try:
            self.loop.run_forever()
        finally:
            pending = asyncio.all_tasks(self.loop)
            for task in pending:
                task.cancel()
            self.loop.run_until_complete(
                asyncio.gather(*pending, return_exceptions=True)
            )
            self.loop.close()

    def stop(self) -> None:
        if self.loop.is_closed():
            return
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=3)

    # MARK: - Crossing over

    def call(self, callback: Callable, *args) -> None:
        """UI thread -> asyncio loop."""
        if self.loop.is_closed():
            return
        self.loop.call_soon_threadsafe(callback, *args)

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> None:
        """UI thread -> a task on the asyncio loop."""
        if self.loop.is_closed():
            coro.close()
            return
        asyncio.run_coroutine_threadsafe(coro, self.loop)

    @staticmethod
    def on_ui(callback: Callable, *args) -> None:
        """asyncio loop -> GTK thread. Every widget touch goes through here."""
        GLib.idle_add(_guarded, callback, *args)


def _guarded(callback: Callable, *args) -> bool:
    try:
        callback(*args)
    except Exception:  # noqa: BLE001 — a UI slip must not take the loop down
        log.ui.exception("UI callback failed")
    return GLib.SOURCE_REMOVE
