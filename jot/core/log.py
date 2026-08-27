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

"""Subsystem loggers.

macOS Jot used os.Log with `privacy: .private` on transcript text so words never
reach the system log. The Linux equivalent is journald via stderr, which has no
per-argument privacy marker — so transcript text is simply never passed to a
logger. `redact()` exists for the few places a length or shape is worth logging.
"""

from __future__ import annotations

import logging
import os
import sys

_CONFIGURED = False

session = logging.getLogger("jot.session")
audio = logging.getLogger("jot.audio")
hotkey = logging.getLogger("jot.hotkey")
transcription = logging.getLogger("jot.transcription")
insertion = logging.getLogger("jot.insertion")
history = logging.getLogger("jot.history")
ui = logging.getLogger("jot.ui")


def configure(level: str | None = None) -> None:
    """Wire the root logger once. `JOT_LOG=debug` raises verbosity."""
    global _CONFIGURED
    if _CONFIGURED:
        return
    _CONFIGURED = True
    raw = (level or os.environ.get("JOT_LOG") or "info").upper()
    resolved = getattr(logging, raw, logging.INFO)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
    root = logging.getLogger("jot")
    root.setLevel(resolved)
    root.addHandler(handler)
    root.propagate = False


def redact(text: str | None) -> str:
    """Describe text without reproducing it — transcripts never hit the log."""
    if text is None:
        return "<none>"
    return f"<{len(text)} chars>"
