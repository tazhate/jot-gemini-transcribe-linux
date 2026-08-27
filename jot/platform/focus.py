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

"""Who has the keyboard focus.

This is the input to two guards: the tone map (which app am I dictating into?)
and the never-blind-paste check (is the user still where they started?).

On X11 the answer is exact — WM_CLASS, _NET_WM_NAME and _NET_WM_PID off the
focused window. On Wayland there is deliberately no way for one client to ask
about another's window, so every field comes back None and the guard that depends
on it degrades to "always allow", which is documented rather than hidden: on
Wayland, focus theft mid-dictation can land text in the wrong window.
"""

from __future__ import annotations

import functools

from ..core import log
from ..core.services import DictationContext
from . import is_x11


@functools.lru_cache(maxsize=1)
def _display():
    if not is_x11():
        return None
    try:
        from Xlib import display

        return display.Display()
    except Exception as error:  # noqa: BLE001 — no X server, wrong DISPLAY, no auth
        log.insertion.debug("cannot open X display: %s", error)
        return None


def _focused_window():
    """The window the user is typing into, by the two routes X11 offers.

    `_NET_ACTIVE_WINDOW` is the window manager's answer and names the top-level
    application window directly — the right one for WM_CLASS. `GetInputFocus` is
    the server's answer and points at whatever child actually holds the keyboard,
    which is often an internal window with no properties of its own.

    The WM route comes first because it needs no tree walk. It reports 0 when the
    WM thinks nothing is active (a grab, the shell overview, a bare desktop), and
    the server route is the fallback for exactly those moments.
    """
    disp = _display()
    if disp is None:
        return None

    from Xlib import X

    try:
        atom = disp.intern_atom("_NET_ACTIVE_WINDOW")
        for index in range(disp.screen_count()):
            prop = disp.screen(index).root.get_full_property(atom, X.AnyPropertyType)
            if prop is not None and prop.value and prop.value[0]:
                return disp.create_resource_object("window", prop.value[0])
    except Exception as error:  # noqa: BLE001
        log.insertion.debug("_NET_ACTIVE_WINDOW query failed: %s", error)

    try:
        window = disp.get_input_focus().focus
    except Exception as error:  # noqa: BLE001
        log.insertion.debug("input focus query failed: %s", error)
        return None
    if not hasattr(window, "get_wm_class"):
        return None  # PointerRoot / None come back as ints, not windows
    return window


def _walk_for_class(window, depth: int = 6):
    """The focused window is often an internal child with no WM_CLASS of its own —
    climb to the first ancestor that has one."""
    from Xlib import X

    current = window
    for _ in range(depth):
        if current is None:
            return None
        try:
            wm_class = current.get_wm_class()
        except Exception:  # noqa: BLE001
            return None
        if wm_class:
            return current
        try:
            parent = current.query_tree().parent
        except Exception:  # noqa: BLE001
            return None
        if parent is None or parent == X.NONE:
            return None
        current = parent
    return None


def current_context() -> DictationContext:
    """Snapshot of where the user is dictating, taken at key-down."""
    window = _focused_window()
    if window is None:
        return DictationContext()
    holder = _walk_for_class(window)
    if holder is None:
        return DictationContext()
    try:
        wm_class = holder.get_wm_class() or ()
        # WM_CLASS is (instance, class); the class half is the stable identifier.
        app_id = (wm_class[1] if len(wm_class) > 1 else wm_class[0]) if wm_class else None
        name = holder.get_wm_name()
        pid = _window_pid(holder)
        return DictationContext(
            target_app_id=app_id,
            target_app_name=name or app_id,
            target_pid=pid,
            target_window=holder.id,
        )
    except Exception as error:  # noqa: BLE001
        log.insertion.debug("focus introspection failed: %s", error)
        return DictationContext()


def _window_pid(window) -> int | None:
    disp = _display()
    if disp is None:
        return None
    try:
        atom = disp.intern_atom("_NET_WM_PID")
        prop = window.get_full_property(atom, 0)
    except Exception:  # noqa: BLE001
        return None
    if prop is None or not prop.value:
        return None
    return int(prop.value[0])


def focus_changed_since(context: DictationContext) -> bool:
    """True when the user has moved to a different window since key-down.

    False on Wayland — not because focus is stable there, but because it cannot be
    observed. The insertion ladder treats "unknown" as "proceed", which is the
    same trade every Wayland text-injection tool makes.
    """
    if context.target_window is None:
        return False
    window = _focused_window()
    if window is None:
        return False
    holder = _walk_for_class(window)
    if holder is None:
        return False
    return holder.id != context.target_window
