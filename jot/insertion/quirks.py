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

"""Per-app insertion behaviour, keyed on WM_CLASS."""

from __future__ import annotations

#: Terminals. Two quirks at once: synthetic typing into a shell is dangerous
#: (any newline in the transcript executes what came before it), and their paste
#: shortcut is Ctrl+Shift+V because Ctrl+V is literal-next in readline and vim.
TERMINALS = {
    "org.gnome.console",
    "org.gnome.terminal",
    "gnome-terminal-server",
    "konsole",
    "org.kde.konsole",
    "xterm",
    "uxterm",
    "urxvt",
    "rxvt",
    "st",
    "alacritty",
    "org.alacritty",
    "kitty",
    "wezterm",
    "org.wezfurlong.wezterm",
    "ghostty",
    "com.mitchellh.ghostty",
    "foot",
    "footclient",
    "terminator",
    "tilix",
    "com.gexperts.tilix",
    "xfce4-terminal",
    "qterminal",
    "guake",
    "org.contourterminal.contour",
    "hyper",
    "warp",
    "dev.warp.warp",
}

#: Apps whose text areas swallow synthetic key events often enough that typing is
#: a coin flip — Electron and Java toolkits both do this under XTEST. Paste is the
#: reliable path there, so skip straight to it.
PREFERS_PASTE = {
    "slack",
    "discord",
    "vesktop",
    "teams-for-linux",
    "element",
    "signal",
    "signal-desktop",
    "code",
    "code - oss",
    "vscodium",
    "cursor",
    "windsurf",
    "obsidian",
    "notion-app",
    "spotify",
    "figma-linux",
    "jetbrains-idea",
    "jetbrains-idea-ce",
    "jetbrains-pycharm",
    "jetbrains-pycharm-ce",
    "jetbrains-goland",
    "jetbrains-webstorm",
    "jetbrains-clion",
    "jetbrains-rider",
    "jetbrains-studio",
}


def _key(app_id: str | None) -> str:
    return (app_id or "").strip().lower()


def is_terminal(app_id: str | None) -> bool:
    return _key(app_id) in TERMINALS


def paste_shortcut(app_id: str | None) -> str:
    """The chord that pastes in this app, as a human-readable label and the thing
    the injector maps to keycodes."""
    return "ctrl+shift+v" if is_terminal(app_id) else "ctrl+v"


def prefers_paste(app_id: str | None) -> bool:
    """True when typing should not even be attempted."""
    key = _key(app_id)
    return key in TERMINALS or key in PREFERS_PASTE
