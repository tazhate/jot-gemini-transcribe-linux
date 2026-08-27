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

"""The tray icon — the Linux stand-in for the macOS menu bar item.

Implemented as a StatusNotifierItem plus a com.canonical.dbusmenu, both spoken
directly over D-Bus, because the obvious shortcut is closed: libappindicator is a
GTK3 library, GTK3 and GTK4 cannot coexist in one process, and this app is GTK4.
The protocol underneath is what every tray host actually consumes — GNOME's
AppIndicator extension, KDE's system tray, xfce4-statusnotifier, waybar — so
talking it directly costs a few hundred lines and buys the whole matrix.

The status line is load-bearing: it is where "add your API key" and "grant input
access" live, so it must never be left on a construction placeholder.
"""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum

from gi.repository import Gio, GLib

from ..core import log

_SNI_IFACE = "org.kde.StatusNotifierItem"
_WATCHER_NAME = "org.kde.StatusNotifierWatcher"
_WATCHER_PATH = "/StatusNotifierWatcher"
_MENU_IFACE = "com.canonical.dbusmenu"
_ITEM_PATH = "/StatusNotifierItem"
_MENU_PATH = "/MenuBar"


class VisualState(Enum):
    IDLE = "audio-input-microphone-symbolic"
    LISTENING = "audio-input-microphone-high-symbolic"
    PROCESSING = "content-loading-symbolic"
    #: Key or permission problems persist beyond the toast — the icon carries the
    #: attention state until resolved.
    ATTENTION = "dialog-warning-symbolic"


_SNI_XML = f"""
<node>
  <interface name="{_SNI_IFACE}">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
    <signal name="NewIcon"/>
    <signal name="NewStatus"><arg type="s"/></signal>
    <signal name="NewToolTip"/>
  </interface>
</node>
"""

_MENU_XML = f"""
<node>
  <interface name="{_MENU_IFACE}">
    <property name="Version" type="u" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" name="parentId" direction="in"/>
      <arg type="i" name="recursionDepth" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="u" name="revision" direction="out"/>
      <arg type="(ia{{sv}}av)" name="layout" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="a(ia{{sv}})" name="properties" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="name" direction="in"/>
      <arg type="v" name="value" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="eventId" direction="in"/>
      <arg type="v" name="data" direction="in"/>
      <arg type="u" name="timestamp" direction="in"/>
    </method>
    <method name="AboutToShow">
      <arg type="i" name="id" direction="in"/>
      <arg type="b" name="needUpdate" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg type="a(ia{{sv}})"/><arg type="a(ias)"/>
    </signal>
    <signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
  </interface>
</node>
"""


class _MenuEntry:
    __slots__ = ("id", "label", "action", "enabled", "separator")

    def __init__(self, entry_id: int, label: str | None, action: str | None,
                 enabled: bool = True, separator: bool = False) -> None:
        self.id = entry_id
        self.label = label
        self.action = action
        self.enabled = enabled
        self.separator = separator


class Tray:
    def __init__(
        self,
        on_dictate: Callable[[], None],
        on_history: Callable[[], None],
        on_dictionary: Callable[[], None],
        on_settings: Callable[[], None],
        on_paste_last: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> None:
        self._callbacks = {
            "dictate": on_dictate,
            "history": on_history,
            "dictionary": on_dictionary,
            "settings": on_settings,
            "paste": on_paste_last,
            "quit": on_quit,
        }
        self._icon = VisualState.IDLE
        self._status_text = "Starting up…"
        self._revision = 1
        self._bus: Gio.DBusConnection | None = None
        self._name_id: int | None = None
        self._registrations: list[int] = []
        #: The node info must outlive the registration: register_object keeps a
        #: borrowed pointer into it, and letting Python collect the parse tree is
        #: a use-after-free waiting for the first method call.
        self._node_infos: list[Gio.DBusNodeInfo] = []
        self._entries = self._build_entries()

    # MARK: - Lifecycle

    def start(self) -> bool:
        """Returns whether a tray host accepted the item."""
        try:
            self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as error:
            log.ui.warning("no session bus — no tray icon: %s", error)
            return False

        try:
            self._publish(_SNI_XML, _ITEM_PATH, self._sni_call, self._sni_property)
            self._publish(_MENU_XML, _MENU_PATH, self._menu_call, self._menu_property)
        except GLib.Error as error:
            log.ui.warning("could not export the tray interfaces: %s", error)
            return False

        unique = self._bus.get_unique_name()
        self._name_id = Gio.bus_own_name_on_connection(
            self._bus,
            f"org.kde.StatusNotifierItem-{GLib.get_monotonic_time() % 100000}-1",
            Gio.BusNameOwnerFlags.NONE,
            None,
            None,
        )
        try:
            self._bus.call_sync(
                _WATCHER_NAME, _WATCHER_PATH, _WATCHER_NAME, "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (unique,)), None, Gio.DBusCallFlags.NONE, 3000, None,
            )
        except GLib.Error as error:
            log.ui.warning(
                "no StatusNotifierWatcher on the bus (%s). On GNOME install the "
                "AppIndicator extension: sudo apt install gnome-shell-extension-appindicator",
                error.message,
            )
            return False
        log.ui.info("tray item registered")
        return True

    def stop(self) -> None:
        if self._bus is None:
            return
        for registration in self._registrations:
            self._bus.unregister_object(registration)
        self._registrations = []
        if self._name_id is not None:
            Gio.bus_unown_name(self._name_id)
            self._name_id = None

    def _publish(self, xml: str, path: str, on_call, on_get) -> None:
        assert self._bus is not None
        node_info = Gio.DBusNodeInfo.new_for_xml(xml)
        self._node_infos.append(node_info)
        registration = self._bus.register_object(
            path, node_info.interfaces[0], on_call, on_get, None
        )
        self._registrations.append(registration)

    # MARK: - Public surface

    def set_visual_state(self, state: VisualState) -> None:
        if state is self._icon:
            return
        self._icon = state
        self._emit(_ITEM_PATH, _SNI_IFACE, "NewIcon", None)

    def set_status_line(self, text: str) -> None:
        if text == self._status_text:
            return
        self._status_text = text
        self._entries = self._build_entries()
        self._revision += 1
        self._emit(_MENU_PATH, _MENU_IFACE, "LayoutUpdated",
                   GLib.Variant("(ui)", (self._revision, 0)))
        self._emit(_ITEM_PATH, _SNI_IFACE, "NewToolTip", None)

    def _emit(self, path: str, interface: str, signal: str, params) -> None:
        if self._bus is None:
            return
        try:
            self._bus.emit_signal(None, path, interface, signal, params)
        except GLib.Error as error:
            log.ui.debug("signal %s failed: %s", signal, error)

    # MARK: - StatusNotifierItem

    def _sni_property(self, _conn, _sender, _path, _iface, name):
        values = {
            "Category": GLib.Variant("s", "ApplicationStatus"),
            "Id": GLib.Variant("s", "jot"),
            "Title": GLib.Variant("s", "Jot"),
            "Status": GLib.Variant(
                "s", "NeedsAttention" if self._icon is VisualState.ATTENTION else "Active"
            ),
            "IconName": GLib.Variant("s", self._icon.value),
            "AttentionIconName": GLib.Variant("s", VisualState.ATTENTION.value),
            "OverlayIconName": GLib.Variant("s", ""),
            "ToolTip": GLib.Variant(
                "(sa(iiay)ss)", (self._icon.value, [], "Jot", self._status_text)
            ),
            "ItemIsMenu": GLib.Variant("b", True),
            "Menu": GLib.Variant("o", _MENU_PATH),
        }
        return values.get(name)

    def _sni_call(self, _conn, _sender, _path, _iface, method, _params, invocation) -> None:
        if method in ("Activate", "SecondaryActivate"):
            # A left click on the icon starts a hands-free dictation — the same
            # gesture the resting dot offers.
            self._callbacks["dictate"]()
        invocation.return_value(None)

    # MARK: - dbusmenu

    def _build_entries(self) -> list[_MenuEntry]:
        return [
            _MenuEntry(1, self._status_text, None, enabled=False),
            _MenuEntry(2, None, None, separator=True),
            _MenuEntry(3, "Start dictating (hands-free)", "dictate"),
            _MenuEntry(4, None, None, separator=True),
            _MenuEntry(5, "History…", "history"),
            _MenuEntry(6, "Dictionary…", "dictionary"),
            _MenuEntry(7, "Paste last transcript", "paste"),
            _MenuEntry(8, None, None, separator=True),
            _MenuEntry(9, "Settings…", "settings"),
            _MenuEntry(10, "Quit Jot", "quit"),
        ]

    def _menu_property(self, _conn, _sender, _path, _iface, name):
        values = {
            "Version": GLib.Variant("u", 3),
            "Status": GLib.Variant("s", "normal"),
            "TextDirection": GLib.Variant("s", "ltr"),
            "IconThemePath": GLib.Variant("as", []),
        }
        return values.get(name)

    def _menu_call(self, _conn, _sender, _path, _iface, method, params, invocation) -> None:
        if method == "GetLayout":
            invocation.return_value(
                GLib.Variant("(u(ia{sv}av))", (self._revision, self._layout()))
            )
        elif method == "GetGroupProperties":
            ids = params.unpack()[0]
            wanted = [entry for entry in self._entries if not ids or entry.id in ids]
            invocation.return_value(
                GLib.Variant(
                    "(a(ia{sv}))",
                    ([(entry.id, self._properties(entry)) for entry in wanted],),
                )
            )
        elif method == "GetProperty":
            entry_id, name = params.unpack()
            entry = next((item for item in self._entries if item.id == entry_id), None)
            properties = self._properties(entry) if entry else {}
            invocation.return_value(
                GLib.Variant("(v)", (properties.get(name, GLib.Variant("s", "")),))
            )
        elif method == "Event":
            entry_id, event_id, _data, _timestamp = params.unpack()
            if event_id == "clicked":
                self._activate(entry_id)
            invocation.return_value(None)
        elif method == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
        else:
            invocation.return_value(None)

    def _layout(self):
        children = [
            GLib.Variant("(ia{sv}av)", (entry.id, self._properties(entry), []))
            for entry in self._entries
        ]
        root_properties = {"children-display": GLib.Variant("s", "submenu")}
        return (0, root_properties, children)

    @staticmethod
    def _properties(entry: _MenuEntry) -> dict:
        if entry.separator:
            return {"type": GLib.Variant("s", "separator")}
        return {
            "label": GLib.Variant("s", entry.label or ""),
            "enabled": GLib.Variant("b", entry.enabled),
            "visible": GLib.Variant("b", True),
        }

    def _activate(self, entry_id: int) -> None:
        entry = next((item for item in self._entries if item.id == entry_id), None)
        if entry is None or entry.action is None:
            return
        callback = self._callbacks.get(entry.action)
        if callback is not None:
            callback()
