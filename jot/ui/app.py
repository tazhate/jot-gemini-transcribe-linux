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

"""The application object: one instance, no primary window, lives in the tray."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib  # noqa: E402

from ..core import log  # noqa: E402
from . import tokens  # noqa: E402
from .controller import DictationController  # noqa: E402
from .runtime import Runtime  # noqa: E402
from .tray import Tray  # noqa: E402
from .windows import MainWindow, OnboardingWindow  # noqa: E402

APP_ID = "com.github.tazhate.Jot"


class JotApplication(Adw.Application):
    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            # The tray IS the app. Without this GTK quits the moment the last
            # window closes, which for a background dictation tool means quitting
            # the first time someone closes Settings.
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self.hold()
        self._runtime = Runtime()
        self._controller: DictationController | None = None
        self._window: MainWindow | None = None
        self._onboarding: OnboardingWindow | None = None
        self._tray: Tray | None = None

    # MARK: - Lifecycle

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        tokens.install()
        self._runtime.start()

        controller = DictationController(self._runtime)
        controller.on_open_onboarding = self.present_onboarding
        controller.on_open_window = self.open_section
        self._controller = controller

        tray = Tray(
            on_dictate=controller.start_hands_free,
            on_history=lambda: self.open_section("history"),
            on_dictionary=lambda: self.open_section("dictionary"),
            on_settings=lambda: self.open_section("general"),
            on_paste_last=controller.paste_last_transcript,
            on_quit=self.quit_jot,
        )
        if not tray.start():
            from ..platform.advisories import tray_advisory

            advisory = tray_advisory()
            if advisory is not None:
                log.ui.warning("%s", advisory.one_line)
            log.ui.warning("windows are still reachable with: jot settings")
        controller.tray = tray
        self._tray = tray

        for name, handler in (
            ("settings", lambda *_a: self.open_section("general")),
            ("history", lambda *_a: self.open_section("history")),
            ("dictionary", lambda *_a: self.open_section("dictionary")),
            ("onboarding", lambda *_a: self.present_onboarding()),
            ("quit", lambda *_a: self.quit_jot()),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", handler)
            self.add_action(action)

        controller.start()

    def do_activate(self) -> None:
        # Launching a second time surfaces the window rather than starting a
        # second copy — the single-instance behaviour Gio gives us for free.
        if self._controller is not None and self._controller.needs_onboarding:
            self.present_onboarding()

    def do_shutdown(self) -> None:
        if self._controller is not None:
            self._controller.shutdown()
        self._runtime.stop()
        Adw.Application.do_shutdown(self)

    # MARK: - Windows

    def open_section(self, section: str) -> None:
        if self._controller is None:
            return
        if self._window is None:
            self._window = MainWindow(self, self._controller)
            self._window.connect("close-request", self._on_window_closed)
        self._window.show_section(section)

    def _on_window_closed(self, window) -> bool:
        # Keep the object around: rebuilding the whole window (and re-reading
        # every meta.json for History) on each open is a visible stall.
        window.set_visible(False)
        self._window = window
        return True  # handled — do not destroy

    def present_onboarding(self) -> None:
        if self._controller is None:
            return
        if self._onboarding is None:
            self._onboarding = OnboardingWindow(self, self._controller, self._finish_onboarding)
            self._onboarding.connect("close-request", self._on_onboarding_closed)
        self._onboarding.present()

    def _finish_onboarding(self) -> None:
        if self._controller is not None:
            # Unconditional: activate_engine handles every sub-state honestly (no
            # key -> attention + Settings pointer). The old guard left the app
            # INERT with the tray stuck on "Starting up…".
            self._controller.activate_engine()

    def _on_onboarding_closed(self, _window) -> bool:
        self._onboarding = None
        self._finish_onboarding()
        return False

    def quit_jot(self) -> None:
        GLib.idle_add(self._quit)

    def _quit(self) -> bool:
        self.release()
        self.quit()
        return GLib.SOURCE_REMOVE
