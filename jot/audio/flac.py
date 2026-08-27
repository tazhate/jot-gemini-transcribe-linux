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

"""WAV -> FLAC transcode at key-up.

FLAC roughly halves the upload for speech, which is the difference between a
fast dictation and a slow one on a weak uplink. It is an OPTIMISATION, not a
requirement: when the `flac` binary is missing the WAV is uploaded as-is, because
refusing to transcribe over a missing compressor would trade the user's words for
a packaging detail. Gemini accepts audio/wav.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from ..core import log
from .wav import repair_header


@dataclass
class EncodedAudio:
    path: Path
    byte_count: int
    encode_seconds: float
    mime_type: str
    #: True when `path` is a derived file the caller should delete after upload.
    #: False when it IS the session's master WAV, which must survive for Retry.
    is_derived: bool


class EncodeError(Exception):
    pass


def available() -> bool:
    return shutil.which("flac") is not None


def encode(wav_path: Path, flac_path: Path) -> EncodedAudio:
    """Encode, or fall back to the WAV. Raises EncodeError only when the source
    audio itself is unusable — a missing encoder is never fatal."""
    started = time.monotonic()
    if not wav_path.exists():
        raise EncodeError(f"no audio at {wav_path}")
    # A crash-interrupted WAV still carries the streaming 0xFFFFFFFF sizes; the
    # encoder would read them literally and bail.
    repair_header(wav_path)

    if not available():
        size = wav_path.stat().st_size
        log.transcription.info("flac not installed — uploading WAV (%d bytes)", size)
        return EncodedAudio(
            path=wav_path,
            byte_count=size,
            encode_seconds=time.monotonic() - started,
            mime_type="audio/wav",
            is_derived=False,
        )

    flac_path.unlink(missing_ok=True)
    try:
        result = subprocess.run(
            ["flac", "--silent", "--best", "--no-padding",
             "-o", str(flac_path), str(wav_path)],
            capture_output=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise EncodeError(f"flac failed: {error}") from error

    if result.returncode != 0 or not flac_path.exists():
        detail = result.stderr.decode("utf-8", "replace").strip()
        # Encoder trouble must not cost the dictation: upload the master instead.
        log.transcription.warning("flac exited %d (%s) — uploading WAV",
                                  result.returncode, detail or "no detail")
        size = wav_path.stat().st_size
        return EncodedAudio(
            path=wav_path,
            byte_count=size,
            encode_seconds=time.monotonic() - started,
            mime_type="audio/wav",
            is_derived=False,
        )

    return EncodedAudio(
        path=flac_path,
        byte_count=flac_path.stat().st_size,
        encode_seconds=time.monotonic() - started,
        mime_type="audio/flac",
        is_derived=True,
    )
