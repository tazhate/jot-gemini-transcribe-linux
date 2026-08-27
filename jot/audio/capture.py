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

"""Crash-safe capture: PCM to disk from the first millisecond.

The engine shells out to `parec` (PulseAudio protocol, which PipeWire serves too)
and reads raw s16le off its stdout on a dedicated thread. No Python audio binding
is involved, which means no libportaudio, no wheel to build, and one less thing
between the microphone and the disk.

Every callback is marshalled onto the coordinator's event loop with
`call_soon_threadsafe`, so the coordinator itself never sees another thread.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

import numpy as np

from ..core import log
from ..core.audio_level import level_from_rms
from ..core.file_layout import BYTES_PER_FRAME, CHANNELS, SAMPLE_RATE
from ..core.services import AudioCaptureResult
from .devices import default_source, has_any_input
from .wav import WavWriter

#: ~100ms per read. The tap rate the noise floor's 600-sample window assumes.
CHUNK_FRAMES = SAMPLE_RATE // 10
CHUNK_BYTES = CHUNK_FRAMES * CHANNELS * BYTES_PER_FRAME
#: Consecutive failed writes before we declare the disk gone (F22). One transient
#: ENOSPC blip should not end a dictation; a full disk should.
WRITE_FAILURE_LIMIT = 3
#: Int16 full scale — the divisor that turns raw samples into 0..1 linear RMS.
FULL_SCALE = 32768.0


class CaptureError(Exception):
    def __init__(self, message: str, no_input_device: bool = False) -> None:
        super().__init__(message)
        #: Read by the coordinator to tell "mic didn't start" from "there is no mic".
        self.no_input_device = no_input_device


class AudioCaptureEngine:
    """One recording. Constructed per session (or handed over by WarmEnginePool),
    started once, stopped once."""

    def __init__(self, device: str | None = None) -> None:
        self.on_level: Callable[[float], None] | None = None
        self.on_device_change: Callable[[str], None] | None = None
        self.on_write_failure: Callable[[], None] | None = None
        self.on_engine_died: Callable[[str], None] | None = None

        self._device = device
        self._process: subprocess.Popen | None = None
        self._writer: WavWriter | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stopping = threading.Event()
        self._stopped = False
        self._first_chunk = threading.Event()

        self._peak_level = 0.0
        self._written_peak_level = 0.0
        self._levels_seen = 0
        self._write_failures = 0
        self._reported_write_failure = False
        self._started_at = 0.0

    # MARK: - Lifecycle

    def start(self, path: Path) -> None:
        """Starts the recorder and begins writing WAV to `path` immediately."""
        if not shutil.which("parec") and not shutil.which("pw-record"):
            raise CaptureError("no PulseAudio/PipeWire recorder found (install pulseaudio-utils)")
        if not has_any_input():
            raise CaptureError("no input device", no_input_device=True)

        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None  # headless tests may drive the engine without a loop

        device = self._device or default_source()
        try:
            self._writer = WavWriter(path)
        except OSError as error:
            raise CaptureError(f"cannot open {path}: {error}") from error

        try:
            self._process = subprocess.Popen(
                self._command(device),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except OSError as error:
            self._writer.close()
            raise CaptureError(f"recorder failed to start: {error}") from error

        self._started_at = time.monotonic()
        self._thread = threading.Thread(target=self._pump, name="jot-capture", daemon=True)
        self._thread.start()

    def _command(self, device: str | None) -> list[str]:
        if shutil.which("parec"):
            command = [
                "parec",
                f"--rate={SAMPLE_RATE}",
                f"--channels={CHANNELS}",
                "--format=s16le",
                "--latency-msec=100",
                "--client-name=Jot",
            ]
            if device:
                command.append(f"--device={device}")
            return command
        command = [
            "pw-record",
            "--rate", str(SAMPLE_RATE),
            "--channels", str(CHANNELS),
            "--format", "s16",
            "--latency", "100ms",
        ]
        if device:
            command += ["--target", device]
        return [*command, "-"]

    async def stop(self) -> AudioCaptureResult:
        """Stops and finalizes the file, first draining the in-flight buffer so the
        tail of the last word is not discarded. Safe to call once."""
        if self._stopped:
            return self._result()
        self._stopped = True

        # Drain one buffer past the stop: the recorder only delivers whole ~100ms
        # chunks, and tearing down immediately threw away the tail of the last word.
        if self._process is not None and self._process.poll() is None:
            await asyncio.sleep(CHUNK_FRAMES / SAMPLE_RATE)

        self._stopping.set()
        process, self._process = self._process, None
        if process is not None:
            process.terminate()
            await asyncio.get_running_loop().run_in_executor(None, self._reap, process)

        thread, self._thread = self._thread, None
        if thread is not None:
            await asyncio.get_running_loop().run_in_executor(None, thread.join, 1.0)

        if self._writer is not None:
            self._writer.close()
        return self._result()

    def _reap(self, process: subprocess.Popen) -> None:
        try:
            process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=1.0)

    def _result(self) -> AudioCaptureResult:
        frames = self._writer.frames if self._writer is not None else 0
        return AudioCaptureResult(
            frames_written=frames,
            duration_seconds=frames / SAMPLE_RATE,
            gap_markers=[],
            peak_level=self._peak_level if self._levels_seen else 1.0,
            written_peak_level=self._written_peak_level if self._levels_seen else 1.0,
            # Nothing measured this session's loudness: the caller must assume
            # speech and upload rather than discard the words on a guess.
            peak_is_trustworthy=self._levels_seen > 0,
        )

    # MARK: - Reader thread

    def _pump(self) -> None:
        process = self._process
        writer = self._writer
        if process is None or writer is None or process.stdout is None:
            return
        while not self._stopping.is_set():
            try:
                chunk = process.stdout.read(CHUNK_BYTES)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            self._first_chunk.set()

            try:
                writer.write(chunk)
                self._write_failures = 0
            except OSError as error:
                self._write_failures += 1
                log.audio.error("WAV write failed (%d in a row): %s", self._write_failures, error)
                if self._write_failures >= WRITE_FAILURE_LIMIT and not self._reported_write_failure:
                    self._reported_write_failure = True
                    self._dispatch(self.on_write_failure)
                continue

            level = self._measure(chunk)
            self._levels_seen += 1
            self._peak_level = max(self._peak_level, level)
            self._written_peak_level = max(self._written_peak_level, level)
            self._dispatch(self.on_level, level)

        # Falling out of the loop without a stop request means the recorder died.
        if not self._stopping.is_set():
            self._report_death(process)

    @staticmethod
    def _measure(chunk: bytes) -> float:
        usable = len(chunk) - (len(chunk) % 2)
        if usable <= 0:
            return 0.0
        samples = np.frombuffer(chunk[:usable], dtype="<i2").astype(np.float32)
        if samples.size == 0:
            return 0.0
        rms = float(np.sqrt(np.mean(np.square(samples / FULL_SCALE))))
        return level_from_rms(rms)

    def _report_death(self, process: subprocess.Popen) -> None:
        detail = ""
        if process.stderr is not None:
            try:
                detail = process.stderr.read(400).decode("utf-8", "replace").strip()
            except (OSError, ValueError):
                detail = ""
        # The two failures a user can actually act on, named plainly. Anything else
        # is reported as a generic stop so the pill never claims a wrong cause.
        lowered = detail.lower()
        if "connection refused" in lowered or "connection failure" in lowered:
            message = "Lost the audio server"
        elif "no such entity" in lowered or "invalid" in lowered:
            message = "Microphone disappeared"
        else:
            message = "Recording stopped unexpectedly"
        log.audio.error("recorder exited: %s", detail or "no stderr")
        self._dispatch(self.on_engine_died, message)

    def _dispatch(self, callback: Callable | None, *args) -> None:
        """Hand a callback to the coordinator's loop. Callbacks fired from the
        reader thread must never touch coordinator state directly."""
        if callback is None:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            callback(*args)
            return
        loop.call_soon_threadsafe(callback, *args)


class WarmEnginePool:
    """Idle-time preparation so a key press pays as little as possible.

    Deliberately NOT a hot microphone: macOS Jot could pre-build a capture graph
    without opening the mic, and doing the Linux equivalent — holding a live
    `parec` open — would light the recording indicator and stream audio while the
    user is not dictating. That trade is not available to a tool whose pitch is
    privacy by architecture.

    What it does prepare is the device resolution, which is the part that actually
    blocks: `pactl info` costs 5-15ms and used to land between the key press and
    the first sample.
    """

    def __init__(self) -> None:
        self._device: str | None = None

    def prewarm(self) -> None:
        self._device = default_source()

    def refresh(self) -> None:
        """The default input moved — re-resolve so the next dictation is as fast as
        the last one."""
        self._device = default_source()

    def take(self) -> AudioCaptureEngine:
        return AudioCaptureEngine(device=self._device)
