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

"""Streaming WAV writer — the crash-safe master format.

macOS Jot wrote CAF because AVAudioFile finalizes a CAF header incrementally. The
Linux equivalent is a hand-rolled RIFF writer that emits the header BEFORE the
first sample and patches the two size fields on close.

Between those two moments the sizes on disk are deliberately 0xFFFFFFFF rather
than 0: a `kill -9` then leaves a file that streams to EOF in ffmpeg, sox and
every browser, instead of one that reads as an empty recording. `repair_header`
rewrites the real sizes from the file length, and recovery calls it before
handing audio to the encoder.
"""

from __future__ import annotations

import struct
from pathlib import Path

from ..core.file_layout import BYTES_PER_FRAME, CHANNELS, SAMPLE_RATE, WAV_HEADER_BYTES

#: Written while recording is in flight — "size unknown, read to EOF".
STREAMING_SIZE = 0xFFFFFFFF


def _header(data_bytes: int, riff_bytes: int) -> bytes:
    byte_rate = SAMPLE_RATE * CHANNELS * BYTES_PER_FRAME
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        riff_bytes,
        b"WAVE",
        b"fmt ",
        16,                              # PCM fmt chunk size
        1,                               # PCM
        CHANNELS,
        SAMPLE_RATE,
        byte_rate,
        CHANNELS * BYTES_PER_FRAME,      # block align
        BYTES_PER_FRAME * 8,             # bits per sample
        b"data",
        data_bytes,
    )


class WavWriter:
    """Append-only writer. Not thread-safe by itself — the capture engine owns it
    from a single reader thread."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = path.open("wb")
        self._handle.write(_header(STREAMING_SIZE, STREAMING_SIZE))
        self._handle.flush()
        self.bytes_written = 0
        self._closed = False

    def write(self, chunk: bytes) -> None:
        self._handle.write(chunk)
        self.bytes_written += len(chunk)

    def flush(self) -> None:
        self._handle.flush()

    def close(self) -> None:
        """Patch the real sizes in and close. Idempotent."""
        if self._closed:
            return
        self._closed = True
        try:
            self._handle.flush()
            self._handle.seek(0)
            self._handle.write(_header(self.bytes_written, 36 + self.bytes_written))
            self._handle.flush()
        finally:
            self._handle.close()

    @property
    def frames(self) -> int:
        return self.bytes_written // (BYTES_PER_FRAME * CHANNELS)


def repair_header(path: Path) -> bool:
    """Rewrite a streaming header with the real sizes, derived from the file length.

    Returns True when the file was repaired (or already sound), False when it is
    too short to hold audio at all. Recovery runs this on every crash-interrupted
    WAV before uploading it.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if size <= WAV_HEADER_BYTES:
        return False
    data_bytes = size - WAV_HEADER_BYTES
    try:
        with path.open("r+b") as handle:
            handle.seek(0)
            handle.write(_header(data_bytes, 36 + data_bytes))
            handle.flush()
    except OSError:
        return False
    return True
