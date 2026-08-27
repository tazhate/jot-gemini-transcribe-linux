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

"""The pill's live waveform, and the processing sweep it turns into.

Bars are driven by the metered level with a per-bar lag so the shape moves like
sound rather than like a progress bar: the newest bar takes the current level and
the rest decay toward it. Brand quad colours, and only here.
"""

from __future__ import annotations

import math

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402

from . import tokens  # noqa: E402

BAR_COUNT = 14
BAR_WIDTH = 3.0
BAR_GAP = 3.0
MIN_BAR = 3.0
#: How fast an idle bar falls back. Tuned so a held breath visibly settles within
#: about a third of a second at the 10 Hz level rate.
DECAY = 0.55


class Waveform(Gtk.DrawingArea):
    def __init__(self) -> None:
        super().__init__()
        self.set_content_width(int(BAR_COUNT * (BAR_WIDTH + BAR_GAP)))
        self.set_content_height(24)
        self.set_draw_func(self._draw)
        self._bars = [0.0] * BAR_COUNT
        self._phase = 0.0
        self.dark = False
        #: PROCESSING replaces the bars with the AI shimmer sweep.
        self.processing = False

    def push_level(self, level: float) -> None:
        """One metered sample. Shifts the bar history left by one."""
        self._bars = self._bars[1:] + [max(0.0, min(1.0, level))]
        self.queue_draw()

    def decay(self) -> None:
        """Called on the animation tick — keeps the shape alive between samples."""
        self._bars = [value * DECAY for value in self._bars]
        self.queue_draw()

    def advance_phase(self, delta: float) -> None:
        self._phase = (self._phase + delta) % 1.0
        if self.processing:
            self.queue_draw()

    def reset(self) -> None:
        self._bars = [0.0] * BAR_COUNT
        self._phase = 0.0
        self.queue_draw()

    def _draw(self, _area, cr, width: int, height: int) -> None:
        if self.processing:
            self._draw_sweep(cr, width, height)
            return
        self._draw_bars(cr, width, height)

    def _draw_bars(self, cr, width: int, height: int) -> None:
        centre = height / 2
        total = BAR_COUNT * BAR_WIDTH + (BAR_COUNT - 1) * BAR_GAP
        x = (width - total) / 2
        for index, value in enumerate(self._bars):
            # The brand quad cycles across the bars rather than animating through
            # them: a moving rainbow reads as a loading spinner, which is the one
            # thing this must never look like while it is still listening.
            colour = tokens.BRAND_QUAD[index % len(tokens.BRAND_QUAD)]
            bar_height = MIN_BAR + value * (height - MIN_BAR - 2)
            cr.set_source_rgba(*tokens.rgba(colour, 0.35 + 0.65 * value))
            _rounded_bar(cr, x, centre - bar_height / 2, BAR_WIDTH, bar_height)
            cr.fill()
            x += BAR_WIDTH + BAR_GAP

    def _draw_sweep(self, cr, width: int, height: int) -> None:
        centre = height / 2
        total = BAR_COUNT * BAR_WIDTH + (BAR_COUNT - 1) * BAR_GAP
        x = (width - total) / 2
        for index in range(BAR_COUNT):
            # A travelling raised-cosine bump: one crest crossing the pill, which
            # is what "working on it" should look like next to "hearing you".
            offset = (index / BAR_COUNT - self._phase) % 1.0
            bump = 0.5 * (1 + math.cos(2 * math.pi * offset))
            colour = tokens.AI_SHIMMER[index % len(tokens.AI_SHIMMER)]
            bar_height = MIN_BAR + (bump ** 3) * (height - MIN_BAR - 6)
            cr.set_source_rgba(*tokens.rgba(colour, 0.25 + 0.55 * bump))
            _rounded_bar(cr, x, centre - bar_height / 2, BAR_WIDTH, bar_height)
            cr.fill()
            x += BAR_WIDTH + BAR_GAP


def _rounded_bar(cr, x: float, y: float, width: float, height: float) -> None:
    radius = width / 2
    height = max(height, width)
    cr.new_sub_path()
    cr.arc(x + radius, y + radius, radius, math.pi, 0)
    cr.arc(x + radius, y + height - radius, radius, 0, math.pi)
    cr.close_path()
