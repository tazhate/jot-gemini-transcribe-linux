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

"""The transcription pipeline.

  WAV -> FLAC -> interactions (mode: smart, custom_vocabulary)
      -> [optional] flash-lite cleanup for per-app tone -> validation gate
      -> ReplacementEngine -> inserted text.

The model does filler removal, self-correction collapse and list formatting
itself, so the default path is ONE call. The cleanup pass survives as an opt-in
because it is the only thing that carries per-app tone.

Rules: one silent retry on transient transcribe failures; cleanup has a hard
deadline and NEVER blocks a good transcript; every failure is a typed
TranscriptionError mapping to the failure matrix.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

from ..audio import flac
from ..core import events, log
from ..core.services import (
    DictationContext,
    TranscriptionError,
    TranscriptionErrorKind,
    TranscriptionResult,
)
from ..storage.dictionary import DictionaryStore
from ..storage.settings import SettingsStore
from . import prompt as prompt_module
from . import replacement, timeout_policy, validation_gate
from .gemini_client import GeminiClient, TranscriptionMode

#: Cleanup budget: probe median 0.3s; a hard cap so the raw fallback keeps us fast.
CLEANUP_DEADLINE = 1.5


class _Suppression:
    """Vocabulary is suppressed once it has PROVABLY broken a request.

    Keyed on the vocabulary itself rather than a bare flag: editing the Dictionary
    changes the key and we try again, so one bad entry cannot disable the feature
    until relaunch with nothing telling the user why.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._blocked: int | None = None

    def is_blocked(self, vocabulary: list[str]) -> bool:
        with self._lock:
            return self._blocked is not None and self._blocked == hash(tuple(vocabulary))

    def block(self, vocabulary: list[str]) -> None:
        with self._lock:
            self._blocked = hash(tuple(vocabulary))


_vocabulary_suppressed = _Suppression()


class GeminiTranscriptionService:
    def __init__(
        self,
        client: GeminiClient,
        settings: SettingsStore | None = None,
        dictionary: DictionaryStore | None = None,
    ) -> None:
        self._client = client
        self._settings = settings or SettingsStore()
        self._dictionary = dictionary or DictionaryStore()

    async def transcribe(
        self, audio_path: Path, duration_seconds: float, context: DictationContext
    ) -> TranscriptionResult:
        config = self._settings.gemini_config
        encoded = await asyncio.to_thread(
            flac.encode, audio_path, audio_path.with_name("audio.flac")
        )
        log.transcription.info(
            "%s %d bytes in %dms", encoded.mime_type, encoded.byte_count,
            int(encoded.encode_seconds * 1000),
        )
        audio_bytes = await asyncio.to_thread(encoded.path.read_bytes)
        # The FLAC is derived data (re-encoded from the WAV on any retry) — once
        # it's in memory the file is pure duplication. Storage policy: the WAV is
        # the only audio artifact that persists.
        if encoded.is_derived:
            encoded.path.unlink(missing_ok=True)

        policy = self._settings.formatting_policy
        # Read once per dictation: a toggle flipped mid-flight must not change the
        # rules this transcript is being produced under.
        vocabulary = self._vocabulary_if_enabled()
        deadline = timeout_policy.overall_deadline(duration_seconds)

        raw = await self._transcribe_with_retry(
            audio_bytes, encoded.mime_type, config, policy, vocabulary, deadline
        )
        trimmed = raw.strip()
        if not trimmed and duration_seconds >= 0.6:
            # F9a second chance: an empty result on real audio is sometimes model
            # nondeterminism — one re-send before surfacing anything. NB: goes
            # through the same policy-aware call as the primary path; sending this
            # one down the old endpoint would leave a rare branch silently on a
            # different pipeline.
            log.transcription.info("empty transcript on %.1fs audio — one re-send", duration_seconds)
            try:
                raw = await self._send_transcribe(
                    audio_bytes, encoded.mime_type, config, policy, vocabulary, deadline
                )
            except TranscriptionError:
                raw = ""
            trimmed = raw.strip()
        if not trimmed:
            # The coordinator classifies silence vs dropped-transcript by energy.
            raise TranscriptionError(TranscriptionErrorKind.EMPTY_TRANSCRIPT)

        if not policy.cleanup_pass:
            # Dictionary rules are a HARD guarantee — they apply on every path. The
            # gate is deliberately NOT run here: with no second model there is no
            # independent reference, and validate(raw=X, cleaned=X) passes
            # trivially, so running it would be theatre rather than safety.
            text = replacement.apply(self._dictionary.replacement_rules(), trimmed)
            return TranscriptionResult(
                raw_transcript=trimmed,
                cleaned_transcript=text,
                model_id=f"{config.transcribe_model}/{policy.mode}",
            )

        cleaned = await self._cleanup_or_fallback(trimmed, context, config)
        return TranscriptionResult(
            raw_transcript=trimmed,
            cleaned_transcript=cleaned,
            model_id=f"{config.transcribe_model}/{policy.mode}+{config.cleanup_model}",
        )

    # MARK: - Stages

    def _vocabulary_if_enabled(self) -> list[str]:
        vocabulary = self._dictionary.sanitized_vocabulary()
        return [] if _vocabulary_suppressed.is_blocked(vocabulary) else vocabulary

    async def _send_transcribe(
        self, audio: bytes, mime_type: str, config, policy, vocabulary: list[str], deadline: float
    ) -> str:
        """The ONE place a transcription request is sent. Every caller — primary,
        silent retry, and the empty-transcript second chance — goes through here."""

        async def send(terms: list[str]) -> str:
            # The transport decision lives in ONE place so the fail-open retry
            # below cannot silently switch endpoints half way through a recovery.
            if self._settings.uses_legacy_transcribe_endpoint:
                # Verbatim only — `mode` returns an empty transcript on this
                # endpoint. The tone pass, if enabled, still runs on top.
                return await self._client.transcribe(
                    audio=audio, mime_type=mime_type, model=config.transcribe_model,
                    endpoint=config.endpoint, deadline=deadline, custom_vocabulary=terms,
                )
            return await self._client.transcribe_interaction(
                audio=audio, mime_type=mime_type, model=config.transcribe_model,
                endpoint=config.endpoint, mode=TranscriptionMode(policy.mode),
                custom_vocabulary=terms, deadline=deadline,
            )

        try:
            return await send(vocabulary)
        except TranscriptionError as error:
            if error.kind is not TranscriptionErrorKind.BAD_REQUEST or not vocabulary:
                raise
            # Fail open. BAD_REQUEST is deliberately terminal everywhere else, but
            # one strange dictionary entry must never be able to break a user's own
            # dictation. Covers BOTH transports — the legacy endpoint carries
            # vocabulary too.
            log.transcription.error("transcribe rejected with vocabulary — retrying without it")
            text = await send([])
            # Only latch once the vocabulary-free retry SUCCEEDS. If it also fails,
            # the vocabulary was innocent — and a bad API key returns 400 here, not
            # 401, so latching eagerly would disable the Dictionary for the rest of
            # the launch over an auth problem.
            _vocabulary_suppressed.block(vocabulary)
            return text

    async def _transcribe_with_retry(
        self, audio: bytes, mime_type: str, config, policy, vocabulary: list[str], deadline: float
    ) -> str:
        try:
            return await self._send_transcribe(
                audio, mime_type, config, policy, vocabulary, deadline
            )
        except TranscriptionError as error:
            if error.kind not in (TranscriptionErrorKind.NETWORK, TranscriptionErrorKind.TIMEOUT):
                raise
            # One silent retry for transient classes (audio is safe on disk).
            log.transcription.info("transcribe retrying after %r", error)
            await asyncio.sleep(0.5)
            return await self._send_transcribe(
                audio, mime_type, config, policy, vocabulary, deadline
            )

    async def _cleanup_or_fallback(self, raw: str, context: DictationContext, config) -> str:
        tone = prompt_module.tone_category(context.target_app_id)
        rules = self._dictionary.replacement_rules()
        text = prompt_module.cleanup_prompt(
            raw=raw,
            tone=tone,
            vocabulary=self._dictionary.sanitized_vocabulary(),
            spellings=self._dictionary.spellings(),
        )
        try:
            response = await self._client.cleanup(
                prompt=text, model=config.cleanup_model,
                endpoint=config.endpoint, deadline=CLEANUP_DEADLINE,
            )
        except Exception as error:  # noqa: BLE001 — a cleanup failure never costs the dictation
            # Deadline miss / network hiccup on cleanup never costs the dictation —
            # and the dictionary guarantee still holds.
            log.transcription.info("cleanup unavailable (%r) — inserting raw", error)
            return replacement.apply(rules, raw)

        cleaned = validation_gate.strip_artifacts(response)
        verdict = validation_gate.validate(raw=raw, cleaned=cleaned)
        if not verdict.accepted:
            trips = self._settings.record_gate_trip()
            log.transcription.warning(
                "cleanup gate REJECTED (%s, trip #%d in 24h) — inserting raw",
                verdict.reason, trips,
            )
            self._auto_degrade_if_needed(trips)
            return replacement.apply(rules, raw)
        # The dictionary's hard guarantee: explicit wrong->right rules always win.
        return replacement.apply(rules, cleaned)

    def _auto_degrade_if_needed(self, trips: int) -> None:
        """F11 auto-degrade: three gate trips in 24h means cleanup can't be trusted
        right now — switch to exact transcription until re-enabled."""
        if trips < 3 or not self._settings.smart_cleanup_pass_enabled:
            return
        self._settings.set_smart_cleanup_pass(False)
        events.post(events.AUTO_DEGRADED)
        log.transcription.warning(
            "cleanup unreliable (3 gate trips in 24h) — tone pass auto-disabled; "
            "smart transcription unaffected"
        )
