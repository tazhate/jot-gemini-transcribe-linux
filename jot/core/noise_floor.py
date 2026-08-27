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

"""Measures how loud the room is, so "did they speak?" can be asked relative to
the room instead of against a constant that assumes a quiet one.

Jot's absolute thresholds are 0.06 (~ -58 dBFS) and 0.08 (~ -55 dBFS). Any
occupied room clears both, which is why noise doesn't merely degrade accuracy —
it makes the trailing-capture loop run to its full cap on every dictation and
turns "nobody spoke" into a hard failure.

**This type always runs, and it decides nothing.** It observes the level stream
and records numbers into SessionMeta; whether anything acts on them is the
caller's business, gated behind `experimental_noise_handling`.
"""

from __future__ import annotations

from collections import deque

from .audio_level import FLOOR_DBFS, dbfs_from_level

#: Below this many samples the percentile is meaningless — with tap buffers
#: arriving at ~10 Hz this is ~0.8s of audio.
MINIMUM_SAMPLES = 8
#: The floor is the quietest tenth of the session, not the minimum: a single
#: anomalous buffer shouldn't define the room.
PERCENTILE = 0.10


class NoiseFloorEstimator:
    def __init__(self, capacity: int = 600) -> None:
        #: ~60s at the real ~10 Hz tap rate. The recording cap is 10 minutes, and a
        #: floor from nine minutes ago is not this room any more.
        self._samples: deque[float] = deque(maxlen=max(MINIMUM_SAMPLES, capacity))
        self.peak_db = FLOOR_DBFS
        self.sample_count = 0

    def ingest(self, level: float) -> None:
        db = dbfs_from_level(level)
        self.peak_db = max(self.peak_db, db)
        self.sample_count += 1
        self._samples.append(db)

    @property
    def floor_db(self) -> float | None:
        """The room, in dBFS — the 10th percentile of everything heard so far.

        A rolling low percentile rather than "the first N milliseconds": prewarm
        means audio starts the instant the key goes down, which is exactly when a
        fast user is *already speaking*, so treating the head as noise would
        classify speech as the floor and make every downstream decision worse.
        Speech is intermittent, so the percentile converges on the floor within a
        second or two even when speech starts at sample 0, and it tracks a floor
        that rises mid-session.
        """
        if len(self._samples) < MINIMUM_SAMPLES:
            return None
        ordered = sorted(self._samples)
        index = round((len(ordered) - 1) * PERCENTILE)
        return ordered[index]

    @property
    def measured_snr(self) -> float | None:
        """Peak minus floor. A **lower bound** on the true SNR: the level curve
        saturates at -20.8 dBFS, so loud speech understates its own peak. Biasing
        low means we conclude "noisy" more readily than "clean", and every
        consequence of "noisy" in this codebase keeps audio rather than dropping it.
        """
        floor = self.floor_db
        if floor is None:
            return None
        return self.peak_db - floor
