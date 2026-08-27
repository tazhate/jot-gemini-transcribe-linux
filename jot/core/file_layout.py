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

"""Where everything lives on disk, XDG-style.

One folder per dictation: audio.wav (crash-safe master), audio.flac (upload copy,
deleted once uploaded), meta.json. macOS Jot used CAF; the Linux master is a
plain 16 kHz mono Int16 WAV written header-first so a `kill -9` leaves a file
every audio tool can still read.
"""

from __future__ import annotations

import datetime as dt
import os
import uuid
from pathlib import Path

#: Test hook: the suite MUST sandbox here — it once wrote failed-session folders
#: straight into the user's real History.
_override_root: Path | None = None

#: 16 kHz mono Int16 — the format the capture engine writes and the byte-rate
#: every duration estimate divides by.
SAMPLE_RATE = 16_000
CHANNELS = 1
BYTES_PER_FRAME = 2
BYTE_RATE = SAMPLE_RATE * CHANNELS * BYTES_PER_FRAME  # 32,000 B/s
WAV_HEADER_BYTES = 44


def set_override_root(path: Path | None) -> None:
    global _override_root
    _override_root = path


def data_root() -> Path:
    """~/.local/share/jot — recordings and the history index."""
    if _override_root is not None:
        return _override_root
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "jot"


def config_root() -> Path:
    """~/.config/jot — settings.json, dictionary.json, the API key fallback file."""
    if _override_root is not None:
        return _override_root / "config"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "jot"


def recordings_root() -> Path:
    return data_root() / "recordings"


def history_db() -> Path:
    return data_root() / "history.sqlite"


def make_session_folder(session_id: uuid.UUID, now: dt.datetime | None = None) -> Path:
    """Creates (if needed) and returns a fresh session folder. The name is
    timestamp-prefixed so the folders sort by hand in a file manager."""
    stamp = (now or dt.datetime.now()).strftime("%Y%m%d-%H%M%S")
    folder = recordings_root() / f"{stamp}-{str(session_id)[:8]}"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def audio_wav(folder: Path) -> Path:
    return folder / "audio.wav"


def audio_flac(folder: Path) -> Path:
    return folder / "audio.flac"


def meta_json(folder: Path) -> Path:
    return folder / "meta.json"


def estimated_duration(wav_path: Path) -> float | None:
    """Duration estimate from WAV byte size — for crash-recovered sessions whose
    meta never got a duration."""
    try:
        size = wav_path.stat().st_size
    except OSError:
        return None
    if size <= 4096:
        return None
    return (size - WAV_HEADER_BYTES) / BYTE_RATE
