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

"""The Jot design tokens.

Every colour, radius and spacing value in the app comes from here; views contain
no magic values. The numbers are the macOS build's production values, carried
over unchanged — light/dark pairs become GTK CSS custom properties resolved by
the `.dark` class on the root widget, since GTK has no equivalent of NSColor's
appearance-aware dynamic colour.
"""

from __future__ import annotations

from pathlib import Path

RESOURCES = Path(__file__).resolve().parent.parent / "resources"

# MARK: - Colour (light, dark)

PRIMARY = ("#0B57D0", "#A8C7FA")
ON_PRIMARY = ("#FFFFFF", "#062E6F")
PRIMARY_CONTAINER = ("#D3E3FD", "#0842A0")
ON_PRIMARY_CONTAINER = ("#041E49", "#D3E3FD")

# Surfaces (never pure black)
SURFACE = ("#FFFFFF", "#1E1F20")
SURFACE_CONTAINER = ("#F0F4F9", "#28292A")
WINDOW_BACKGROUND = ("#F8FAFD", "#131314")
ON_SURFACE = ("#1F1F1F", "#E3E3E3")
ON_SURFACE_VARIANT = ("#444746", "#C4C7C5")
OUTLINE = ("#747775", "#8E918F")
OUTLINE_VARIANT = ("#C4C7C5", "#444746")

# Status
ERROR = ("#B3261E", "#F2B8B5")
ERROR_CONTAINER = ("#F9DEDC", "#8C1D18")
ON_ERROR_CONTAINER = ("#410E0B", "#F9DEDC")
SUCCESS = ("#146C2E", "#6DD58C")

#: Brand quad — waveform, processing sweep, and celebration ONLY.
G_BLUE = "#4285F4"
G_RED = "#EA4335"
G_YELLOW = "#FBBC04"
G_GREEN = "#34A853"
BRAND_QUAD = (G_BLUE, G_RED, G_YELLOW, G_GREEN)
#: The classic "AI shimmer" — appears exclusively in the processing state.
AI_SHIMMER = ("#4285F4", "#9B72CB", "#D96570")

# MARK: - Shape and spacing (4pt grid)

RADIUS_XS, RADIUS_SMALL, RADIUS_MEDIUM, RADIUS_LARGE, RADIUS_XL = 4, 8, 12, 16, 28
SPACE_XXS, SPACE_XS, SPACE_S, SPACE_M = 4, 8, 12, 16
SPACE_L, SPACE_XL, SPACE_XXL, SPACE_XXXL = 20, 24, 32, 40

# MARK: - Pill geometry

PILL_HEIGHT = 44
PILL_MIN_WIDTH = 180
PILL_MAX_WIDTH = 520
DOT_SIZE = 12
#: Distance from the bottom of the work area to the bottom of the pill.
PILL_BOTTOM_MARGIN = 48


def rgba(hex_colour: str, alpha: float) -> tuple[float, float, float, float]:
    """#RRGGBB -> the 0..1 tuple Cairo wants."""
    value = hex_colour.lstrip("#")
    return (
        int(value[0:2], 16) / 255,
        int(value[2:4], 16) / 255,
        int(value[4:6], 16) / 255,
        alpha,
    )


def pick(pair: tuple[str, str], dark: bool) -> str:
    return pair[1] if dark else pair[0]


CSS = f"""
/* Jot — GM3 production tokens.
 *
 * Surfaces and text deliberately use libadwaita's named colours rather than the
 * hex pairs above: the desktop already knows whether the user is in light or
 * dark mode, and hard-coding one of them is how a window ends up with white text
 * on a white background the moment someone flips the system theme. The literal
 * brand values stay where they are the point — the waveform, the error chip —
 * and are read from Python for Cairo drawing.
 */

.jot-pill {{
  background-color: @popover_bg_color;
  border-radius: {PILL_HEIGHT // 2}px;
  border: 1px solid alpha(@borders, 0.9);
  padding: 0 {SPACE_M}px;
}}

.jot-pill.error {{
  background-color: @error_bg_color;
  border-color: @error_color;
}}

.jot-pill-label {{
  color: @window_fg_color;
  font-family: "Google Sans Flex", "Cantarell", sans-serif;
  font-size: 12px;
  font-weight: 500;
}}
.jot-pill.error .jot-pill-label {{ color: @error_fg_color; }}

.jot-elapsed {{
  color: alpha(@window_fg_color, 0.7);
  font-family: "Google Sans Flex", monospace;
  font-size: 12px;
  font-feature-settings: "tnum";
}}

.jot-card {{
  background-color: @card_bg_color;
  border-radius: {RADIUS_MEDIUM}px;
  padding: {SPACE_M}px;
}}

.jot-title {{
  font-family: "Google Sans Flex", sans-serif;
  font-size: 16px;
  font-weight: 500;
}}
.jot-headline {{
  font-family: "Google Sans Flex", sans-serif;
  font-size: 24px;
}}
.jot-display {{
  font-family: "Google Sans Flex", sans-serif;
  font-size: 32px;
}}
.jot-body {{ font-family: "Google Sans Flex", sans-serif; font-size: 14px; }}
.jot-transcript {{ font-family: "Google Sans Flex", sans-serif; font-size: 16px; }}
.jot-code {{ font-family: "Google Sans Code", monospace; font-size: 13px; }}

.jot-dim {{ color: alpha(@window_fg_color, 0.7); }}
.jot-error-text {{ color: @error_color; }}
.jot-success-text {{ color: @success_color; }}

.jot-status-chip {{
  border-radius: {RADIUS_SMALL}px;
  padding: 2px {SPACE_XS}px;
  font-size: 11px;
  font-weight: 500;
  background-color: @card_bg_color;
  color: alpha(@window_fg_color, 0.7);
}}
.jot-status-chip.attention {{
  background-color: @error_bg_color;
  color: @error_fg_color;
}}
"""


def install(display=None) -> None:
    """Load the bundled fonts and the stylesheet once per process."""
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gdk, Gtk

    display = display or Gdk.Display.get_default()
    if display is None:
        return

    provider = Gtk.CssProvider()
    provider.load_from_data(CSS.encode("utf-8"))
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )
    _load_fonts()


def _load_fonts() -> None:
    """Register the bundled variable fonts with fontconfig for this process.

    macOS did this with CTFontManagerRegisterFontsForURL. The fontconfig
    equivalent is app-scoped too, so a user who never installed Google Sans still
    sees the intended type, and one who did is unaffected.
    """
    try:
        import ctypes
        import ctypes.util

        name = ctypes.util.find_library("fontconfig")
        if not name:
            return
        fontconfig = ctypes.CDLL(name)
        # Declaring these is not optional: ctypes defaults every return value to
        # int, which truncates the 64-bit FcConfig pointer and segfaults the
        # process on the very next call.
        fontconfig.FcConfigGetCurrent.restype = ctypes.c_void_p
        fontconfig.FcConfigGetCurrent.argtypes = []
        fontconfig.FcConfigAppFontAddFile.restype = ctypes.c_int
        fontconfig.FcConfigAppFontAddFile.argtypes = [ctypes.c_void_p, ctypes.c_char_p]

        config = fontconfig.FcConfigGetCurrent()
        if not config:
            return
        for font in (RESOURCES / "fonts").rglob("*.ttf"):
            fontconfig.FcConfigAppFontAddFile(config, str(font).encode("utf-8"))
    except Exception:  # noqa: BLE001 — the app looks slightly different, nothing more
        from ..core import log

        log.ui.debug("could not register bundled fonts; falling back to system type")
