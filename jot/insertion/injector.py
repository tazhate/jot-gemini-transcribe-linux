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

"""Synthetic keyboard input: typing text, and pressing the paste chord.

X11 goes through `xdotool`, which handles the part that matters and is easy to
get wrong: a character with no keysym on the current layout gets temporarily
bound to a spare keycode, typed, and unbound. Hand-rolling that over XTEST is how
dictation ends up dropping every accented character.

Wayland goes through `ydotool`, which needs a running daemon and write access to
/dev/uinput. When it is missing, typing is simply unavailable and the ladder
falls through to the clipboard — which is why the clipboard rung exists.
"""

from __future__ import annotations

import shutil
import subprocess

from ..core import log
from ..platform import is_wayland

#: Inter-keystroke delay. Zero-gap synthetic keystrokes are dedupe-prone in
#: Chromium; 12ms is below human perception and above that threshold.
TYPE_DELAY_MS = 12
_TIMEOUT = 30.0

#: Linux input event codes, for ydotool's keycode:state syntax.
_YDOTOOL_KEYS = {
    "ctrl": 29,     # KEY_LEFTCTRL
    "shift": 42,    # KEY_LEFTSHIFT
    "v": 47,        # KEY_V
}


def typing_available() -> bool:
    return bool(shutil.which("ydotool") if is_wayland() else shutil.which("xdotool"))


def typing_tool_hint() -> str:
    return "ydotool (plus its daemon)" if is_wayland() else "xdotool"


def type_text(text: str) -> bool:
    """Type `text` character by character. Returns whether the tool accepted it —
    there is no delivery receipt for synthetic input on either display server."""
    if not typing_available():
        return False
    try:
        if is_wayland():
            command = ["ydotool", "type", "--key-delay", str(TYPE_DELAY_MS), "--", text]
        else:
            command = ["xdotool", "type", "--clearmodifiers", "--delay",
                       str(TYPE_DELAY_MS), "--", text]
        result = subprocess.run(command, capture_output=True, timeout=_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        log.insertion.error("typing failed: %s", error)
        return False
    if result.returncode != 0:
        log.insertion.warning("typing tool exited %d: %s", result.returncode,
                              result.stderr.decode("utf-8", "replace").strip())
        return False
    return True


def press_chord(chord: str) -> bool:
    """Press a chord like "ctrl+v" or "ctrl+shift+v"."""
    if not typing_available():
        return False
    try:
        if is_wayland():
            keys = [_YDOTOOL_KEYS[part] for part in chord.split("+") if part in _YDOTOOL_KEYS]
            if len(keys) != len(chord.split("+")):
                log.insertion.error("unmapped chord for ydotool: %s", chord)
                return False
            sequence = [f"{code}:1" for code in keys] + [f"{code}:0" for code in reversed(keys)]
            command = ["ydotool", "key", *sequence]
        else:
            command = ["xdotool", "key", "--clearmodifiers", chord]
        result = subprocess.run(command, capture_output=True, timeout=_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        log.insertion.error("chord %s failed: %s", chord, error)
        return False
    if result.returncode != 0:
        log.insertion.warning("chord tool exited %d: %s", result.returncode,
                              result.stderr.decode("utf-8", "replace").strip())
        return False
    return True
