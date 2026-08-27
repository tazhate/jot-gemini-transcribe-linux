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

""""Is a password prompt on screen?" — the Linux stand-in for macOS secure input.

macOS exposes a system-wide flag (`IsSecureEventInputEnabled`). X11 has no such
thing, but it has something almost as good for this specific question: password
dialogs take an exclusive keyboard grab so no other client can see the
keystrokes. polkit, gnome-screensaver, ssh-askpass, pinentry and every lock
screen do it. Probing for that grab answers "would my keystrokes be private
right now?", which is the question F18 actually asks.

The probe is a grab attempt that is released immediately on success. It is the
same technique xdotool uses to wait for a free keyboard.

On Wayland there is no equivalent — and no way for one client to observe another
at all — so this reports False and the honest consequence is documented in the
README: on Wayland, Jot cannot detect a password prompt for you.
"""

from __future__ import annotations

from ..core import log
from . import is_x11
from .focus import current_context

#: Window classes that ARE password prompts. Belt and braces for the grab probe:
#: a dialog that has not taken its grab yet (or took it on a different device)
#: still gets caught by name.
_ASKPASS_CLASSES = {
    "ssh-askpass",
    "x11-ssh-askpass",
    "lxqt-openssh-askpass",
    "polkit-gnome-authentication-agent-1",
    "polkit-kde-authentication-agent-1",
    "gcr-prompter",
    "gnome-screensaver",
    "org.gnome.screenshield",
    "pinentry",
    "pinentry-gtk-2",
    "pinentry-qt",
    "pinentry-gnome3",
    "keepassxc",
    "bitwarden",
    "seahorse",
    "gnome-keyring-prompt",
}


def is_active() -> bool:
    """True when the keyboard is exclusively grabbed or a known password prompt
    has focus. False whenever we cannot tell — a false positive here refuses a
    legitimate dictation, which is the worse failure of the two."""
    context = current_context()
    app_id = (context.target_app_id or "").lower()
    if app_id in _ASKPASS_CLASSES:
        return True
    return _keyboard_is_grabbed()


def holder_name() -> str | None:
    """The app to name in the refusal message, when we can identify one."""
    context = current_context()
    app_id = (context.target_app_id or "").lower()
    if app_id in _ASKPASS_CLASSES:
        return context.target_app_name or context.target_app_id
    return None


def _keyboard_is_grabbed() -> bool:
    if not is_x11():
        return False
    try:
        from Xlib import X

        from .focus import _display

        disp = _display()
        if disp is None:
            return False
        root = disp.screen().root
        result = root.grab_keyboard(
            owner_events=False,
            pointer_mode=X.GrabModeAsync,
            keyboard_mode=X.GrabModeAsync,
            time=X.CurrentTime,
        )
        if result == X.GrabSuccess:
            # Ours now — hand it straight back. Holding it for even one dictation
            # would break every other keyboard shortcut on the desktop.
            disp.ungrab_keyboard(X.CurrentTime)
            disp.sync()
            return False
        return True  # AlreadyGrabbed / Frozen / NotViewable — someone owns it
    except Exception as error:  # noqa: BLE001
        log.insertion.debug("keyboard grab probe failed: %s", error)
        return False
