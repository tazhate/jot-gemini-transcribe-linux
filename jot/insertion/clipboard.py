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

"""The clipboard, and putting back what was there.

Text lands on the clipboard for a second during a paste, and the user's own
clipboard has to survive that. The snapshot keeps every advertised type, not just
text — restoring a copied image as its bare filename would be its own small
disaster.

Both backends are external binaries on purpose. X11 clipboard ownership belongs
to a live process: `xclip` forks one that outlives the call, which is exactly the
behaviour needed, and reimplementing it over python-xlib would mean owning the
INCR protocol for large transfers.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field

from ..core import log
from ..platform import is_wayland

#: Types worth restoring, per backend. Everything else on the clipboard is a
#: duplicate representation of one of these, and asking for all of them makes the
#: snapshot cost scale with whatever giant thing the user last copied.
#:
#: The two servers name text differently and it is NOT cosmetic: X11 advertises
#: the X-atom spelling (UTF8_STRING), Wayland the MIME spelling. Using the Wayland
#: names against xclip silently matches nothing, which turns a restore into a
#: wipe of the user's clipboard — measured, the hard way.
_X11_RESTORE_TYPES = (
    "UTF8_STRING",
    "text/html",
    "image/png",
    "x-special/gnome-copied-files",
    "text/uri-list",
)
_WAYLAND_RESTORE_TYPES = (
    "text/plain;charset=utf-8",
    "text/html",
    "image/png",
    "x-special/gnome-copied-files",
    "text/uri-list",
)


def _restore_types() -> tuple[str, ...]:
    return _WAYLAND_RESTORE_TYPES if is_wayland() else _X11_RESTORE_TYPES

_TIMEOUT = 3.0


@dataclass
class ClipboardSnapshot:
    entries: dict[str, bytes] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return not self.entries


def available() -> bool:
    return bool(_tool())


def _tool() -> str | None:
    if is_wayland():
        return "wl-copy" if shutil.which("wl-copy") and shutil.which("wl-paste") else None
    return "xclip" if shutil.which("xclip") else None


def missing_tool_hint() -> str:
    return "wl-clipboard" if is_wayland() else "xclip"


def read_text() -> str | None:
    try:
        if is_wayland():
            result = subprocess.run(
                ["wl-paste", "--no-newline", "--type", "text/plain;charset=utf-8"],
                capture_output=True, timeout=_TIMEOUT, check=False,
            )
        else:
            result = subprocess.run(
                ["xclip", "-selection", "clipboard", "-o", "-t", "UTF8_STRING"],
                capture_output=True, timeout=_TIMEOUT, check=False,
            )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", "replace") or None


def set_text(text: str) -> bool:
    tool = _tool()
    if tool is None:
        log.insertion.error("no clipboard tool — install %s", missing_tool_hint())
        return False
    try:
        if is_wayland():
            subprocess.run(["wl-copy", "--type", "text/plain;charset=utf-8"],
                           input=text.encode("utf-8"), timeout=_TIMEOUT, check=False)
        else:
            # xclip forks and keeps owning the selection until something else
            # claims it — do not wait on it.
            subprocess.Popen(
                ["xclip", "-selection", "clipboard", "-t", "UTF8_STRING"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ).communicate(text.encode("utf-8"), timeout=_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as error:
        log.insertion.error("clipboard write failed: %s", error)
        return False
    return True


def snapshot() -> ClipboardSnapshot:
    """Capture what is on the clipboard now, so it can be put back after a paste."""
    entries: dict[str, bytes] = {}
    for mime in _available_types():
        data = _read_type(mime)
        if data:
            entries[mime] = data
    if not entries:
        # Belt and braces against a TARGETS list we failed to parse: an empty
        # snapshot is indistinguishable from an empty clipboard, and restoring the
        # wrong one of those destroys whatever the user had copied.
        text = read_text()
        if text:
            entries[_restore_types()[0]] = text.encode("utf-8")
    return ClipboardSnapshot(entries=entries)


def restore(snap: ClipboardSnapshot) -> None:
    """Put the snapshot back. An empty snapshot clears the clipboard, which is the
    honest restoration of "there was nothing there"."""
    tool = _tool()
    if tool is None:
        return
    if snap.is_empty:
        clear()
        return
    # One type per call is all either tool offers; the first write wins ownership
    # and later ones replace it, so restore the richest type last.
    known = _restore_types()
    ordered = sorted(snap.entries.items(),
                     key=lambda item: known.index(item[0]) if item[0] in known else 99,
                     reverse=True)
    for mime, data in ordered:
        try:
            if is_wayland():
                subprocess.run(["wl-copy", "--type", mime], input=data,
                               timeout=_TIMEOUT, check=False)
            else:
                subprocess.Popen(
                    ["xclip", "-selection", "clipboard", "-t", mime],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                ).communicate(data, timeout=_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as error:
            log.insertion.debug("clipboard restore of %s failed: %s", mime, error)


def clear() -> None:
    try:
        if is_wayland():
            subprocess.run(["wl-copy", "--clear"], timeout=_TIMEOUT, check=False)
        else:
            subprocess.Popen(
                ["xclip", "-selection", "clipboard"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ).communicate(b"", timeout=_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        pass


def _available_types() -> list[str]:
    try:
        if is_wayland():
            result = subprocess.run(["wl-paste", "--list-types"],
                                    capture_output=True, timeout=_TIMEOUT, check=False)
            offered = {line.strip() for line in result.stdout.decode().splitlines()}
        else:
            result = subprocess.run(["xclip", "-selection", "clipboard", "-o", "-t", "TARGETS"],
                                    capture_output=True, timeout=_TIMEOUT, check=False)
            offered = {line.strip() for line in result.stdout.decode().splitlines()}
    except (OSError, subprocess.SubprocessError):
        return []
    return [mime for mime in _restore_types() if mime in offered]


def _read_type(mime: str) -> bytes | None:
    try:
        if is_wayland():
            result = subprocess.run(["wl-paste", "--no-newline", "--type", mime],
                                    capture_output=True, timeout=_TIMEOUT, check=False)
        else:
            result = subprocess.run(["xclip", "-selection", "clipboard", "-o", "-t", mime],
                                    capture_output=True, timeout=_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 and result.stdout else None
