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

"""The pill: a small always-on-top window at the bottom of the screen.

Placement is the one thing GTK4 deliberately does not offer — `gtk_window_move`
was removed, because on Wayland a client genuinely cannot place itself. So:

  X11      the window is moved with XMoveWindow once its surface exists, and
           marked ABOVE + skip-taskbar + skip-pager through EWMH hints.
  Wayland  gtk4-layer-shell if it is installed (the protocol built for exactly
           this), otherwise the compositor places it and the pill still works —
           it just may not sit where you expect. The README says so plainly.
"""

from __future__ import annotations

from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

from ..core import log  # noqa: E402
from ..platform import is_wayland  # noqa: E402
from . import tokens  # noqa: E402
from .pill_model import PillKind, PillModel, PillState  # noqa: E402
from .waveform import Waveform  # noqa: E402

#: 30 Hz. Fast enough that the waveform reads as continuous, slow enough that an
#: idle pill costs nothing measurable.
_TICK_MS = 33


class PillWindow(Gtk.Window):
    def __init__(
        self,
        on_stop: Callable[[], None],
        on_dot_clicked: Callable[[], None],
    ) -> None:
        super().__init__()
        self.model = PillModel()
        self._on_stop = on_stop
        self._on_dot_clicked = on_dot_clicked

        self.set_decorated(False)
        self.set_resizable(False)
        self.set_title("Jot")
        # Never steal focus: the whole product is "the app you were already in
        # keeps the cursor". GTK4 dropped set_focus_on_map, so this is the
        # toolkit half — the X11 half is the WM_HINTS input flag set in
        # _set_ewmh_hints, which is what actually stops a click-to-focus WM from
        # handing the pill the keyboard.
        self.set_can_focus(False)
        self.set_focusable(False)

        self._layer_shell = _init_layer_shell(self)

        self._root = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=tokens.SPACE_S)
        self._root.add_css_class("jot-pill")
        self._root.set_valign(Gtk.Align.CENTER)

        self._waveform = Waveform()
        self._label = Gtk.Label(label="")
        self._label.add_css_class("jot-pill-label")
        self._label.set_ellipsize(3)  # PANGO_ELLIPSIZE_END
        self._label.set_max_width_chars(48)
        self._elapsed = Gtk.Label(label="")
        self._elapsed.add_css_class("jot-elapsed")

        self._stop = Gtk.Button()
        self._stop.set_icon_name("media-playback-stop-symbolic")
        self._stop.add_css_class("circular")
        self._stop.add_css_class("flat")
        self._stop.set_tooltip_text("Stop and transcribe")
        self._stop.connect("clicked", lambda _button: self._on_stop())

        self._root.append(self._waveform)
        self._root.append(self._label)
        self._root.append(self._elapsed)
        self._root.append(self._stop)
        self.set_child(self._root)

        click = Gtk.GestureClick()
        click.connect("released", self._on_click)
        self._root.add_controller(click)

        self._tick_id: int | None = None
        self._pending_level: float | None = None
        self.apply(self.model.state)

    # MARK: - Public surface

    def show_pill(self) -> None:
        if not self.get_visible():
            self.present()
        self._reposition()
        if self._tick_id is None:
            self._tick_id = GLib.timeout_add(_TICK_MS, self._tick)

    def hide_pill(self) -> None:
        if self._tick_id is not None:
            GLib.source_remove(self._tick_id)
            self._tick_id = None
        self.set_visible(False)

    def set_level(self, level: float) -> None:
        self.model.level = level
        self._pending_level = level

    def set_elapsed(self, seconds: float) -> None:
        self.model.elapsed = seconds
        if self.model.state.kind is PillKind.LISTENING:
            self._elapsed.set_text(_format_elapsed(seconds))

    def set_slow(self, slow: bool) -> None:
        if self.model.slow == slow:
            return
        self.model.slow = slow
        if self.model.state.kind is PillKind.PROCESSING:
            self._label.set_text("Still working…" if slow else "Transcribing…")

    def apply(self, state: PillState) -> None:
        """Paint one semantic state. All timing lives in the controller."""
        self.model.state = state
        kind = state.kind

        if kind is PillKind.HIDDEN:
            self.hide_pill()
            return

        self._root.remove_css_class("error")
        self._waveform.processing = False
        compact = kind is PillKind.IDLE_DOT

        self._waveform.set_visible(kind in (PillKind.LISTENING, PillKind.PROCESSING))
        self._label.set_visible(not compact)
        self._elapsed.set_visible(kind is PillKind.LISTENING)
        self._stop.set_visible(kind is PillKind.LISTENING and state.locked)

        if kind is PillKind.IDLE_DOT:
            self._waveform.reset()
            self._label.set_text("")
            self._root.set_size_request(tokens.DOT_SIZE * 3, tokens.DOT_SIZE * 2)
        elif kind is PillKind.LISTENING:
            self._label.set_text("Listening — hands-free" if state.locked else "Listening")
            self._elapsed.set_text(_format_elapsed(self.model.elapsed))
            self._root.set_size_request(tokens.PILL_MIN_WIDTH, tokens.PILL_HEIGHT)
        elif kind is PillKind.PROCESSING:
            self._waveform.processing = True
            self._label.set_text("Still working…" if self.model.slow else "Transcribing…")
            self._root.set_size_request(tokens.PILL_MIN_WIDTH, tokens.PILL_HEIGHT)
        elif kind is PillKind.SUCCESS:
            words = state.words
            self._label.set_text(
                f"✓ {words} word{'s' if words != 1 else ''}" if words else "✓ Done"
            )
            self._root.set_size_request(tokens.PILL_MIN_WIDTH, tokens.PILL_HEIGHT)
        elif kind is PillKind.NOTICE:
            self._label.set_text(state.message)
            self._root.set_size_request(tokens.PILL_MIN_WIDTH, tokens.PILL_HEIGHT)
        elif kind is PillKind.ERROR:
            self._root.add_css_class("error")
            self._label.set_text(state.message)
            self._root.set_size_request(tokens.PILL_MIN_WIDTH, tokens.PILL_HEIGHT)

        self.show_pill()

    def reposition_to_active_monitor(self) -> None:
        """Follow the display the user is dictating on."""
        self._reposition()

    # MARK: - Internals

    def _tick(self) -> bool:
        if self._pending_level is not None:
            self._waveform.push_level(self._pending_level)
            self._pending_level = None
        elif self.model.state.kind is PillKind.LISTENING:
            self._waveform.decay()
        self._waveform.advance_phase(_TICK_MS / 900)
        return GLib.SOURCE_CONTINUE

    def _on_click(self, _gesture, n_press: int, _x, _y) -> None:
        if n_press != 1:
            return
        kind = self.model.state.kind
        if kind is PillKind.IDLE_DOT:
            self._on_dot_clicked()
        elif kind is PillKind.LISTENING:
            self._on_stop()

    def _reposition(self) -> None:
        if self._layer_shell:
            return  # the compositor honours the anchors set at construction
        GLib.idle_add(self._move_to_bottom_centre)

    def _move_to_bottom_centre(self) -> bool:
        surface = self.get_surface()
        if surface is None:
            return GLib.SOURCE_REMOVE
        try:
            from gi.repository import GdkX11

            if not isinstance(surface, GdkX11.X11Surface):
                return GLib.SOURCE_REMOVE
            xid = surface.get_xid()
        except Exception as error:  # noqa: BLE001 — Wayland without layer-shell
            log.ui.debug("no X11 surface to place: %s", error)
            return GLib.SOURCE_REMOVE

        area = self._active_monitor_area(surface)
        try:
            from Xlib import display as xdisplay

            disp = xdisplay.Display()
            window = disp.create_resource_object("window", xid)
            geometry = window.get_geometry()
            x = area.x + max(0, (area.width - geometry.width) // 2)
            y = area.y + max(0, area.height - geometry.height - tokens.PILL_BOTTOM_MARGIN)
            window.configure(x=x, y=y)
            _set_ewmh_hints(disp, window)
            disp.sync()
        except Exception as error:  # noqa: BLE001
            log.ui.debug("pill placement failed: %s", error)
        return GLib.SOURCE_REMOVE

    @staticmethod
    def _active_monitor_area(surface):
        """The monitor the pill belongs on, as a rectangle in root coordinates.

        The X screen is the whole virtual desktop: on a two-monitor setup its
        height is both monitors stacked, so centring against it puts the pill off
        the bottom of the display the user is actually looking at. Gdk knows where
        the monitors are; the pointer says which one has their attention.
        """
        from gi.repository import Gdk

        display = surface.get_display()
        monitor = None
        seat = display.get_default_seat()
        if seat is not None:
            pointer = seat.get_pointer()
            if pointer is not None:
                _surface, x, y = pointer.get_surface_at_position()
                if _surface is not None:
                    monitor = display.get_monitor_at_surface(_surface)
        if monitor is None:
            monitor = display.get_monitor_at_surface(surface)
        if monitor is None:
            monitors = display.get_monitors()
            monitor = monitors.get_item(0) if monitors.get_n_items() else None
        if monitor is None:
            return Gdk.Rectangle()
        return monitor.get_geometry()


def _set_ewmh_hints(disp, window) -> None:
    """Above everything, out of the taskbar, out of the pager, typed as a utility
    so window managers do not try to tile it, and explicitly not accepting input
    focus."""
    from Xlib import Xatom

    def atom(name: str) -> int:
        return disp.intern_atom(name)

    # WM_HINTS with input=False: the ICCCM way of saying "never focus me". A
    # click-to-focus window manager honours this and leaves the cursor where it is.
    window.change_property(
        atom("WM_HINTS"), atom("WM_HINTS"), 32,
        [1, 0, 0, 0, 0, 0, 0, 0, 0],  # flags=InputHint, input=False
    )

    window.change_property(
        atom("_NET_WM_WINDOW_TYPE"), Xatom.ATOM, 32, [atom("_NET_WM_WINDOW_TYPE_UTILITY")]
    )
    window.change_property(
        atom("_NET_WM_STATE"),
        Xatom.ATOM,
        32,
        [
            atom("_NET_WM_STATE_ABOVE"),
            atom("_NET_WM_STATE_SKIP_TASKBAR"),
            atom("_NET_WM_STATE_SKIP_PAGER"),
            atom("_NET_WM_STATE_STICKY"),
        ],
    )


def _init_layer_shell(window: Gtk.Window) -> bool:
    """Anchor the pill to the bottom of every Wayland output, if the protocol
    binding is installed. Returns whether it took."""
    if not is_wayland():
        return False
    try:
        gi.require_version("Gtk4LayerShell", "1.0")
        from gi.repository import Gtk4LayerShell as LayerShell
    except Exception:  # noqa: BLE001
        log.ui.info(
            "gtk4-layer-shell is not installed — the pill will appear wherever your "
            "compositor puts it (install gir1.2-gtk4layershell-1.0 to fix)"
        )
        return False
    LayerShell.init_for_window(window)
    LayerShell.set_layer(window, LayerShell.Layer.OVERLAY)
    LayerShell.set_anchor(window, LayerShell.Edge.BOTTOM, True)
    LayerShell.set_margin(window, LayerShell.Edge.BOTTOM, tokens.PILL_BOTTOM_MARGIN)
    LayerShell.set_keyboard_mode(window, LayerShell.KeyboardMode.NONE)
    return True


def _format_elapsed(seconds: float) -> str:
    minutes, remainder = divmod(int(seconds), 60)
    return f"{minutes}:{remainder:02d}"
