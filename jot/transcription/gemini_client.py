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

"""Low-level Gemini API client.

Uses non-streaming `generateContent`: the transcribe model delivers its entire
result in one lump anyway, so streaming buys nothing but parsing complexity.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, StrEnum

import httpx

from ..core import log
from ..core.services import TranscriptionError, TranscriptionErrorKind


class TranscriptionMode(StrEnum):
    """How the transcription model formats its output.

    VERIFIED against the live API: `verbatim` produces output byte-identical to
    sending no transcription_config at all, so it is the server default and we
    omit the field entirely for it.
    """

    #: Exactly what was said, punctuated.
    VERBATIM = "verbatim"
    #: The model removes fillers, collapses self-corrections ("at 1pm — actually,
    #: no, 2pm"), formats spoken lists and adds paragraph breaks.
    SMART = "smart"


class KeyCheckKind(Enum):
    VALID = "valid"
    #: The server answered, and the answer was no. Never advance on this.
    REJECTED = "rejected"
    #: We never got an answer. Not the key's fault — let them continue.
    UNREACHABLE = "unreachable"


@dataclass(frozen=True)
class KeyCheck:
    """Why a key check failed, because "false" is not enough to act on.

    Onboarding must let someone past a check it could not perform (a captive
    portal, a VPN coming up) while HARD-BLOCKING a key the server actively
    rejected. Collapsing both into False is what let a bad key through.
    """

    kind: KeyCheckKind
    detail: str | None = None

    @property
    def is_valid(self) -> bool:
        return self.kind is KeyCheckKind.VALID


class GeminiClient:
    def __init__(self, api_key: Callable[[], str | None]) -> None:
        self._api_key = api_key
        self._client: httpx.AsyncClient | None = None

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=5.0, read=600.0, write=600.0, pool=5.0),
                follow_redirects=False,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        # Header, never ?key= — query strings leak into logs and proxies.
        key = self._api_key()
        headers = {"Content-Type": "application/json"}
        if key:
            headers["x-goog-api-key"] = key
        return headers

    # MARK: - Calls

    async def transcribe(
        self,
        audio: bytes,
        mime_type: str,
        model: str,
        endpoint: str,
        deadline: float,
        custom_vocabulary: list[str] | None = None,
    ) -> str:
        """Audio-only request on the legacy `:generateContent` transport.

        The transcribe models ignore prompts, and audioTranscriptionConfig
        .wordTimestamp MUST be true or the transcript comes back empty. NB: `mode`
        is NOT available here — it parses but returns an empty text part on this
        endpoint, and the two are mutually exclusive (400 together).
        custom_vocabulary does work, so the Dictionary keeps biasing the recogniser
        even on the legacy transport.
        """
        audio_config: dict = {"wordTimestamp": True, "diarization": False}
        if custom_vocabulary:
            audio_config["customVocabulary"] = custom_vocabulary
        body = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "inline_data": {
                                "mime_type": mime_type,
                                "data": base64.b64encode(audio).decode("ascii"),
                            }
                        }
                    ],
                }
            ],
            "generationConfig": {
                "temperature": 0,
                "audioTranscriptionConfig": audio_config,
            },
        }
        data = await self._post(
            f"v1beta/models/{model}:generateContent", body, endpoint, deadline, model
        )
        return extract_text(data)

    async def transcribe_interaction(
        self,
        audio: bytes,
        mime_type: str,
        model: str,
        endpoint: str,
        mode: TranscriptionMode,
        custom_vocabulary: list[str],
        deadline: float,
    ) -> str:
        """Audio transcription via `POST {endpoint}/v1beta/interactions`.

        A DIFFERENT surface from `:generateContent`, with a different response
        envelope (steps/content/text, not candidates/content/parts) and the model
        named in the BODY rather than the URL path. It is the only place
        `mode: "smart"` works.
        """
        body: dict = {
            "model": model,
            "input": [
                {
                    "type": "audio",
                    "mime_type": mime_type,
                    "data": base64.b64encode(audio).decode("ascii"),
                }
            ],
        }
        config = transcription_config(mode, custom_vocabulary)
        if config is not None:
            body["generation_config"] = {"transcription_config": config}
        data = await self._post(
            "v1beta/interactions", body, endpoint, deadline, model, model_is_in_path=False
        )
        return extract_interaction_text(data)

    async def cleanup(self, prompt: str, model: str, endpoint: str, deadline: float) -> str:
        """Text-only cleanup call (flash-lite class, thinking minimized).

        The thinking knob differs by model generation (probed live):
          - gemini-2.x: thinkingConfig.thinkingBudget: 0
          - gemini-3.x+: thinkingConfig.thinkingLevel: "low" (thinkingBudget -> 400;
            bare/top-level thinkingLevel -> 400; "low" measured faster and more
            consistent than "minimal" on our eval set)
        """
        thinking = {"thinkingBudget": 0} if model.startswith("gemini-2") else {"thinkingLevel": "low"}
        body = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0, "thinkingConfig": thinking},
        }
        data = await self._post(
            f"v1beta/models/{model}:generateContent", body, endpoint, deadline, model
        )
        return extract_text(data)

    async def validate_key(self, endpoint: str) -> KeyCheck:
        """Cheap key validation for onboarding/Settings."""
        try:
            client = await self._http()
            response = await client.get(
                f"{endpoint.rstrip('/')}/v1beta/models",
                params={"pageSize": "1"},
                headers=self._headers(),
                timeout=10.0,
            )
        except httpx.HTTPError:
            return KeyCheck(KeyCheckKind.UNREACHABLE)

        if response.status_code == 200:
            return KeyCheck(KeyCheckKind.VALID)
        if response.status_code in (400, 401, 403):
            # A bad key returns 400 with API_KEY_INVALID on this API, not 401 —
            # measured. Treating only 401 as rejection would call it unreachable.
            return KeyCheck(KeyCheckKind.REJECTED, error_message(response.content))
        if 500 <= response.status_code < 600:
            return KeyCheck(KeyCheckKind.UNREACHABLE)
        return KeyCheck(KeyCheckKind.REJECTED, error_message(response.content))

    async def resolve_available_model(self, candidates: list[str], endpoint: str) -> str | None:
        """First model in `candidates` this key can actually reach, or None.
        Onboarding runs this so "your key works" means the whole pipeline works,
        not just that the key authenticates."""
        client = await self._http()
        for model in candidates:
            try:
                response = await client.get(
                    f"{endpoint.rstrip('/')}/v1beta/models/{model}",
                    headers=self._headers(),
                    timeout=8.0,
                )
            except httpx.HTTPError:
                continue
            if response.status_code == 200:
                return model
        return None

    # MARK: - Core

    async def _post(
        self,
        path: str,
        body: dict,
        endpoint: str,
        deadline: float,
        model_label: str,
        model_is_in_path: bool = True,
        is_retry_after_429: bool = False,
    ) -> bytes:
        """Shared transport for EVERY Gemini call: auth, the true wall-clock
        deadline, and the HTTP status -> TranscriptionError mapping.

        That mapping must never fork per-endpoint — RetryQueue branches on
        RATE_LIMITED_DAILY vs RATE_LIMITED_TRANSIENT to decide between "keep this
        row queued forever" and "mark it failed", so two copies would drift into a
        data-loss bug.

        `model_is_in_path` is False when the model is named in the BODY
        (interactions). A 403/404 there is about the ENDPOINT, not the model, so
        reporting "your key can't use this model" would send the user to the wrong
        fix — especially since onboarding's preflight GETs the model resource and
        passes for exactly that user.
        """
        url = f"{endpoint.rstrip('/')}/{path}"
        try:
            client = await self._http()
            # httpx timeouts are per-phase; enforce the true overall deadline here.
            response = await asyncio.wait_for(
                client.post(url, content=json.dumps(body), headers=self._headers()),
                timeout=deadline,
            )
        except TimeoutError:
            raise TranscriptionError(TranscriptionErrorKind.TIMEOUT) from None
        except httpx.ConnectError as error:
            raise TranscriptionError(TranscriptionErrorKind.OFFLINE, str(error)) from error
        except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.WriteTimeout) as error:
            raise TranscriptionError(TranscriptionErrorKind.TIMEOUT) from error
        except httpx.HTTPError as error:
            raise TranscriptionError(TranscriptionErrorKind.NETWORK, str(error)) from error

        status = response.status_code
        if status == 200:
            return response.content
        if status == 401:
            raise TranscriptionError(TranscriptionErrorKind.AUTH)
        if status in (403, 404):
            # The key authenticated but this model is not available to it — gated,
            # renamed, or unknown. "Fix your key" would misdirect — name the model.
            message = error_message(response.content)
            log.transcription.error("GeminiClient: %d on %s (%s)", status, path, model_label)
            if not model_is_in_path:
                # The transcription endpoint itself is unreachable for this key.
                # Retryable, and the copy points at the Advanced escape hatch rather
                # than at a model the key demonstrably can reach.
                raise TranscriptionError(
                    TranscriptionErrorKind.NETWORK, f"interactions_unavailable_{status}"
                )
            raise TranscriptionError(
                TranscriptionErrorKind.MODEL_UNAVAILABLE, message, model=model_label
            )
        if status == 429:
            # F5: per-minute throttles carry a short retryDelay — honor it once.
            delay = retry_delay_seconds(response.content, response.headers)
            if not is_retry_after_429 and delay is not None and delay <= 8:
                log.transcription.info("GeminiClient: 429 with retryDelay %.1fs — waiting once",
                                       delay)
                await asyncio.sleep(delay)
                return await self._post(
                    path, body, endpoint, deadline, model_label,
                    model_is_in_path=model_is_in_path, is_retry_after_429=True,
                )
            # Only a real daily/hard quota is terminal; a per-minute throttle (or an
            # unparseable body) clears on its own and stays retryable.
            text = response.content.decode("utf-8", "replace")
            if re.search(r'"quotaId"\s*:\s*"[^"]*PerDay[^"]*"', text):
                raise TranscriptionError(TranscriptionErrorKind.RATE_LIMITED_DAILY)
            raise TranscriptionError(TranscriptionErrorKind.RATE_LIMITED_TRANSIENT)
        if status == 400:
            # Permanent: malformed request — retrying is pointless.
            message = error_message(response.content) or f"http_{status}"
            log.transcription.error("GeminiClient: 400")
            raise TranscriptionError(TranscriptionErrorKind.BAD_REQUEST, message)
        if 500 <= status < 600:
            raise TranscriptionError(TranscriptionErrorKind.NETWORK, f"http_{status}")
        message = error_message(response.content) or f"http_{status}"
        log.transcription.error("GeminiClient: %d", status)
        raise TranscriptionError(TranscriptionErrorKind.NETWORK, message)


# MARK: - Request/response plumbing (pure, tested)


def transcription_config(mode: TranscriptionMode, custom_vocabulary: list[str]) -> dict | None:
    """The ONLY place a transcription_config is constructed.

    NEVER add `language_codes` here. VERIFIED against the live API: sending
    {"mode":"smart","language_codes":["en-US"]} returns VERBATIM output with HTTP
    200 and no error — smart mode is silently disabled and there is no runtime
    signal whatsoever. (The published example pairs them, which is how this would
    have shipped.) `custom_vocabulary` is safe to combine. The test suite pins
    this; a comment alone cannot defend it.
    """
    if mode is TranscriptionMode.VERBATIM:
        # Server default. Omitting the field is byte-identical to sending it.
        return {"custom_vocabulary": custom_vocabulary} if custom_vocabulary else None
    config: dict = {"mode": "smart"}
    if custom_vocabulary:
        config["custom_vocabulary"] = custom_vocabulary
    return config


def extract_text(data: bytes) -> str:
    try:
        payload = json.loads(data)
    except ValueError:
        raise TranscriptionError(TranscriptionErrorKind.NETWORK, "unparseable_response") from None
    if not isinstance(payload, dict):
        raise TranscriptionError(TranscriptionErrorKind.NETWORK, "unparseable_response")
    feedback = payload.get("promptFeedback")
    if isinstance(feedback, dict) and feedback.get("blockReason") is not None:
        raise TranscriptionError(TranscriptionErrorKind.SAFETY_BLOCKED)
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise TranscriptionError(TranscriptionErrorKind.NETWORK, "no_candidates")
    first = candidates[0]
    if first.get("finishReason") == "SAFETY":
        raise TranscriptionError(TranscriptionErrorKind.SAFETY_BLOCKED)
    parts = (first.get("content") or {}).get("parts") or []
    return "".join(part.get("text", "") for part in parts if isinstance(part, dict))


def extract_interaction_text(data: bytes) -> str:
    """interactions envelope: {"id","status","steps":[{"type","content":[{"type","text"}]}],"usage"}

    Empty text is returned as "" rather than thrown, exactly as extract_text does —
    the service owns the empty-transcript retry and the coordinator classifies
    silence by audio energy. Throwing here would route a quiet dictation into the
    failure path instead.
    """
    try:
        payload = json.loads(data)
    except ValueError:
        raise TranscriptionError(TranscriptionErrorKind.NETWORK, "unparseable_response") from None
    if not isinstance(payload, dict):
        raise TranscriptionError(TranscriptionErrorKind.NETWORK, "unparseable_response")
    status = payload.get("status", "missing")
    if status != "completed":
        raise map_interaction_status(status, payload)
    steps = payload.get("steps")
    if not isinstance(steps, list):
        raise TranscriptionError(TranscriptionErrorKind.NETWORK, "no_steps")
    out: list[str] = []
    for step in steps:
        if not isinstance(step, dict) or step.get("type") != "model_output":
            continue
        for item in step.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                out.append(item.get("text", ""))
    return "".join(out)


def map_interaction_status(status: str, payload: dict) -> TranscriptionError:
    """HTTP 200 with a non-"completed" status. Unknown statuses map to NETWORK
    (RETRYABLE) rather than BAD_REQUEST (terminal) on purpose: under
    never-lose-words the safe direction on an unrecognised string is keeping the
    row queued and recoverable, not marking it permanently failed."""
    detail = ((payload.get("error") or {}).get("message") or "") if isinstance(payload.get("error"), dict) else ""
    if status in ("failed", "error"):
        lowered = detail.lower()
        if "safety" in lowered or "blocked" in lowered:
            return TranscriptionError(TranscriptionErrorKind.SAFETY_BLOCKED)
        log.transcription.error("interactions failed")
        return TranscriptionError(TranscriptionErrorKind.NETWORK, "interaction_failed")
    log.transcription.error("interactions unexpected status %s", status)
    return TranscriptionError(TranscriptionErrorKind.NETWORK, f"interaction_status_{status}")


def retry_delay_seconds(data: bytes, headers) -> float | None:
    """Extracts a short retry hint from a 429: the Retry-After header or the
    google.rpc.RetryInfo "retryDelay": "2s" detail in the error body."""
    header = headers.get("Retry-After") if headers is not None else None
    if header:
        try:
            return float(header)
        except ValueError:
            pass
    match = re.search(r'"retryDelay"\s*:\s*"([0-9.]+)s"', data.decode("utf-8", "replace"))
    if match:
        try:
            return float(match.group(1))
        except ValueError:
            return None
    return None


def error_message(data: bytes) -> str | None:
    """The two endpoints do NOT share an error envelope, measured:
        :generateContent  bad key    -> {"error":{...}}
        /v1beta/interactions          -> [{"error":{...}}]   (array-wrapped)
        :generateContent  bad model  -> {"code":404,"status":"NOT_FOUND"}
        /v1beta/interactions          -> {"code":"not_found"} (String code, no status)
    Casting straight to a dict loses the message on the array form and the user
    gets a bare "http_400" instead of "API key not valid".
    """
    try:
        root = json.loads(data)
    except ValueError:
        return None
    if isinstance(root, list):
        root = root[0] if root else None
    if not isinstance(root, dict):
        return None
    error = root.get("error")
    if not isinstance(error, dict):
        return None
    message = error.get("message")
    return message if isinstance(message, str) else None
