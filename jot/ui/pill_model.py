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

"""The pill's semantic state — a pure projection of coordinator state.

Kept apart from the GTK widget so the state mapping can be tested without a
display, and so the controller never touches widgets directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto


class PillKind(Enum):
    HIDDEN = auto()
    IDLE_DOT = auto()
    LISTENING = auto()
    PROCESSING = auto()
    SUCCESS = auto()
    #: Neutral informational chip (coaching hint, copied-to-clipboard, offline...).
    NOTICE = auto()
    #: Error styling: error-container surface and "saved to History" framing.
    ERROR = auto()


@dataclass(frozen=True)
class PillState:
    kind: PillKind
    locked: bool = False
    words: int | None = None
    message: str = ""


HIDDEN = PillState(PillKind.HIDDEN)
IDLE_DOT = PillState(PillKind.IDLE_DOT)
PROCESSING = PillState(PillKind.PROCESSING)


def listening(locked: bool = False) -> PillState:
    return PillState(PillKind.LISTENING, locked=locked)


def success(words: int | None) -> PillState:
    return PillState(PillKind.SUCCESS, words=words)


def notice(message: str) -> PillState:
    return PillState(PillKind.NOTICE, message=message)


def error(message: str) -> PillState:
    return PillState(PillKind.ERROR, message=message)


class PillModel:
    def __init__(self) -> None:
        self.state: PillState = IDLE_DOT
        self.level: float = 0.0
        self.elapsed: float = 0.0
        #: Still-working slow state (>3s in processing — TimeoutPolicy.SLOW_STATE_UI).
        self.slow: bool = False
