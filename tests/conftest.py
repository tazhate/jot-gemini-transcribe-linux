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

"""Shared fixtures and fakes.

Every test that touches disk goes through the `sandbox` fixture. The macOS suite
learned this the hard way: it once wrote failed-session folders straight into the
developer's real History.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path

import pytest

from jot.core import events, file_layout
from jot.core.services import (
    AudioCaptureResult,
    DictationContext,
    InsertionOutcome,
    TranscriptionError,
    TranscriptionErrorKind,
    TranscriptionResult,
)


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    """Point every path at a temp directory, for every test."""
    file_layout.set_override_root(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    events.reset_for_testing()
    yield tmp_path
    file_layout.set_override_root(None)
    events.reset_for_testing()


class FakeCapture:
    """A microphone that records exactly what the test tells it to."""

    def __init__(
        self,
        frames: int = 16_000,
        duration: float = 1.0,
        peak: float = 0.5,
        fail_on_start: Exception | None = None,
        trustworthy: bool = True,
    ) -> None:
        self.on_level = None
        self.on_device_change = None
        self.on_write_failure = None
        self.on_engine_died = None
        self.frames = frames
        self.duration = duration
        self.peak = peak
        self.trustworthy = trustworthy
        self._fail_on_start = fail_on_start
        self.started = False
        self.stopped = False
        self.path: Path | None = None

    def start(self, path: Path) -> None:
        if self._fail_on_start is not None:
            raise self._fail_on_start
        self.started = True
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\x00" * 64)

    async def stop(self) -> AudioCaptureResult:
        self.stopped = True
        return AudioCaptureResult(
            frames_written=self.frames,
            duration_seconds=self.duration,
            peak_level=self.peak,
            written_peak_level=self.peak,
            peak_is_trustworthy=self.trustworthy,
        )

    def emit_level(self, level: float) -> None:
        if self.on_level:
            self.on_level(level)


class FakeTranscription:
    def __init__(self, text: str = "Hello there.", error: Exception | None = None) -> None:
        self.text = text
        self.error = error
        self.calls: list[tuple[Path, float, DictationContext]] = []

    async def transcribe(self, audio_path, duration_seconds, context):
        self.calls.append((audio_path, duration_seconds, context))
        if self.error is not None:
            raise self.error
        return TranscriptionResult(
            raw_transcript=self.text, cleaned_transcript=self.text, model_id="fake"
        )


class FakeInsertion:
    def __init__(self, outcome: InsertionOutcome = InsertionOutcome.INSERTED) -> None:
        self.outcome = outcome
        self.inserted: list[str] = []

    async def insert(self, text: str, context: DictationContext) -> InsertionOutcome:
        self.inserted.append(text)
        return self.outcome


@pytest.fixture
def capture() -> FakeCapture:
    return FakeCapture()


@pytest.fixture
def transcription() -> FakeTranscription:
    return FakeTranscription()


@pytest.fixture
def insertion() -> FakeInsertion:
    return FakeInsertion()


@pytest.fixture
def make_coordinator(capture, transcription, insertion):
    """A coordinator wired to fakes, with an injectable clock."""
    from jot.core.coordinator import DictationCoordinator

    clock = {"now": dt.datetime(2026, 8, 27, 12, 0, 0)}

    def advance(seconds: float) -> None:
        clock["now"] += dt.timedelta(seconds=seconds)

    def build(**overrides):
        coordinator = DictationCoordinator(
            audio_factory=overrides.pop("audio_factory", lambda: capture),
            transcription=overrides.pop("transcription", transcription),
            insertion=overrides.pop("insertion", insertion),
            now=lambda: clock["now"],
            **overrides,
        )
        return coordinator

    build.advance = advance  # type: ignore[attr-defined]
    build.clock = clock  # type: ignore[attr-defined]
    return build


async def settle(times: int = 6) -> None:
    """Let the coordinator's chained tasks run to completion."""
    for _ in range(times):
        await asyncio.sleep(0)


def offline_error() -> TranscriptionError:
    return TranscriptionError(TranscriptionErrorKind.OFFLINE)


def empty_error() -> TranscriptionError:
    return TranscriptionError(TranscriptionErrorKind.EMPTY_TRANSCRIPT)
