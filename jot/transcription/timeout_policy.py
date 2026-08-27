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

"""The single source of truth for every network deadline in the app.
No other file may define timeout constants.
"""

from __future__ import annotations

#: TCP+TLS connect budget before the attempt is abandoned.
CONNECT = 5.0
#: Time to the first byte after the request body is sent.
TIME_TO_FIRST_BYTE = 10.0
#: Max gap between chunks once a response has begun.
INTER_CHUNK_STALL = 10.0
#: When the HUD flips to the "Still working..." slow state.
SLOW_STATE_UI = 3.0


def overall_deadline(audio_duration: float) -> float:
    """Overall per-request deadline. Scales gently with audio length: a 5s clip
    gets 31s, a 10min clip 2.5min. Never the unbounded 2x-duration formula."""
    return 30.0 + audio_duration / 4.0
