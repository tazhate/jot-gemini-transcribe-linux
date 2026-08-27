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

"""Session-type detection and everything that branches on it."""

from __future__ import annotations

import os
from enum import Enum


class SessionType(Enum):
    X11 = "x11"
    WAYLAND = "wayland"
    UNKNOWN = "unknown"


def session_type() -> SessionType:
    """What we are actually running on.

    XDG_SESSION_TYPE is the declared answer and WAYLAND_DISPLAY/DISPLAY are the
    observable ones. They disagree more often than they should — XWayland sets
    DISPLAY inside a Wayland session, and some display managers leave
    XDG_SESSION_TYPE unset — so the observable signals win.
    """
    declared = (os.environ.get("XDG_SESSION_TYPE") or "").lower()
    if os.environ.get("WAYLAND_DISPLAY"):
        return SessionType.WAYLAND
    if os.environ.get("DISPLAY"):
        return SessionType.X11
    if declared in ("x11", "wayland"):
        return SessionType(declared)
    return SessionType.UNKNOWN


def is_wayland() -> bool:
    return session_type() is SessionType.WAYLAND


def is_x11() -> bool:
    return session_type() is SessionType.X11
