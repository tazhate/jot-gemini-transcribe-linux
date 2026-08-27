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

"""Deterministic post-model replacement layer: the dictionary's guarantee.

The cleanup prompt *suggests* spellings to the model; this layer *enforces* the
explicit wrong->right rules afterward. Longest-match-first, word-boundary,
case-preserving (ALL-CAPS / Title / lower propagation).
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Rule:
    wrong: str
    right: str


def apply(rules: list[Rule], text: str) -> str:
    if not rules:
        return text
    result = text
    # Longest wrong-form first so "gemini api" wins over "gemini".
    for rule in sorted(rules, key=lambda r: len(r.wrong), reverse=True):
        if not rule.wrong:
            continue
        # Lookarounds instead of \b: word boundaries silently never match when the
        # wrong form starts or ends with punctuation ("e.g.", "c++").
        pattern = rf"(?<!\w){re.escape(rule.wrong)}(?!\w)"
        try:
            regex = re.compile(pattern, re.IGNORECASE)
        except re.error:
            continue
        result = regex.sub(
            lambda match, rule=rule: propagate_case(match.group(0), rule.right, rule.wrong),
            result,
        )
    return result


def propagate_case(original: str, replacement: str, wrong: str = "") -> str:
    """"KUBERNETES"->"GRPC" stays caps; "Kubernetes"->"gRPC" follows the rule's
    canonical casing unless the match was ALL-CAPS or the rule carries EXPLICIT
    casing. A rule is explicitly cased when its right side contains uppercase
    (gRPC, iPhone) — or when its WRONG side does ("NPM"->"npm" is a deliberate
    lowercase rule; ALL-CAPS propagation would silently undo it)."""
    has_explicit_casing = (
        any(char.isupper() for char in replacement[1:])
        or (bool(replacement) and replacement[0].isupper())
        or any(char.isupper() for char in wrong)
        or (bool(wrong) and wrong.lower() == replacement.lower())
    )
    if has_explicit_casing:
        return replacement  # the dictionary term carries its own casing
    if original.isupper() and len(original) > 1:
        return replacement.upper()
    if original[:1].isupper():
        return replacement[:1].upper() + replacement[1:]
    return replacement
