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

"""Settings, stored as one JSON file under XDG config.

macOS Jot used UserDefaults. The Linux equivalent that keeps the file editable by
hand — and greppable when a user reports something odd — is plain JSON, written
atomically and re-read on every access so an external edit takes effect without a
restart.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from ..core import events, file_layout, log
from ..core.hotkey_key import HotkeyKey

#: PRODUCT DECISION, not a tunable default: Jot ships on gemini-3.5-transcribe.
#: Do not swap it, and do not add automatic substitution — no other model is this
#: product. A user can still pin something else in Settings -> Advanced.
DEFAULT_TRANSCRIBE_MODEL = "gemini-3.5-transcribe"
DEFAULT_CLEANUP_MODEL = "gemini-3.5-flash-lite"
DEFAULT_ENDPOINT = "https://generativelanguage.googleapis.com"


@dataclass
class GeminiConfig:
    """Endpoint + model configuration, overridable in Settings (preview models get
    renamed; never hard-fail on a model name)."""

    endpoint: str = DEFAULT_ENDPOINT
    transcribe_model: str = DEFAULT_TRANSCRIBE_MODEL
    cleanup_model: str = DEFAULT_CLEANUP_MODEL


@dataclass(frozen=True)
class FormattingPolicy:
    """How a dictation gets formatted. Two independent flags rather than a
    three-valued enum, because all four combinations are meaningful — in
    particular (native_smart=False, cleanup_pass=True) is the exact pipeline Jot
    shipped before native smart existed, and that is the configuration you want
    reachable if smart mode ever regresses server-side."""

    native_smart: bool
    cleanup_pass: bool

    @property
    def mode(self) -> str:
        return "smart" if self.native_smart else "verbatim"

    @property
    def runs_validation_gate(self) -> bool:
        """The gate only has a real reference to compare against when a second
        model actually rewrote the text."""
        return self.cleanup_pass


def usable_endpoint(raw: str | None) -> str | None:
    """Single source of truth for endpoint-override validity — the Settings UI
    warning and the effective config MUST use the same predicate, or one of them
    lies about which endpoint is in use."""
    if not raw or not raw.strip():
        return None
    parsed = urlparse(raw.strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return raw.strip().rstrip("/")


class SettingsStore:
    """Every read hits the file. Cheap (a few hundred bytes) and it means an
    external edit — or another Jot window — is never stale."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path or (file_layout.config_root() / "settings.json")

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _set(self, key: str, value) -> None:
        data = self._load()
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
        self._write(data)
        events.post(events.SETTING_CHANGED, key)

    def _write(self, data: dict) -> None:
        path = self.path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".settings-", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except OSError as error:
            log.session.error("settings write failed: %s", error)

    # MARK: - Onboarding

    @property
    def has_completed_onboarding(self) -> bool:
        """True once the user finished onboarding — a deliberate "I'll add it
        later" must not re-trap them in the wizard every launch."""
        return bool(self._load().get("hasCompletedOnboarding", False))

    def set_has_completed_onboarding(self, done: bool) -> None:
        self._set("hasCompletedOnboarding", done)

    # MARK: - Gemini

    @property
    def gemini_config(self) -> GeminiConfig:
        data = self._load()
        config = GeminiConfig()
        endpoint = usable_endpoint(data.get("endpointOverride"))
        if endpoint:
            config.endpoint = endpoint
        if data.get("transcribeModelOverride"):
            config.transcribe_model = data["transcribeModelOverride"]
        if data.get("cleanupModelOverride"):
            config.cleanup_model = data["cleanupModelOverride"]
        return config

    @property
    def endpoint_override(self) -> str | None:
        return self._load().get("endpointOverride")

    @property
    def transcribe_model_override(self) -> str | None:
        return self._load().get("transcribeModelOverride")

    @property
    def cleanup_model_override(self) -> str | None:
        return self._load().get("cleanupModelOverride")

    def set_endpoint_override(self, raw: str | None) -> None:
        self._set("endpointOverride", raw or None)

    def set_transcribe_model_override(self, raw: str | None) -> None:
        self._set("transcribeModelOverride", raw or None)

    def set_cleanup_model_override(self, raw: str | None) -> None:
        self._set("cleanupModelOverride", raw or None)

    # MARK: - Hotkey

    @property
    def hotkey_key(self) -> HotkeyKey:
        return HotkeyKey.parse(self._load().get("hotkeyKey"))

    def set_hotkey_key(self, key: HotkeyKey) -> None:
        self._set("hotkeyKey", key.value)

    @property
    def double_tap_lock_enabled(self) -> bool:
        """Double-tap the dictation key to lock hands-free. OFF by default: firm
        taps routinely exceed the hold threshold, misreading tap-tap as
        hold->finalize. The timing-free gesture is Space-while-holding."""
        return bool(self._load().get("doubleTapLock", False))

    def set_double_tap_lock(self, enabled: bool) -> None:
        self._set("doubleTapLock", enabled)

    # MARK: - Presentation

    @property
    def show_idle_indicator(self) -> bool:
        """Show the resting dot at the bottom of the screen when idle. Off = the
        pill only appears while dictating."""
        return bool(self._load().get("showIdleIndicator", True))

    def set_show_idle_indicator(self, show: bool) -> None:
        self._set("showIdleIndicator", show)

    @property
    def sounds_enabled(self) -> bool:
        return bool(self._load().get("soundsEnabled", True))

    def set_sounds_enabled(self, enabled: bool) -> None:
        self._set("soundsEnabled", enabled)

    @property
    def input_device(self) -> str | None:
        """Pinned capture source, or None to follow the system default."""
        return self._load().get("inputDevice")

    def set_input_device(self, name: str | None) -> None:
        self._set("inputDevice", name)

    # MARK: - Formatting policy

    @property
    def formatting_policy(self) -> FormattingPolicy:
        data = self._load()
        return FormattingPolicy(
            native_smart=bool(data.get("smartTranscription", True)),
            cleanup_pass=bool(data.get("smartCleanupPass", False)),
        )

    @property
    def smart_transcription_enabled(self) -> bool:
        """Native `mode: "smart"` — the default transcription path."""
        return bool(self._load().get("smartTranscription", True))

    def set_smart_transcription(self, enabled: bool) -> None:
        self._set("smartTranscription", enabled)

    @property
    def smart_cleanup_pass_enabled(self) -> bool:
        """The opt-in second pass through the cleanup model — this is what carries
        per-app tone. Off by default: it costs a round trip and sends the
        transcript text a second time."""
        return bool(self._load().get("smartCleanupPass", False))

    def set_smart_cleanup_pass(self, enabled: bool) -> None:
        data = self._load()
        if enabled:
            # A deliberate re-enable is a clean slate, or one stale trip inside the
            # old 24h window instantly re-degrades it.
            data.pop("gateTrips", None)
        data["smartCleanupPass"] = enabled
        self._write(data)
        events.post(events.SETTING_CHANGED, "smartCleanupPass")

    @property
    def uses_legacy_transcribe_endpoint(self) -> bool:
        """Escape hatch back to the pre-native-smart transport. For the cost of one
        settings row, a server-side regression in smart mode becomes something a
        user can switch off rather than something that needs a hotfix release.
        Smart formatting is unavailable on the legacy endpoint (`mode` returns an
        empty transcript there), so this necessarily means verbatim + the optional
        tone pass."""
        return bool(self._load().get("legacyTranscribeEndpoint", False))

    def set_legacy_transcribe_endpoint(self, enabled: bool) -> None:
        self._set("legacyTranscribeEndpoint", enabled)

    @property
    def experimental_noise_handling(self) -> bool:
        """Experimental: judge speech RELATIVE to the room instead of against fixed
        thresholds that assume a quiet one. Off by default until dogfood data earns
        the flip. The measurements it would act on are recorded either way —
        NoiseFloorEstimator runs unconditionally."""
        return bool(self._load().get("experimentalNoiseHandling", False))

    def set_experimental_noise_handling(self, enabled: bool) -> None:
        self._set("experimentalNoiseHandling", enabled)

    # MARK: - Retention

    @property
    def audio_retention_days(self) -> int:
        """Days to keep audio files (transcripts are kept until deleted).
        0 = forever, -1 = never keep audio."""
        value = self._load().get("audioRetentionDays", 7)
        return int(value) if isinstance(value, (int, float)) else 7

    def set_audio_retention_days(self, days: int) -> None:
        self._set("audioRetentionDays", int(days))

    # MARK: - Auto-degrade bookkeeping

    def record_gate_trip(self, now: dt.datetime | None = None) -> int:
        """F11 auto-degrade: >=3 gate trips in 24h means cleanup can't be trusted
        right now. Returns the trip count inside the window."""
        moment = now or dt.datetime.now(dt.UTC)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=dt.UTC)
        data = self._load()
        trips: list[str] = list(data.get("gateTrips") or [])
        kept: list[str] = []
        for stamp in trips:
            try:
                when = dt.datetime.fromisoformat(stamp)
            except ValueError:
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=dt.UTC)
            if (moment - when).total_seconds() < 86_400:
                kept.append(stamp)
        kept.append(moment.isoformat())
        data["gateTrips"] = kept
        # Deliberately NOT posting SETTING_CHANGED: nothing renders this counter,
        # and waking every settings observer on a gate trip is pure noise.
        self._write(data)
        return len(kept)
