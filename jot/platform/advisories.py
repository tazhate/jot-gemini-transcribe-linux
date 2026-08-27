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

"""What this machine cannot do, said out loud.

Wayland forbids things Jot needs, and each gap fails in its own quiet way: the
key is never seen, the text never lands, the pill appears somewhere random. A
tool that discovers these at the moment the user is mid-sentence, and says
nothing until then, is worse than one that says so at launch.

Every advisory carries the command that fixes it. "Permission denied" without
the fix is a bug report waiting to happen.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from enum import Enum, auto
from glob import glob

from . import is_wayland


class Severity(Enum):
    #: Dictation cannot work at all until this is fixed.
    BLOCKING = auto()
    #: Dictation works, but something visible is degraded.
    DEGRADED = auto()
    #: A property the macOS build had that Linux cannot provide here. Nothing to
    #: fix; the user should simply know.
    INHERENT = auto()


@dataclass(frozen=True)
class Advisory:
    severity: Severity
    #: One line, in the pill. No jargon, no API names.
    summary: str
    #: The command or setting that fixes it, or "" when nothing can.
    fix: str

    @property
    def one_line(self) -> str:
        return f"{self.summary} — {self.fix}" if self.fix else self.summary


def wayland_advisories() -> list[Advisory]:
    """Ordered worst-first, so callers that show only one show the one that matters."""
    if not is_wayland():
        return []

    found: list[Advisory] = []

    if not _can_read_input_devices():
        found.append(Advisory(
            Severity.BLOCKING,
            "Jot can't see your keyboard on Wayland",
            "sudo usermod -aG input $USER, then log out and back in",
        ))

    if not shutil.which("ydotool"):
        found.append(Advisory(
            Severity.BLOCKING,
            "Jot can't type into other apps",
            "sudo apt install ydotool",
        ))
    elif not _ydotool_daemon_running():
        found.append(Advisory(
            Severity.BLOCKING,
            "ydotool's daemon isn't running, so nothing can be typed",
            "systemctl --user enable --now ydotool",
        ))

    if not shutil.which("wl-copy"):
        found.append(Advisory(
            Severity.BLOCKING,
            "Jot can't reach the clipboard",
            "sudo apt install wl-clipboard",
        ))

    if not _layer_shell_available():
        found.append(Advisory(
            Severity.DEGRADED,
            "The pill will appear wherever your compositor puts it",
            "sudo apt install gir1.2-gtk4layershell-1.0",
        ))

    found.append(Advisory(
        Severity.INHERENT,
        "On Wayland, Jot can't tell which window has focus or when a password "
        "prompt is up — switch windows mid-dictation and the text may land in "
        "the wrong one",
        "",
    ))
    return found


def blocking_advisories() -> list[Advisory]:
    return [item for item in wayland_advisories() if item.severity is Severity.BLOCKING]


def tray_advisory() -> Advisory | None:
    """Why there is no tray icon, when there is no tray icon.

    "Install the AppIndicator extension" is the wrong advice for the common case
    on Ubuntu, where the extension ships with the system and is merely switched
    off. Telling someone to install what they already have is how a two-second
    fix turns into a bug report.
    """
    if _status_notifier_host_present():
        return None
    state = _gnome_extension_state("ubuntu-appindicators@ubuntu.com") or _gnome_extension_state(
        "appindicatorsupport@rgcjonas.gmail.com"
    )
    if state == "installed-disabled":
        return Advisory(
            Severity.DEGRADED,
            "No tray icon — the AppIndicator extension is installed but switched off",
            "gnome-extensions enable ubuntu-appindicators@ubuntu.com",
        )
    if state == "missing" and _is_gnome():
        return Advisory(
            Severity.DEGRADED,
            "No tray icon — GNOME needs the AppIndicator extension to show one",
            "sudo apt install gnome-shell-extension-appindicator, then log back in",
        )
    return Advisory(
        Severity.DEGRADED,
        "No tray icon — nothing on this desktop is hosting one",
        "open windows with: jot settings",
    )


def _status_notifier_host_present() -> bool:
    try:
        from gi.repository import Gio, GLib

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
            "GetNameOwner", GLib.Variant("(s)", ("org.kde.StatusNotifierWatcher",)),
            None, Gio.DBusCallFlags.NONE, 2000, None,
        )
        return True
    except Exception:  # noqa: BLE001
        return False


def _is_gnome() -> bool:
    return "gnome" in (os.environ.get("XDG_CURRENT_DESKTOP") or "").lower()


def _gnome_extension_state(uuid: str) -> str | None:
    """"enabled", "installed-disabled", "missing", or None when GNOME is not here."""
    if not _is_gnome() or not shutil.which("gnome-extensions"):
        return None
    try:
        result = subprocess.run(
            ["gnome-extensions", "info", uuid], capture_output=True, text=True,
            timeout=3, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return "missing"
    return "enabled" if "Enabled: Yes" in result.stdout else "installed-disabled"


def startup_advisory() -> Advisory | None:
    """The single most important thing to say at launch, if anything."""
    found = [item for item in wayland_advisories() if item.severity is not Severity.INHERENT]
    return found[0] if found else None


def _can_read_input_devices() -> bool:
    devices = glob("/dev/input/event*")
    return any(os.access(path, os.R_OK) for path in devices)


def _ydotool_daemon_running() -> bool:
    """The daemon owns /dev/uinput; ydotool itself just talks to its socket.

    Checked by socket first because the daemon is packaged three different ways
    across distributions and only some of them use a systemd user unit.
    """
    socket = os.environ.get("YDOTOOL_SOCKET") or "/tmp/.ydotool_socket"
    if os.path.exists(socket):
        return True
    try:
        result = subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", "ydotool"],
            timeout=2, check=False,
        )
        if result.returncode == 0:
            return True
        result = subprocess.run(
            ["systemctl", "is-active", "--quiet", "ydotoold"], timeout=2, check=False
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _layer_shell_available() -> bool:
    try:
        import gi

        gi.require_version("Gtk4LayerShell", "1.0")
        from gi.repository import Gtk4LayerShell  # noqa: F401

        return True
    except Exception:  # noqa: BLE001 — the binding is simply not installed
        return False
