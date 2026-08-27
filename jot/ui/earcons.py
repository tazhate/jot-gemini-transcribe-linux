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

"""Earcons — the six sounds that make the pill feel physical.

Playback is fire-and-forget through the audio server's own player, on its own
process. The sounds are short enough that overlapping them is fine, and blocking
the UI thread on audio would be a strange way to lose a dictation.
"""

from __future__ import annotations

import shutil
import subprocess
from enum import Enum

from ..core import log
from ..storage.settings import SettingsStore
from .tokens import RESOURCES


class Earcon(Enum):
    START = "start"
    STOP = "stop"
    LOCK = "lock"
    SUCCESS = "success"
    CANCEL = "cancel"
    ERROR = "error"
    CELEBRATION = "celebration"


class EarconPlayer:
    def __init__(self, settings: SettingsStore | None = None) -> None:
        self._settings = settings or SettingsStore()
        self._player = _find_player()
        if self._player is None:
            log.ui.info("no audio player found (pw-play/paplay/aplay) — earcons are off")

    def play(self, earcon: Earcon) -> None:
        if self._player is None or not self._settings.sounds_enabled:
            return
        path = RESOURCES / "sounds" / f"{earcon.value}.wav"
        if not path.exists():
            return
        try:
            subprocess.Popen(
                [*self._player, str(path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as error:
            log.ui.debug("earcon %s failed: %s", earcon.value, error)


def _find_player() -> list[str] | None:
    if shutil.which("pw-play"):
        return ["pw-play"]
    if shutil.which("paplay"):
        return ["paplay"]
    if shutil.which("aplay"):
        return ["aplay", "-q"]
    return None
