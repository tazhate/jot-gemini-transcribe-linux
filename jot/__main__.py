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

"""Entry point.

`jot` runs the app. `jot doctor` prints what the machine can and cannot do, which
is the first thing to ask for in a bug report.
"""

from __future__ import annotations

import argparse
import sys

from . import __version__
from .core import log


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jot", description="Gemini dictation for Linux")
    parser.add_argument(
        "command",
        nargs="?",
        choices=("run", "doctor", "settings", "history", "dictionary", "onboarding"),
        default="run",
        help="run the app, check this machine, or open a window in the running copy",
    )
    parser.add_argument("--version", action="version", version=f"jot {__version__}")
    parser.add_argument(
        "--log", default=None, help="log level: debug, info, warning (or set JOT_LOG)"
    )
    arguments = parser.parse_args(argv)
    log.configure(arguments.log)

    if arguments.command == "doctor":
        return _doctor()
    if arguments.command != "run":
        return _open_window(arguments.command)
    return _run()


def _open_window(section: str) -> int:
    """Ask the running copy to show a window.

    This is the whole fallback when there is no tray icon — on a desktop without
    a StatusNotifier host, it is the only way in. Gio exports the app's actions
    on the session bus for free, so this needs no extra plumbing on the app side.
    """
    from gi.repository import Gio, GLib

    from .ui.app import APP_ID

    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync(
            APP_ID,
            "/" + APP_ID.replace(".", "/"),
            "org.gtk.Actions",
            "Activate",
            GLib.Variant("(sava{sv})", (section, [], {})),
            None,
            Gio.DBusCallFlags.NONE,
            3000,
            None,
        )
    except GLib.Error as error:
        if "ServiceUnknown" in error.message or "NameHasNoOwner" in error.message:
            print("Jot is not running. Start it with: jot", file=sys.stderr)
        else:
            print(f"Could not reach the running copy: {error.message}", file=sys.stderr)
        return 1
    return 0


def _run() -> int:
    from .ui.app import JotApplication

    return JotApplication().run([])


def _doctor() -> int:
    """Everything a bug report needs, and the exact command to fix each gap."""
    from .audio import devices, flac
    from .core import file_layout
    from .insertion import clipboard, injector
    from .platform import session_type
    from .storage import secrets

    session = session_type().value
    #: (label, is satisfied, what to say when it is, what to do when it is not)
    checks: list[tuple[str, bool, str, str]] = [
        ("Session type", True, session, ""),
        (
            "Microphone",
            devices.has_any_input(),
            devices.default_source() or "present",
            "no capture device found — plug one in",
        ),
        (
            "Recorder",
            _which("parec") or _which("pw-record"),
            "parec" if _which("parec") else "pw-record",
            "install pulseaudio-utils (parec) or pipewire-bin (pw-record)",
        ),
        (
            "Key watching",
            _backend_ok(),
            "XRecord" if session == "x11" else "evdev",
            "XRecord extension is missing"
            if session == "x11"
            else "no /dev/input access — sudo usermod -aG input $USER, then log back in",
        ),
        (
            "Typing into apps",
            injector.typing_available(),
            "xdotool" if session == "x11" else "ydotool",
            f"install {injector.typing_tool_hint()}",
        ),
        (
            "Clipboard",
            clipboard.available(),
            "xclip" if session == "x11" else "wl-clipboard",
            f"install {clipboard.missing_tool_hint()}",
        ),
        (
            "FLAC compression",
            flac.available(),
            "flac",
            "install flac — optional, WAV is uploaded instead (roughly 2x the bytes)",
        ),
        (
            "API key",
            secrets.load_api_key() is not None,
            secrets.storage_description(),
            "not set — add one in Settings → Advanced, or run jot and finish setup",
        ),
        (
            "Tray",
            _tray_ok(),
            "a StatusNotifier host is running",
            _tray_hint(),
        ),
    ]

    width = max(len(name) for name, *_rest in checks)
    failures = 0
    for name, ok, good, bad in checks:
        if not ok:
            failures += 1
        print(f"{name.ljust(width)}  {'ok     ' if ok else 'MISSING'}  {good if ok else bad}")
    print()

    from .platform.advisories import Severity, wayland_advisories

    gaps = wayland_advisories()
    if gaps:
        print("On Wayland:")
        for advisory in gaps:
            marker = {
                Severity.BLOCKING: "  [blocks dictation] ",
                Severity.DEGRADED: "  [degraded]         ",
                Severity.INHERENT: "  [by design]        ",
            }[advisory.severity]
            print(f"{marker}{advisory.summary}")
            if advisory.fix:
                print(f"{' ' * len(marker)}fix: {advisory.fix}")
            failures += advisory.severity is Severity.BLOCKING
        print()
    print(f"Recordings: {file_layout.recordings_root()}")
    print(f"Settings:   {file_layout.config_root() / 'settings.json'}")
    return 1 if failures else 0


def _which(binary: str) -> bool:
    import shutil

    return shutil.which(binary) is not None


def _backend_ok() -> bool:
    from .platform import is_wayland

    if is_wayland():
        try:
            import evdev

            return bool(evdev.list_devices())
        except Exception:  # noqa: BLE001
            return False
    try:
        from Xlib import display

        return display.Display().has_extension("RECORD")
    except Exception:  # noqa: BLE001
        return False


def _tray_hint() -> str:
    from .platform.advisories import tray_advisory

    advisory = tray_advisory()
    return advisory.one_line if advisory is not None else "no tray host"


def _tray_ok() -> bool:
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


if __name__ == "__main__":
    sys.exit(main())
