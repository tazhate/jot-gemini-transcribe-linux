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

"""Input devices, via the PulseAudio protocol PipeWire also speaks.

`pactl` is the one interface present on both a plain PulseAudio box and a
PipeWire one, which is why device listing goes through it rather than through
libpipewire directly.
"""

from __future__ import annotations

import shutil
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass

from ..core import log


@dataclass(frozen=True)
class InputDevice:
    name: str          # pactl source name, the value passed to parec --device
    description: str   # human label for Settings
    is_monitor: bool   # a loopback of an output, not a microphone


def _pactl(*args: str, timeout: float = 3.0) -> str:
    if not shutil.which("pactl"):
        return ""
    try:
        result = subprocess.run(
            ["pactl", *args], capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.SubprocessError) as error:
        log.audio.debug("pactl %s failed: %s", " ".join(args), error)
        return ""
    return result.stdout


def default_source() -> str | None:
    """The system's current default input, or None when there is no audio server."""
    for line in _pactl("info").splitlines():
        if line.startswith("Default Source:"):
            name = line.split(":", 1)[1].strip()
            return name or None
    return None


def input_devices(include_monitors: bool = False) -> list[InputDevice]:
    """Every capture source. Monitors are hidden by default — dictating into a
    monitor records the desktop's own output, which is never what a user means by
    "microphone"."""
    devices: list[InputDevice] = []
    for line in _pactl("list", "short", "sources").splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        name = parts[1]
        is_monitor = name.endswith(".monitor")
        if is_monitor and not include_monitors:
            continue
        devices.append(InputDevice(name=name, description=_describe(name), is_monitor=is_monitor))
    return devices


def _describe(source_name: str) -> str:
    """Pull the human-readable Description for one source."""
    capture = False
    for line in _pactl("list", "sources").splitlines():
        stripped = line.strip()
        if stripped.startswith("Name:"):
            capture = stripped.split(":", 1)[1].strip() == source_name
        elif capture and stripped.startswith("Description:"):
            return stripped.split(":", 1)[1].strip()
    return source_name


def has_any_input() -> bool:
    """False on a machine with no capture device at all — the difference between
    "mic didn't start" and "there is no mic", which is the difference between
    useless advice and useful advice."""
    return bool(input_devices()) or default_source() is not None


class DefaultInputMonitor:
    """Watches for default-input changes so a prewarmed capture graph can be
    rebuilt the moment the input moves — the first dictation on newly connected
    headphones should be as fast as the last one on the built-in mic."""

    def __init__(self, on_change: Callable[[str | None], None]) -> None:
        self._on_change = on_change
        self._process: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._current = default_source()

    def start(self) -> None:
        if not shutil.which("pactl") or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="jot-input-monitor", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            self._process = subprocess.Popen(
                ["pactl", "subscribe"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        except OSError as error:
            log.audio.debug("pactl subscribe unavailable: %s", error)
            return
        assert self._process.stdout is not None
        for line in self._process.stdout:
            if self._stop.is_set():
                break
            # Server events carry default-device changes; source events cover
            # plug/unplug. Both are cheap enough to re-resolve on.
            if "on server" not in line and "on source" not in line:
                continue
            resolved = default_source()
            if resolved != self._current:
                self._current = resolved
                log.audio.info("default input changed")
                self._on_change(resolved)

    def stop(self) -> None:
        self._stop.set()
        if self._process is not None:
            self._process.terminate()
            self._process = None
