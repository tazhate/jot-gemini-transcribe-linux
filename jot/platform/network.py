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

"""Connectivity, as the retry queue's wake-up signal.

NetworkManager publishes exactly the event we want on D-Bus — a state change to
"globally connected" — so the queue drains the moment a laptop reassociates
rather than on a timer. Machines without NetworkManager (servers, minimal
window-manager setups) fall back to a slow poll, which is worse only in latency.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable

from ..core import log

#: NM_STATE_CONNECTED_GLOBAL — full connectivity, not just a link.
_NM_CONNECTED_GLOBAL = 70
_POLL_INTERVAL = 60.0


def is_online() -> bool:
    """Best-effort. Returns True when we cannot tell: a false "offline" would park
    dictations in the queue on a machine that could have sent them."""
    state = _nm_state()
    if state is None:
        return True
    return state == _NM_CONNECTED_GLOBAL


def _nm_state() -> int | None:
    try:
        from gi.repository import Gio, GLib
    except Exception:  # noqa: BLE001 — no GI bindings on this box
        return None
    try:
        proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SYSTEM,
            Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES | Gio.DBusProxyFlags.DO_NOT_CONNECT_SIGNALS,
            None,
            "org.freedesktop.NetworkManager",
            "/org/freedesktop/NetworkManager",
            "org.freedesktop.DBus.Properties",
            None,
        )
        result = proxy.call_sync(
            "Get",
            GLib.Variant("(ss)", ("org.freedesktop.NetworkManager", "State")),
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )
        return int(result.unpack()[0])
    except Exception as error:  # noqa: BLE001 — no NM, no system bus, timeout
        log.history.debug("NetworkManager state unavailable: %s", error)
        return None


class ConnectivityWatcher:
    """Calls `on_restored` on every offline -> online transition."""

    def __init__(self, on_restored: Callable[[], None]) -> None:
        self._on_restored = on_restored
        self._last_online = is_online()
        self._subscription: int | None = None
        self._bus = None
        self._poll_task: asyncio.Task | None = None

    def start(self) -> None:
        if self._subscribe_to_nm():
            return
        log.history.info("NetworkManager unavailable — polling connectivity every %ds",
                         int(_POLL_INTERVAL))
        self._poll_task = asyncio.get_running_loop().create_task(self._poll())

    def _subscribe_to_nm(self) -> bool:
        try:
            from gi.repository import Gio
        except Exception:  # noqa: BLE001
            return False
        try:
            self._bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            self._subscription = self._bus.signal_subscribe(
                "org.freedesktop.NetworkManager",
                "org.freedesktop.NetworkManager",
                "StateChanged",
                "/org/freedesktop/NetworkManager",
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_nm_signal,
            )
            return self._subscription is not None
        except Exception as error:  # noqa: BLE001
            log.history.debug("NetworkManager subscribe failed: %s", error)
            return False

    def _on_nm_signal(self, _bus, _sender, _path, _interface, _signal, params) -> None:
        try:
            state = int(params.unpack()[0])
        except Exception:  # noqa: BLE001
            return
        self._note(state == _NM_CONNECTED_GLOBAL)

    async def _poll(self) -> None:
        while True:
            await asyncio.sleep(_POLL_INTERVAL)
            self._note(is_online())

    def _note(self, online: bool) -> None:
        came_online = online and not self._last_online
        self._last_online = online
        if came_online:
            log.history.info("network restored — draining")
            self._on_restored()

    def stop(self) -> None:
        if self._poll_task is not None:
            self._poll_task.cancel()
            self._poll_task = None
        if self._bus is not None and self._subscription is not None:
            with contextlib.suppress(Exception):  # a dead bus is not worth a traceback
                self._bus.signal_unsubscribe(self._subscription)
            self._subscription = None
