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

"""The one definition of Jot's 0..1 mic level, and its inverse.

`level = min(1, pow(min(rms * 11, 1), 0.65))` — a compressive curve so quiet
speech lands mid-range instead of hugging the floor and loud speech saturates
gracefully. It lives here, alone and tested, because every "did they speak?"
decision in the pipeline is arithmetic on its output: SILENCE_PEAK_THRESHOLD
discards whole recordings, TRAILING_SPEECH_THRESHOLD decides whether the last
word is captured. A wrong constant here loses words silently.

The curve SATURATES at `rms = 1/gain` (~ -20.8 dBFS): every level of 1.0 maps
back to that same RMS. Any SNR computed from these numbers is therefore a
**lower bound** — which is the safe direction, because it biases us toward "this
room is noisy", which biases us toward keeping audio.
"""

from __future__ import annotations

import math

GAIN = 11.0
EXPONENT = 0.65

#: The bottom of the scale — quieter than any real microphone, used so a
#: digital-silence buffer has a finite dB value instead of -inf.
FLOOR_DBFS = -120.0


def level_from_rms(rms: float) -> float:
    """RMS (0..1 linear) -> Jot level (0..1)."""
    if rms <= 0:
        return 0.0
    return min(1.0, math.pow(min(rms * GAIN, 1.0), EXPONENT))


def rms_from_level(level: float) -> float:
    """Jot level -> RMS. Exact inverse below saturation; at level 1.0 it returns
    the saturation RMS, which is a floor on the true value, not the value."""
    if level <= 0:
        return 0.0
    return math.pow(min(level, 1.0), 1.0 / EXPONENT) / GAIN


def dbfs_from_level(level: float) -> float:
    """Jot level -> dBFS. This is the space the noise-floor estimator works in:
    dB is where "6 dB above the room" is a meaningful sentence and "0.02 above the
    room" is not."""
    linear = rms_from_level(level)
    if linear <= 0:
        return FLOOR_DBFS
    return max(FLOOR_DBFS, 20 * math.log10(linear))


def saturation_dbfs() -> float:
    """Where the curve stops distinguishing louder from loudest (~ -20.8 dBFS)."""
    return 20 * math.log10(1 / GAIN)
