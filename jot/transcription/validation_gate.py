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

"""The "never insert garbage" gate (<1ms, runs between cleanup and insertion).

Defends against the documented failure modes of prompted cleanup models:
answering the dictation instead of cleaning it, paraphrase drift, hallucinated
expansion, and content-dropping. Because the transcribe model gives us a true raw
reference, this is the strong two-call gate. On rejection the caller inserts the
raw transcript (which already has punctuation — a high-quality fallback).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Tuned against the live probe fixtures. Constants deliberately generous:
# self-correction collapse legitimately halves a transcript; answer-mode diverges
# in *content*, which containment catches.
MIN_LENGTH_RATIO = 0.20
MAX_LENGTH_RATIO = 1.60
MIN_CONTAINMENT = 0.50
MIN_TRIGRAM_SIMILARITY = 0.55

_ANSWER_PATTERN = re.compile(
    r"^(sure|okay|certainly|of course|great question|here('s| is)|i can('|no)t"
    r"|as an ai|i'm (sorry|an ai))\b",
    re.IGNORECASE,
)

_NUMBER_WORDS = [
    ("zero", "0"), ("one", "1"), ("two", "2"), ("three", "3"), ("four", "4"),
    ("five", "5"), ("six", "6"), ("seven", "7"), ("eight", "8"), ("nine", "9"),
    ("ten", "10"), ("eleven", "11"), ("twelve", "12"), ("twenty", "20"),
    ("thirty", "30"), ("forty", "40"), ("fifty", "50"), ("hundred", "100"),
]

_LABELS = ("CLEAN:", "Clean:", "Transcript:", "TRANSCRIPT:")


@dataclass(frozen=True)
class Verdict:
    accepted: bool
    reason: str | None = None


OK = Verdict(accepted=True)


def _fail(reason: str) -> Verdict:
    return Verdict(accepted=False, reason=reason)


def strip_artifacts(text: str) -> str:
    """Strips model artifacts that are not failures: code fences, CLEAN:/Transcript:
    labels, wrapping quotes."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"```[a-z]*\n?", "", stripped)
        stripped = stripped.replace("```", "").strip()
    for label in _LABELS:
        if stripped.startswith(label):
            stripped = stripped[len(label):].strip()
    if len(stripped) > 1 and stripped.startswith('"') and stripped.endswith('"'):
        stripped = stripped[1:-1]
    return stripped


def validate(raw: str, cleaned: str) -> Verdict:
    raw_words = content_words(raw)
    clean_words = content_words(cleaned)

    if not clean_words:
        return OK if not raw_words else _fail("empty_output")

    # Answer-preamble check: an answering model PREPENDS words that are not in the
    # dictation; a faithful cleanup preserves the speaker's opener. So the pattern
    # only fires when the cleaned text's first word differs from the raw's first
    # word — otherwise a dictation that starts with "Okay," would be rejected for
    # keeping its own opener.
    if _ANSWER_PATTERN.search(cleaned) and (not raw_words or clean_words[0] != raw_words[0]):
        return _fail("answer_pattern")
    lowered = cleaned.lower()
    if "as an ai" in lowered or "language model" in lowered:
        return _fail("ai_selfreference")
    if not raw_words:
        return OK

    ratio = len(clean_words) / len(raw_words)
    # Expansion is most dangerous on short raws (hallucinated content), so the
    # upper bound kicks in early; shrink is legitimate (filler/self-correction
    # collapse), so the lower bound only applies to longer raws.
    if len(raw_words) >= 3 and ratio > MAX_LENGTH_RATIO:
        return _fail(f"expansion_ratio_{ratio:.2f}")
    if len(raw_words) >= 6 and ratio < MIN_LENGTH_RATIO:
        return _fail(f"shrink_ratio_{ratio:.2f}")

    raw_set = set(raw_words)
    contained = sum(1 for word in clean_words if word in raw_set)
    containment = contained / len(clean_words)
    trigram = trigram_similarity(normalize(raw), normalize(cleaned))
    # Reject only when BOTH content signals diverge — cleanup legitimately
    # rewrites number words and punctuation words, hurting each individually.
    if containment < MIN_CONTAINMENT and trigram < MIN_TRIGRAM_SIMILARITY:
        return _fail(f"content_divergence_c{containment:.2f}_t{trigram:.2f}")
    return OK


# MARK: - Text plumbing


def content_words(text: str) -> list[str]:
    """Lowercased alphanumeric words with spoken numbers normalized to digits so
    "three" (raw) matches "3" (cleaned ITN output)."""
    return [word for word in re.split(r"[^0-9a-z]+", normalize(text)) if word]


def normalize(text: str) -> str:
    lowered = text.lower()
    for word, digit in _NUMBER_WORDS:
        lowered = re.sub(rf"\b{word}\b", digit, lowered)
    return lowered


def trigram_similarity(a: str, b: str) -> float:
    ta, tb = _trigrams(a), _trigrams(b)
    if not ta or not tb:
        return 1.0 if a == b else 0.0
    return len(ta & tb) / min(len(ta), len(tb))


def _trigrams(text: str) -> set[str]:
    chars = [char for char in text if not char.isspace()]
    if len(chars) < 3:
        return {"".join(chars)} if chars else set()
    return {"".join(chars[i:i + 3]) for i in range(len(chars) - 2)}
