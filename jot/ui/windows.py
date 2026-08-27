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

"""The main window: History, Dictionary and the four settings panes.

One window with a sidebar rather than the macOS build's separate History and
Settings windows — on a desktop with no menu bar, a second top-level window is a
second thing to find in the alt-tab list for no benefit.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from ..audio import devices, flac  # noqa: E402
from ..core import events, log  # noqa: E402
from ..core.hotkey_key import HotkeyKey  # noqa: E402
from ..insertion import injector  # noqa: E402
from ..platform import advisories, session_type  # noqa: E402
from ..storage import secrets  # noqa: E402
from ..storage.dictionary import DictionaryStore  # noqa: E402
from ..storage.settings import SettingsStore  # noqa: E402
from ..transcription.gemini_client import KeyCheckKind  # noqa: E402

SECTIONS = ("history", "dictionary", "general", "dictation", "privacy", "advanced")
_TITLES = {
    "history": "History",
    "dictionary": "Dictionary",
    "general": "General",
    "dictation": "Dictation",
    "privacy": "Privacy",
    "advanced": "Advanced",
}
_ICONS = {
    "history": "document-open-recent-symbolic",
    "dictionary": "accessories-dictionary-symbolic",
    "general": "preferences-system-symbolic",
    "dictation": "audio-input-microphone-symbolic",
    "privacy": "channel-secure-symbolic",
    "advanced": "applications-engineering-symbolic",
}


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, application, controller) -> None:
        super().__init__(application=application, title="Jot")
        self._controller = controller
        self._settings = SettingsStore()
        self._dictionary = DictionaryStore()
        self.set_default_size(920, 640)
        self.add_css_class("jot-window")

        self._stack = Gtk.Stack()
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        for section in SECTIONS:
            self._stack.add_named(self._build(section), section)

        sidebar = Gtk.ListBox()
        sidebar.add_css_class("navigation-sidebar")
        for section in SECTIONS:
            row = Adw.ActionRow(title=_TITLES[section])
            row.add_prefix(Gtk.Image.new_from_icon_name(_ICONS[section]))
            row.set_name(section)
            sidebar.append(row)
        sidebar.connect("row-selected", self._on_section_selected)
        self._sidebar = sidebar

        sidebar_page = Adw.NavigationPage(
            title="Jot",
            child=Adw.ToolbarView(content=Gtk.ScrolledWindow(child=sidebar)),
        )
        sidebar_page.get_child().add_top_bar(Adw.HeaderBar())

        self._content_page = Adw.NavigationPage(title="History", child=self._wrap(self._stack))
        split = Adw.NavigationSplitView(
            sidebar=sidebar_page, content=self._content_page, min_sidebar_width=200
        )
        self._toasts = Adw.ToastOverlay(child=split)
        self.set_content(self._toasts)

        events.subscribe(events.HISTORY_CHANGED, lambda _payload: GLib.idle_add(self._reload_history))

    def show_section(self, section: str) -> None:
        if section not in SECTIONS:
            section = "general"
        self._stack.set_visible_child_name(section)
        self._content_page.set_title(_TITLES[section])
        row = next(
            (child for child in _children(self._sidebar) if child.get_name() == section), None
        )
        if row is not None:
            self._sidebar.select_row(row)
        if section == "history":
            self._reload_history()
        elif section == "dictionary":
            self._reload_dictionary()
        self.present()

    def _on_section_selected(self, _box, row) -> None:
        if row is not None:
            self.show_section(row.get_name())

    @staticmethod
    def _wrap(child) -> Gtk.Widget:
        view = Adw.ToolbarView(content=child)
        view.add_top_bar(Adw.HeaderBar())
        return view

    def _build(self, section: str) -> Gtk.Widget:
        return {
            "history": self._build_history,
            "dictionary": self._build_dictionary,
            "general": self._build_general,
            "dictation": self._build_dictation,
            "privacy": self._build_privacy,
            "advanced": self._build_advanced,
        }[section]()

    # MARK: - History

    def _build_history(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(12)
        box.set_margin_end(12)

        self._search = Gtk.SearchEntry(placeholder_text="Search your dictations")
        self._search.connect("search-changed", lambda _entry: self._reload_history())
        box.append(self._search)

        self._stats = Gtk.Label(xalign=0)
        self._stats.add_css_class("jot-dim")
        box.append(self._stats)

        self._history_list = Gtk.ListBox()
        self._history_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self._history_list.add_css_class("boxed-list")
        scroller = Gtk.ScrolledWindow(child=self._history_list, vexpand=True)
        box.append(scroller)
        return box

    def _reload_history(self) -> bool:
        store = self._controller.history
        _clear(self._history_list)
        if store is None:
            self._history_list.append(
                Adw.ActionRow(title="History is unavailable", subtitle="The index could not be opened")
            )
            return GLib.SOURCE_REMOVE

        records = store.records(query=self._search.get_text())
        stats = store.stats()
        self._stats.set_text(
            f"{stats.total_dictations} dictations · {stats.total_words} words"
            + (f" · {stats.average_wpm} wpm" if stats.average_wpm else "")
        )
        if not records:
            self._history_list.append(
                Adw.ActionRow(
                    title="Nothing here yet",
                    subtitle="Hold your dictation key and say something",
                )
            )
            return GLib.SOURCE_REMOVE

        for record in records:
            self._history_list.append(self._history_row(record))
        return GLib.SOURCE_REMOVE

    def _history_row(self, record) -> Gtk.Widget:
        text = record.display_text or "(no transcript)"
        row = Adw.ExpanderRow(title=_one_line(text), subtitle=_subtitle(record))
        if record.status in ("failed", "queuedForRetry", "cancelled"):
            chip = Gtk.Label(label=_status_label(record))
            chip.add_css_class("jot-status-chip")
            if record.status == "failed":
                chip.add_css_class("attention")
            row.add_suffix(chip)

        body = Gtk.Label(label=text, wrap=True, xalign=0, selectable=True)
        body.add_css_class("jot-transcript")
        body.set_margin_top(8)
        body.set_margin_bottom(8)
        body.set_margin_start(12)
        body.set_margin_end(12)
        row.add_row(_row_with(body))

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        actions.set_margin_bottom(8)
        actions.set_margin_start(12)
        actions.set_margin_end(12)
        if record.display_text:
            copy = Gtk.Button(label="Copy")
            copy.connect("clicked", lambda _b, text=record.display_text: _copy(text))
            actions.append(copy)
        if record.status in ("failed", "queuedForRetry", "cancelled"):
            retry = Gtk.Button(label="Retry")
            retry.add_css_class("suggested-action")
            retry.connect("clicked", lambda _b, rec=record: self._controller.retry_record(rec))
            actions.append(retry)
        delete = Gtk.Button(label="Delete")
        delete.add_css_class("destructive-action")
        delete.connect("clicked", lambda _b, rec=record: self._delete_record(rec))
        actions.append(delete)
        if record.error_message:
            detail = Gtk.Label(label=record.error_message, xalign=0, wrap=True)
            detail.add_css_class("jot-dim")
            actions.append(detail)
        row.add_row(_row_with(actions))
        return row

    def _delete_record(self, record) -> None:
        store = self._controller.history
        if store is not None:
            store.delete(record.id, remove_folder=True)

    # MARK: - Dictionary

    def _build_dictionary(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            title="Your words",
            description=(
                "Terms ride along with the audio so the model hears "
                '"Kubernetes" instead of guessing. A misspelling is corrected '
                "deterministically after the model, every time."
            ),
        )

        add_row = Adw.ActionRow(title="Add a term")
        self._term_entry = Gtk.Entry(placeholder_text="Kubernetes", valign=Gtk.Align.CENTER)
        self._wrong_entry = Gtk.Entry(placeholder_text="heard as (optional)", valign=Gtk.Align.CENTER)
        add_button = Gtk.Button(icon_name="list-add-symbolic", valign=Gtk.Align.CENTER)
        add_button.add_css_class("suggested-action")
        add_button.connect("clicked", lambda _b: self._add_term())
        add_row.add_suffix(self._term_entry)
        add_row.add_suffix(self._wrong_entry)
        add_row.add_suffix(add_button)
        group.add(add_row)

        io_row = Adw.ActionRow(title="Import / export", subtitle="CSV: term,misspelling")
        export = Gtk.Button(label="Export…", valign=Gtk.Align.CENTER)
        export.connect("clicked", lambda _b: self._export_csv())
        import_button = Gtk.Button(label="Import…", valign=Gtk.Align.CENTER)
        import_button.connect("clicked", lambda _b: self._import_csv())
        io_row.add_suffix(import_button)
        io_row.add_suffix(export)
        group.add(io_row)
        page.add(group)

        self._entries_group = Adw.PreferencesGroup(title="Entries")
        page.add(self._entries_group)
        self._dictionary_rows: list[Gtk.Widget] = []
        return page

    def _reload_dictionary(self) -> None:
        for row in self._dictionary_rows:
            self._entries_group.remove(row)
        self._dictionary_rows = []
        for entry in self._dictionary.entries():
            row = Adw.ActionRow(
                title=entry.term,
                subtitle=f"heard as “{entry.misspelling}”" if entry.misspelling else "",
            )
            star = Gtk.ToggleButton(
                icon_name="starred-symbolic" if entry.starred else "non-starred-symbolic",
                valign=Gtk.Align.CENTER,
                active=entry.starred,
                tooltip_text="Starred terms are sent first",
            )
            star.connect("toggled", lambda _b, entry_id=entry.id: self._toggle_star(entry_id))
            remove = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER)
            remove.add_css_class("flat")
            remove.connect("clicked", lambda _b, entry_id=entry.id: self._remove_term(entry_id))
            row.add_suffix(star)
            row.add_suffix(remove)
            self._entries_group.add(row)
            self._dictionary_rows.append(row)

    def _add_term(self) -> None:
        term = self._term_entry.get_text().strip()
        if not term:
            return
        if self._dictionary.add(term, self._wrong_entry.get_text().strip() or None):
            self._term_entry.set_text("")
            self._wrong_entry.set_text("")
            self._reload_dictionary()
        else:
            self._toast("That term is already in your dictionary")

    def _remove_term(self, entry_id: str) -> None:
        self._dictionary.remove(entry_id)
        self._reload_dictionary()

    def _toggle_star(self, entry_id: str) -> None:
        self._dictionary.toggle_star(entry_id)
        self._reload_dictionary()

    def _export_csv(self) -> None:
        dialog = Gtk.FileDialog(initial_name="jot-dictionary.csv")
        dialog.save(self, None, self._finish_export)

    def _finish_export(self, dialog, result) -> None:
        try:
            file = dialog.save_finish(result)
        except GLib.Error:
            return
        try:
            file.replace_contents(
                self._dictionary.export_csv().encode("utf-8"),
                None, False, Gio.FileCreateFlags.REPLACE_DESTINATION, None,
            )
            self._toast("Dictionary exported")
        except GLib.Error as error:
            self._toast(f"Export failed: {error.message}")

    def _import_csv(self) -> None:
        dialog = Gtk.FileDialog()
        dialog.open(self, None, self._finish_import)

    def _finish_import(self, dialog, result) -> None:
        try:
            file = dialog.open_finish(result)
            ok, contents, _etag = file.load_contents(None)
        except GLib.Error:
            return
        if not ok:
            return
        count = self._dictionary.import_csv(contents.decode("utf-8", "replace"))
        self._reload_dictionary()
        self._toast(f"Imported {count} term{'s' if count != 1 else ''}")

    # MARK: - Settings panes

    def _build_general(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(title="Dictation key")

        keys = list(HotkeyKey)
        model = Gtk.StringList.new([key.display_name for key in keys])
        row = Adw.ComboRow(title="Hold to talk", model=model)
        row.set_selected(keys.index(self._settings.hotkey_key))
        row.set_subtitle(self._settings.hotkey_key.caveat or "")

        def on_key_changed(combo, _param) -> None:
            key = keys[combo.get_selected()]
            self._settings.set_hotkey_key(key)
            combo.set_subtitle(key.caveat or "")

        row.connect("notify::selected", on_key_changed)
        group.add(row)
        group.add(
            self._switch_row(
                "Double-tap to lock hands-free",
                "Off by default: firm taps often exceed the hold threshold. "
                "Holding the key and tapping Space always works.",
                self._settings.double_tap_lock_enabled,
                self._settings.set_double_tap_lock,
            )
        )
        page.add(group)

        presentation = Adw.PreferencesGroup(title="Presentation")
        presentation.add(
            self._switch_row(
                "Show the resting dot",
                "A small dot at the bottom of the screen when idle. Click it to "
                "start a hands-free dictation.",
                self._settings.show_idle_indicator,
                self._settings.set_show_idle_indicator,
            )
        )
        presentation.add(
            self._switch_row(
                "Sounds", "Short earcons for start, stop, success and errors.",
                self._settings.sounds_enabled, self._settings.set_sounds_enabled,
            )
        )
        page.add(presentation)

        audio = Adw.PreferencesGroup(title="Microphone")
        sources = devices.input_devices()
        labels = ["System default"] + [device.description for device in sources]
        device_row = Adw.ComboRow(title="Input", model=Gtk.StringList.new(labels))
        current = self._settings.input_device
        if current:
            names = [device.name for device in sources]
            device_row.set_selected(names.index(current) + 1 if current in names else 0)

        def on_device_changed(combo, _param) -> None:
            index = combo.get_selected()
            self._settings.set_input_device(None if index == 0 else sources[index - 1].name)

        device_row.connect("notify::selected", on_device_changed)
        audio.add(device_row)
        page.add(audio)
        return page

    def _build_dictation(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            title="Formatting",
            description="The transcription model removes fillers and collapses "
                        "self-corrections on its own.",
        )
        group.add(
            self._switch_row(
                "Smart transcription",
                "Filler removal, self-correction collapse, spoken lists and "
                "paragraph breaks — done by the transcription model itself.",
                self._settings.smart_transcription_enabled,
                self._settings.set_smart_transcription,
            )
        )
        group.add(
            self._switch_row(
                "Match the tone of the app",
                "A second, smaller model rewrites for email vs chat vs code. "
                "Costs an extra round trip and sends the transcript text again.",
                self._settings.smart_cleanup_pass_enabled,
                self._settings.set_smart_cleanup_pass,
            )
        )
        page.add(group)

        experiments = Adw.PreferencesGroup(title="Experimental")
        experiments.add(
            self._switch_row(
                "Judge speech relative to the room",
                "Uses the measured noise floor instead of fixed thresholds. "
                "The measurements are recorded either way.",
                self._settings.experimental_noise_handling,
                self._settings.set_experimental_noise_handling,
            )
        )
        experiments.add(
            self._switch_row(
                "Use the legacy transcription endpoint",
                "An escape hatch if smart mode regresses server-side. Smart "
                "formatting is unavailable there.",
                self._settings.uses_legacy_transcribe_endpoint,
                self._settings.set_legacy_transcribe_endpoint,
            )
        )
        page.add(experiments)
        return page

    def _build_privacy(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            title="Recordings",
            description="Your audio goes from this machine straight to the Gemini "
                        "API with your key. No middleman, no account, no analytics.",
        )
        choices = ["Forever", "30 days", "7 days", "1 day", "Never keep audio"]
        values = [0, 30, 7, 1, -1]
        row = Adw.ComboRow(title="Keep audio", model=Gtk.StringList.new(choices))
        current = self._settings.audio_retention_days
        row.set_selected(values.index(current) if current in values else 2)
        row.set_subtitle("Transcripts are always kept until you delete them.")
        row.connect(
            "notify::selected",
            lambda combo, _p: self._settings.set_audio_retention_days(values[combo.get_selected()]),
        )
        group.add(row)

        where = Adw.ActionRow(
            title="Where your dictations live",
            subtitle=str(_recordings_root()),
        )
        open_button = Gtk.Button(label="Open", valign=Gtk.Align.CENTER)
        open_button.connect("clicked", lambda _b: _open_folder(_recordings_root()))
        where.add_suffix(open_button)
        group.add(where)

        danger = Adw.ActionRow(
            title="Delete all history",
            subtitle="Removes every transcript and recording. Cannot be undone.",
        )
        wipe = Gtk.Button(label="Delete all…", valign=Gtk.Align.CENTER)
        wipe.add_css_class("destructive-action")
        wipe.connect("clicked", lambda _b: self._confirm_delete_all())
        danger.add_suffix(wipe)
        group.add(danger)
        page.add(group)
        return page

    def _build_advanced(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        key_group = Adw.PreferencesGroup(
            title="Gemini API key",
            description="Get one at aistudio.google.com/apikey. It is only ever "
                        "sent to Google.",
        )
        self._key_entry = Adw.PasswordEntryRow(title="API key")
        if secrets.load_api_key():
            self._key_entry.set_text(secrets.load_api_key() or "")
        key_group.add(self._key_entry)

        self._key_status = Adw.ActionRow(title=secrets.storage_description())
        save = Gtk.Button(label="Save & check", valign=Gtk.Align.CENTER)
        save.add_css_class("suggested-action")
        save.connect("clicked", lambda _b: self._save_key())
        self._key_status.add_suffix(save)
        key_group.add(self._key_status)
        page.add(key_group)

        overrides = Adw.PreferencesGroup(
            title="Overrides",
            description="Preview models get renamed. Leave blank for the shipped defaults.",
        )
        self._endpoint_row = Adw.EntryRow(title="Endpoint")
        self._endpoint_row.set_text(self._settings.endpoint_override or "")
        self._endpoint_row.connect(
            "apply", lambda row: self._settings.set_endpoint_override(row.get_text())
        )
        self._endpoint_row.set_show_apply_button(True)
        overrides.add(self._endpoint_row)

        self._transcribe_row = Adw.EntryRow(title="Transcription model")
        self._transcribe_row.set_text(self._settings.transcribe_model_override or "")
        self._transcribe_row.set_show_apply_button(True)
        self._transcribe_row.connect(
            "apply", lambda row: self._settings.set_transcribe_model_override(row.get_text())
        )
        overrides.add(self._transcribe_row)

        self._cleanup_row = Adw.EntryRow(title="Cleanup model")
        self._cleanup_row.set_text(self._settings.cleanup_model_override or "")
        self._cleanup_row.set_show_apply_button(True)
        self._cleanup_row.connect(
            "apply", lambda row: self._settings.set_cleanup_model_override(row.get_text())
        )
        overrides.add(self._cleanup_row)
        page.add(overrides)

        diagnostics = Adw.PreferencesGroup(title="This machine")
        for title, value in _diagnostics():
            diagnostics.add(Adw.ActionRow(title=title, subtitle=value))
        page.add(diagnostics)

        gaps = advisories.wayland_advisories()
        if gaps:
            wayland = Adw.PreferencesGroup(
                title="On Wayland",
                description="Wayland does not let one app watch the keyboard or ask "
                            "what has focus. Here is what that costs, and what fixes it.",
            )
            for advisory in gaps:
                row = Adw.ActionRow(title=advisory.summary, subtitle=advisory.fix)
                row.set_title_lines(2)
                row.set_subtitle_lines(2)
                if advisory.fix:
                    copy_fix = Gtk.Button(
                        icon_name="edit-copy-symbolic",
                        valign=Gtk.Align.CENTER,
                        tooltip_text="Copy this command",
                    )
                    copy_fix.add_css_class("flat")
                    copy_fix.connect("clicked", lambda _b, fix=advisory.fix: _copy(fix))
                    row.add_suffix(copy_fix)
                    chip = Gtk.Label(label=_severity_label(advisory))
                    chip.add_css_class("jot-status-chip")
                    if advisory.severity is advisories.Severity.BLOCKING:
                        chip.add_css_class("attention")
                    row.add_prefix(chip)
                wayland.add(row)
            page.add(wayland)
        return page

    # MARK: - Helpers

    def _switch_row(self, title: str, subtitle: str, active: bool, setter) -> Adw.SwitchRow:
        row = Adw.SwitchRow(title=title, subtitle=subtitle, active=active)
        row.connect("notify::active", lambda widget, _p: setter(widget.get_active()))
        return row

    def _save_key(self) -> None:
        key = self._key_entry.get_text().strip()
        if not key:
            secrets.delete_api_key()
            self._key_status.set_title("Key removed")
            return
        in_keyring = secrets.save_api_key(key)
        self._key_status.set_title(
            "Saved to your keyring — checking…" if in_keyring
            else "Saved to a 0600 file (no keyring available) — checking…"
        )
        self._controller._runtime.spawn(self._check_key())

    async def _check_key(self) -> None:
        check = await self._controller.client.validate_key(self._settings.gemini_config.endpoint)
        if check.kind is KeyCheckKind.VALID:
            message = "Key works — you're ready to dictate"
        elif check.kind is KeyCheckKind.REJECTED:
            message = f"Google rejected this key: {check.detail or 'no detail given'}"
        else:
            message = "Couldn't reach Google to check the key — saved anyway"
        GLib.idle_add(self._key_status.set_title, message)

    def _confirm_delete_all(self) -> None:
        dialog = Adw.AlertDialog(
            heading="Delete every dictation?",
            body="All transcripts and recordings will be removed from this machine. "
                 "This cannot be undone.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("delete", "Delete everything")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect("response", self._on_delete_all_response)
        dialog.present(self)

    def _on_delete_all_response(self, _dialog, response: str) -> None:
        if response != "delete":
            return
        self._controller.delete_all_history()
        self._reload_history()
        self._toast("History deleted")

    def _toast(self, message: str) -> None:
        log.ui.info("%s", message)
        self._toasts.add_toast(Adw.Toast(title=message, timeout=3))


# MARK: - Free functions


def _children(widget) -> list:
    out = []
    child = widget.get_first_child()
    while child is not None:
        out.append(child)
        child = child.get_next_sibling()
    return out


def _clear(list_box: Gtk.ListBox) -> None:
    for child in _children(list_box):
        list_box.remove(child)


def _row_with(child) -> Gtk.ListBoxRow:
    row = Gtk.ListBoxRow(activatable=False, selectable=False)
    row.set_child(child)
    return row


def _one_line(text: str, limit: int = 90) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _subtitle(record) -> str:
    when = record.started_at
    stamp = when.strftime("%d %b, %H:%M") if isinstance(when, dt.datetime) else str(when)
    parts = [stamp]
    if record.target_app_name:
        parts.append(record.target_app_name)
    if record.duration_seconds:
        parts.append(f"{record.duration_seconds:.1f}s")
    return " · ".join(parts)


def _status_label(record) -> str:
    return {
        "failed": "Failed",
        "queuedForRetry": "Queued",
        "cancelled": "Cancelled",
        "recovered": "Recovered",
    }.get(record.status, record.status)


def _copy(text: str) -> None:
    from ..insertion import clipboard

    clipboard.set_text(text)


def _recordings_root():
    from ..core import file_layout

    return file_layout.recordings_root()


def _open_folder(path) -> None:
    Gio.AppInfo.launch_default_for_uri(f"file://{path}", None)


def _severity_label(advisory) -> str:
    return {
        advisories.Severity.BLOCKING: "blocks dictation",
        advisories.Severity.DEGRADED: "degraded",
        advisories.Severity.INHERENT: "by design",
    }[advisory.severity]


def _diagnostics() -> list[tuple[str, str]]:
    typing_ok = injector.typing_available()
    return [
        ("Session", session_type().value),
        (
            "Typing into other apps",
            "available" if typing_ok else f"missing — install {injector.typing_tool_hint()}",
        ),
        (
            "FLAC compression",
            "available" if flac.available() else "not installed — uploading WAV instead",
        ),
        ("Recordings folder", str(_recordings_root())),
    ]


def build_main_window(application, controller) -> MainWindow:
    return MainWindow(application, controller)


class OnboardingWindow(Adw.Window):
    """Four steps: key, microphone, input access, and one real dictation."""

    def __init__(self, application, controller, on_finished: Callable[[], None]) -> None:
        super().__init__(application=application, title="Welcome to Jot")
        self._controller = controller
        self._settings = SettingsStore()
        self._on_finished = on_finished
        self.set_default_size(620, 520)
        self.add_css_class("jot-window")

        self._carousel = Adw.Carousel(interactive=False, hexpand=True, vexpand=True)
        for page in (self._welcome_page(), self._key_page(), self._permissions_page(),
                     self._try_it_page()):
            self._carousel.append(page)

        indicator = Adw.CarouselIndicatorDots(carousel=self._carousel)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        header = Adw.HeaderBar()
        box.append(header)
        box.append(self._carousel)
        box.append(indicator)
        self.set_content(box)

    def _advance(self) -> None:
        index = int(self._carousel.get_position()) + 1
        if index < self._carousel.get_n_pages():
            self._carousel.scroll_to(self._carousel.get_nth_page(index), True)

    def _page(self, title: str, body: str) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        box.set_margin_top(48)
        box.set_margin_bottom(32)
        box.set_margin_start(48)
        box.set_margin_end(48)
        box.set_valign(Gtk.Align.CENTER)
        # Each page must fill the carousel, or the next one peeks in from the side
        # and the wizard reads as a horizontally scrolling list of half-pages.
        box.set_hexpand(True)
        heading = Gtk.Label(label=title, xalign=0.5, wrap=True)
        heading.add_css_class("jot-headline")
        text = Gtk.Label(label=body, xalign=0.5, wrap=True, justify=Gtk.Justification.CENTER)
        text.add_css_class("jot-dim")
        box.append(heading)
        box.append(text)
        return box

    def _welcome_page(self) -> Gtk.Widget:
        page = self._page(
            "Hold a key. Speak. It types.",
            "Jot puts polished text wherever your cursor is. Setup takes about two "
            "minutes and nothing leaves this machine except your audio, which goes "
            "straight to Google with your own API key.",
        )
        button = Gtk.Button(label="Get started", halign=Gtk.Align.CENTER)
        button.add_css_class("suggested-action")
        button.add_css_class("pill")
        button.connect("clicked", lambda _b: self._advance())
        page.append(button)
        return page

    def _key_page(self) -> Gtk.Widget:
        page = self._page(
            "Paste a Gemini API key",
            "Create one at aistudio.google.com/apikey. It is stored in your system "
            "keyring and only ever sent to Google.",
        )
        entry = Gtk.PasswordEntry(show_peek_icon=True, hexpand=True)
        status = Gtk.Label(label=secrets.storage_description(), wrap=True)
        status.add_css_class("jot-dim")

        async def check() -> None:
            result = await self._controller.client.validate_key(
                self._settings.gemini_config.endpoint
            )
            if result.kind is KeyCheckKind.VALID:
                GLib.idle_add(status.set_text, "Key works — one more step")
                GLib.idle_add(self._advance)
            elif result.kind is KeyCheckKind.REJECTED:
                GLib.idle_add(
                    status.set_text, f"Google rejected that key: {result.detail or 'try again'}"
                )
            else:
                # Never advance on a rejection; always allow past a check we could
                # not perform (a captive portal, a VPN coming up).
                GLib.idle_add(
                    status.set_text, "Couldn't reach Google — saved, you can continue"
                )
                GLib.idle_add(self._advance)

        def save(_button) -> None:
            key = entry.get_text().strip()
            if not key:
                status.set_text("Paste a key first")
                return
            secrets.save_api_key(key)
            status.set_text("Checking…")
            self._controller._runtime.spawn(check())

        save_button = Gtk.Button(label="Save and continue", halign=Gtk.Align.CENTER)
        save_button.add_css_class("suggested-action")
        save_button.add_css_class("pill")
        save_button.connect("clicked", save)

        later = Gtk.Button(label="I'll add it later", halign=Gtk.Align.CENTER)
        later.add_css_class("flat")
        later.connect("clicked", lambda _b: self._advance())

        page.append(entry)
        page.append(status)
        page.append(save_button)
        page.append(later)
        return page

    def _permissions_page(self) -> Gtk.Widget:
        checks = []
        if not injector.typing_available():
            checks.append(f"Install {injector.typing_tool_hint()} so Jot can type for you.")
        # On Wayland the gaps are specific and each has its own command, so list
        # them rather than hand-waving at "permissions".
        checks.extend(item.one_line for item in advisories.wayland_advisories())
        body = (
            "\n\n".join(checks)
            if checks
            else "Everything Jot needs is already installed on this machine."
        )
        page = self._page("One check", body)
        button = Gtk.Button(label="Continue", halign=Gtk.Align.CENTER)
        button.add_css_class("suggested-action")
        button.add_css_class("pill")
        button.connect("clicked", lambda _b: self._advance())
        page.append(button)
        return page

    def _try_it_page(self) -> Gtk.Widget:
        key = self._settings.hotkey_key.display_name
        page = self._page(
            "Try it once",
            f"Click into any text field, hold {key}, and say:\n\n"
            "“let's meet at 1pm — actually, no, make it 2pm”\n\n"
            "Jot writes “Let's meet at 2pm.” That is the whole pitch.",
        )
        done = Gtk.Button(label="Done", halign=Gtk.Align.CENTER)
        done.add_css_class("suggested-action")
        done.add_css_class("pill")

        def finish(_button) -> None:
            self._settings.set_has_completed_onboarding(True)
            self._on_finished()
            self.close()

        done.connect("clicked", finish)
        page.append(done)
        return page
