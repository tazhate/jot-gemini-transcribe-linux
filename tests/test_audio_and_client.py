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

"""The level curve, the noise floor, the WAV writer, and the Gemini transport."""

from __future__ import annotations

import asyncio
import json
import math
import wave

import pytest

from jot.audio.wav import STREAMING_SIZE, WavWriter, repair_header
from jot.core import file_layout
from jot.core.audio_level import (
    FLOOR_DBFS,
    dbfs_from_level,
    level_from_rms,
    rms_from_level,
    saturation_dbfs,
)
from jot.core.noise_floor import MINIMUM_SAMPLES, NoiseFloorEstimator
from jot.core.services import DictationContext, TranscriptionError, TranscriptionErrorKind
from jot.storage.dictionary import DictionaryStore
from jot.storage.settings import SettingsStore
from jot.transcription import timeout_policy
from jot.transcription.gemini_client import (
    TranscriptionMode,
    error_message,
    extract_interaction_text,
    extract_text,
    map_interaction_status,
    retry_delay_seconds,
    transcription_config,
)
from jot.transcription.service import GeminiTranscriptionService

# MARK: - Level curve


def test_level_curve_matches_the_documented_thresholds():
    """The comments promise 0.06 is about -58 dBFS and 0.08 about -55. Every
    "did they speak?" decision is arithmetic on these."""
    assert dbfs_from_level(0.06) == pytest.approx(-58.4, abs=0.2)
    assert dbfs_from_level(0.08) == pytest.approx(-54.6, abs=0.2)


def test_level_curve_round_trips_below_saturation():
    for rms in (0.001, 0.01, 0.05):
        assert rms_from_level(level_from_rms(rms)) == pytest.approx(rms, rel=1e-6)


def test_level_curve_saturates_and_clamps():
    assert level_from_rms(1.0) == 1.0
    assert level_from_rms(0.5) == 1.0, "the curve saturates well below full scale"
    assert level_from_rms(0.0) == 0.0
    assert saturation_dbfs() == pytest.approx(20 * math.log10(1 / 11))


def test_digital_silence_has_a_finite_db_value():
    assert dbfs_from_level(0.0) == FLOOR_DBFS


# MARK: - Noise floor


def test_floor_needs_a_minimum_number_of_samples():
    estimator = NoiseFloorEstimator()
    for _ in range(MINIMUM_SAMPLES - 1):
        estimator.ingest(0.1)
    assert estimator.floor_db is None
    estimator.ingest(0.1)
    assert estimator.floor_db is not None


def test_floor_is_the_quiet_tenth_not_the_minimum():
    """One anomalous buffer must not define the room."""
    estimator = NoiseFloorEstimator()
    for _ in range(50):
        estimator.ingest(0.20)
    estimator.ingest(0.0001)  # a single dropout
    assert estimator.floor_db == pytest.approx(dbfs_from_level(0.20), abs=0.5)


def test_speech_starting_at_sample_zero_still_converges():
    """Prewarm means audio starts the instant the key goes down — which is exactly
    when a fast user is already talking."""
    estimator = NoiseFloorEstimator()
    for index in range(60):
        estimator.ingest(0.5 if index % 3 else 0.02)  # speech with gaps
    assert estimator.floor_db == pytest.approx(dbfs_from_level(0.02), abs=1.0)


def test_snr_is_peak_minus_floor():
    estimator = NoiseFloorEstimator()
    for _ in range(20):
        estimator.ingest(0.02)
    estimator.ingest(0.5)
    assert estimator.measured_snr == pytest.approx(
        dbfs_from_level(0.5) - dbfs_from_level(0.02), abs=0.5
    )


def test_estimator_window_is_bounded():
    estimator = NoiseFloorEstimator(capacity=10)
    for _ in range(1000):
        estimator.ingest(0.1)
    assert estimator.sample_count == 1000
    assert len(estimator._samples) == 10


# MARK: - WAV


def test_wav_writer_produces_a_readable_file():
    path = file_layout.data_root() / "sample.wav"
    writer = WavWriter(path)
    writer.write(b"\x00\x01" * 16_000)
    writer.close()
    with wave.open(str(path)) as handle:
        assert handle.getnchannels() == 1
        assert handle.getframerate() == 16_000
        assert handle.getnframes() == 16_000


def test_an_interrupted_wav_streams_to_eof_and_repairs():
    """A kill -9 mid-recording must leave a file every audio tool can still read,
    not one that reads as an empty recording."""
    path = file_layout.data_root() / "crashed.wav"
    writer = WavWriter(path)
    writer.write(b"\x00\x01" * 8_000)
    writer.flush()  # no close: this is the crash

    header = path.read_bytes()[:44]
    assert int.from_bytes(header[40:44], "little") == STREAMING_SIZE

    assert repair_header(path) is True
    with wave.open(str(path)) as handle:
        assert handle.getnframes() == 8_000


def test_repair_declines_a_file_too_short_to_hold_audio():
    path = file_layout.data_root() / "stub.wav"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"RIFF")
    assert repair_header(path) is False


def test_duration_estimate_matches_the_byte_rate():
    path = file_layout.data_root() / "measured.wav"
    writer = WavWriter(path)
    writer.write(b"\x00\x01" * 32_000)  # two seconds
    writer.close()
    assert file_layout.estimated_duration(path) == pytest.approx(2.0, abs=0.01)


# MARK: - Gemini transport


def test_transcription_config_omits_the_field_for_verbatim():
    """VERIFIED against the live API: verbatim is byte-identical to sending
    nothing, so the field is omitted entirely."""
    assert transcription_config(TranscriptionMode.VERBATIM, []) is None
    assert transcription_config(TranscriptionMode.VERBATIM, ["k8s"]) == {
        "custom_vocabulary": ["k8s"]
    }


def test_transcription_config_never_sends_language_codes():
    """Pinned deliberately: {"mode":"smart","language_codes":[...]} returns VERBATIM
    output with HTTP 200 and no error — smart mode is silently disabled and there
    is no runtime signal whatsoever."""
    config = transcription_config(TranscriptionMode.SMART, ["k8s"])
    assert config == {"mode": "smart", "custom_vocabulary": ["k8s"]}
    assert "language_codes" not in config


def test_generate_content_envelope_is_parsed():
    payload = json.dumps(
        {"candidates": [{"content": {"parts": [{"text": "Hello "}, {"text": "there."}]}}]}
    ).encode()
    assert extract_text(payload) == "Hello there."


def test_safety_blocks_are_typed_not_swallowed():
    blocked = json.dumps({"promptFeedback": {"blockReason": "SAFETY"}}).encode()
    with pytest.raises(TranscriptionError) as caught:
        extract_text(blocked)
    assert caught.value.kind is TranscriptionErrorKind.SAFETY_BLOCKED

    finish = json.dumps({"candidates": [{"finishReason": "SAFETY"}]}).encode()
    with pytest.raises(TranscriptionError):
        extract_text(finish)


def test_interactions_envelope_is_a_different_shape():
    payload = json.dumps(
        {
            "status": "completed",
            "steps": [
                {"type": "reasoning", "content": [{"type": "text", "text": "ignored"}]},
                {"type": "model_output", "content": [{"type": "text", "text": "Hello."}]},
            ],
        }
    ).encode()
    assert extract_interaction_text(payload) == "Hello."


def test_empty_interaction_text_is_returned_not_raised():
    """The coordinator classifies silence by audio energy; raising here would route
    a quiet dictation into the failure path instead."""
    payload = json.dumps(
        {"status": "completed", "steps": [{"type": "model_output", "content": []}]}
    ).encode()
    assert extract_interaction_text(payload) == ""


def test_unknown_interaction_status_stays_retryable():
    """Under never-lose-words, an unrecognised string means keep the row queued —
    not mark it permanently failed."""
    error = map_interaction_status("weird", {})
    assert error.kind is TranscriptionErrorKind.NETWORK


def test_interaction_safety_failure_is_detected_from_the_detail():
    error = map_interaction_status("failed", {"error": {"message": "blocked by safety"}})
    assert error.kind is TranscriptionErrorKind.SAFETY_BLOCKED


def test_error_message_handles_both_envelopes():
    """The two endpoints do NOT share an error envelope — casting straight to a
    dict loses the message on the array form."""
    assert error_message(b'{"error":{"message":"API key not valid"}}') == "API key not valid"
    assert error_message(b'[{"error":{"message":"nope"}}]') == "nope"
    assert error_message(b'{"code":404,"status":"NOT_FOUND"}') is None
    assert error_message(b"not json") is None


def test_retry_delay_is_read_from_the_header_or_the_body():
    assert retry_delay_seconds(b"", {"Retry-After": "3"}) == 3.0
    assert retry_delay_seconds(b'{"details":[{"retryDelay":"2.5s"}]}', {}) == 2.5
    assert retry_delay_seconds(b"{}", {}) is None


def test_deadline_scales_gently_with_audio_length():
    assert timeout_policy.overall_deadline(5) == pytest.approx(31.25)
    assert timeout_policy.overall_deadline(600) == pytest.approx(180)


# MARK: - Service pipeline


class FakeClient:
    def __init__(self, transcripts=None, cleanup_text="Cleaned.", errors=None) -> None:
        self.transcripts = list(transcripts or ["Raw transcript here."])
        self.cleanup_text = cleanup_text
        self.errors = list(errors or [])
        self.transcribe_calls: list[list[str]] = []
        self.cleanup_calls: list[str] = []

    async def transcribe_interaction(self, audio, mime_type, model, endpoint, mode,
                                     custom_vocabulary, deadline):
        self.transcribe_calls.append(list(custom_vocabulary))
        if self.errors:
            error = self.errors.pop(0)
            if error is not None:
                raise error
        return self.transcripts.pop(0) if self.transcripts else ""

    async def transcribe(self, audio, mime_type, model, endpoint, deadline,
                         custom_vocabulary=None):
        return await self.transcribe_interaction(
            audio, mime_type, model, endpoint, TranscriptionMode.VERBATIM,
            custom_vocabulary or [], deadline,
        )

    async def cleanup(self, prompt, model, endpoint, deadline):
        self.cleanup_calls.append(prompt)
        return self.cleanup_text


def _audio_file():
    path = file_layout.data_root() / "session" / "audio.wav"
    writer = WavWriter(path)
    writer.write(b"\x00\x01" * 16_000)
    writer.close()
    return path


def test_default_path_is_one_call_and_applies_dictionary_rules():
    DictionaryStore().add("Kubernetes", "cooper netties")
    client = FakeClient(transcripts=["we deploy on cooper netties"])
    service = GeminiTranscriptionService(client)
    result = asyncio.run(service.transcribe(_audio_file(), 2.0, DictationContext()))
    assert result.cleaned_transcript == "we deploy on Kubernetes"
    assert client.cleanup_calls == [], "the tone pass is opt-in"


def test_empty_transcript_gets_one_second_chance():
    client = FakeClient(transcripts=["", "Second time lucky."])
    service = GeminiTranscriptionService(client)
    result = asyncio.run(service.transcribe(_audio_file(), 2.0, DictationContext()))
    assert result.raw_transcript == "Second time lucky."
    assert len(client.transcribe_calls) == 2


def test_still_empty_raises_the_typed_error():
    client = FakeClient(transcripts=["", ""])
    service = GeminiTranscriptionService(client)
    with pytest.raises(TranscriptionError) as caught:
        asyncio.run(service.transcribe(_audio_file(), 2.0, DictationContext()))
    assert caught.value.kind is TranscriptionErrorKind.EMPTY_TRANSCRIPT


def test_transient_failures_get_one_silent_retry():
    client = FakeClient(
        transcripts=["Recovered."],
        errors=[TranscriptionError(TranscriptionErrorKind.NETWORK)],
    )
    service = GeminiTranscriptionService(client)
    result = asyncio.run(service.transcribe(_audio_file(), 2.0, DictationContext()))
    assert result.raw_transcript == "Recovered."


def test_auth_failures_are_not_retried():
    client = FakeClient(errors=[TranscriptionError(TranscriptionErrorKind.AUTH)])
    service = GeminiTranscriptionService(client)
    with pytest.raises(TranscriptionError):
        asyncio.run(service.transcribe(_audio_file(), 2.0, DictationContext()))
    assert len(client.transcribe_calls) == 1


def test_a_bad_dictionary_entry_fails_open():
    """One strange entry must never break a user's own dictation."""
    DictionaryStore().add("weird-entry")
    client = FakeClient(
        transcripts=["Sent without vocabulary."],
        errors=[TranscriptionError(TranscriptionErrorKind.BAD_REQUEST, "bad vocabulary")],
    )
    service = GeminiTranscriptionService(client)
    result = asyncio.run(service.transcribe(_audio_file(), 2.0, DictationContext()))
    assert result.raw_transcript == "Sent without vocabulary."
    assert client.transcribe_calls[0] != []
    assert client.transcribe_calls[1] == [], "the retry drops the vocabulary"


def test_tone_pass_runs_the_gate_and_falls_back_to_raw():
    settings = SettingsStore()
    settings.set_smart_cleanup_pass(True)
    client = FakeClient(
        transcripts=["what time is the standup"],
        cleanup_text="Sure! The standup is at 10am.",  # answering, not cleaning
    )
    service = GeminiTranscriptionService(client, settings)
    result = asyncio.run(service.transcribe(_audio_file(), 2.0, DictationContext()))
    assert result.cleaned_transcript == "what time is the standup"


def test_tone_pass_accepts_a_faithful_cleanup():
    settings = SettingsStore()
    settings.set_smart_cleanup_pass(True)
    client = FakeClient(
        transcripts=["um so lets meet at 2 actually 3"],
        cleanup_text="Let's meet at 3.",
    )
    service = GeminiTranscriptionService(client, settings)
    result = asyncio.run(service.transcribe(_audio_file(), 2.0, DictationContext()))
    assert result.cleaned_transcript == "Let's meet at 3."


def test_cleanup_failure_never_costs_the_dictation():
    settings = SettingsStore()
    settings.set_smart_cleanup_pass(True)

    class FailingCleanup(FakeClient):
        async def cleanup(self, prompt, model, endpoint, deadline):
            raise TranscriptionError(TranscriptionErrorKind.TIMEOUT)

    client = FailingCleanup(transcripts=["the raw words"])
    service = GeminiTranscriptionService(client, settings)
    result = asyncio.run(service.transcribe(_audio_file(), 2.0, DictationContext()))
    assert result.cleaned_transcript == "the raw words"


def test_three_gate_trips_auto_disable_the_tone_pass():
    from jot.core import events

    settings = SettingsStore()
    settings.set_smart_cleanup_pass(True)
    degraded = []
    events.subscribe(events.AUTO_DEGRADED, degraded.append)

    for _ in range(3):
        client = FakeClient(
            transcripts=["what time is the standup"],
            cleanup_text="Sure! The standup is at 10am.",
        )
        service = GeminiTranscriptionService(client, settings)
        asyncio.run(service.transcribe(_audio_file(), 2.0, DictationContext()))

    assert SettingsStore().smart_cleanup_pass_enabled is False
    assert degraded, "auto-degrade must never be silent"
