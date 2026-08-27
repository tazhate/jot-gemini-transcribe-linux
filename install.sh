#!/usr/bin/env bash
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

set -euo pipefail

# Installs Jot into a virtualenv under ~/.local/share/jot, drops a .desktop entry
# and an optional autostart unit, and tells you what is missing.
#
# Nothing here needs root except the package install, which is printed for you to
# run rather than run for you.

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${JOT_VENV:-$HOME/.local/share/jot/venv}"
BIN_DIR="$HOME/.local/bin"
DESKTOP_DIR="$HOME/.local/share/applications"
ICON_DIR="$HOME/.local/share/icons/hicolor/scalable/apps"
UNIT_DIR="$HOME/.config/systemd/user"

say()  { printf '\033[1m%s\033[0m\n' "$*"; }
warn() { printf '\033[33m%s\033[0m\n' "$*"; }
die()  { printf '\033[31m%s\033[0m\n' "$*" >&2; exit 1; }

# --- session -----------------------------------------------------------------

SESSION="${XDG_SESSION_TYPE:-unknown}"
if [[ -n "${WAYLAND_DISPLAY:-}" ]]; then SESSION=wayland
elif [[ -n "${DISPLAY:-}" ]]; then SESSION=x11
fi
say "Session: $SESSION"

# --- system packages ---------------------------------------------------------

# PyGObject and the GTK4 typelibs are deliberately installed from the system
# rather than pip: building them in a venv means compiling against the same GTK
# the desktop already ships, which is a lot of work to end up where you started.
REQUIRED=(python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 python3-numpy pulseaudio-utils)
case "$SESSION" in
  wayland) REQUIRED+=(ydotool wl-clipboard) ;;
  *)       REQUIRED+=(xdotool xclip) ;;
esac
OPTIONAL=(flac gnome-shell-extension-appindicator)

missing=()
if command -v dpkg-query >/dev/null 2>&1; then
  for package in "${REQUIRED[@]}"; do
    dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -q "install ok installed" || missing+=("$package")
  done
  optional_missing=()
  for package in "${OPTIONAL[@]}"; do
    dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -q "install ok installed" || optional_missing+=("$package")
  done
  if (( ${#missing[@]} )); then
    warn "Missing system packages: ${missing[*]}"
    echo "  sudo apt install ${missing[*]}"
    die "Install those first, then run this script again."
  fi
  if (( ${#optional_missing[@]} )); then
    warn "Optional, recommended: sudo apt install ${optional_missing[*]}"
    echo "  flac halves the upload size; the appindicator extension is what shows the tray icon on GNOME."
  fi
else
  warn "Not a dpkg system — make sure these are installed: ${REQUIRED[*]}"
fi

# --- virtualenv --------------------------------------------------------------

say "Installing into $VENV_DIR"
# --system-site-packages so the venv can see the distro's PyGObject and its
# typelib bindings, which pip cannot provide.
python3 -m venv --system-site-packages "$VENV_DIR"
"$VENV_DIR/bin/pip" install --quiet --upgrade pip
"$VENV_DIR/bin/pip" install --quiet "$REPO_DIR"

mkdir -p "$BIN_DIR"
ln -sf "$VENV_DIR/bin/jot" "$BIN_DIR/jot"
say "Installed: $BIN_DIR/jot"
case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) warn "$BIN_DIR is not on your PATH — add it to your shell profile." ;;
esac

# --- desktop integration -----------------------------------------------------

mkdir -p "$DESKTOP_DIR" "$ICON_DIR" "$UNIT_DIR"
install -m 644 "$REPO_DIR/packaging/jot.desktop" "$DESKTOP_DIR/com.github.tazhate.Jot.desktop"
install -m 644 "$REPO_DIR/packaging/jot.svg" "$ICON_DIR/com.github.tazhate.Jot.svg"
install -m 644 "$REPO_DIR/packaging/jot.service" "$UNIT_DIR/jot.service"
sed -i "s|@EXEC@|$VENV_DIR/bin/jot|" "$DESKTOP_DIR/com.github.tazhate.Jot.desktop" "$UNIT_DIR/jot.service"
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$DESKTOP_DIR" || true
command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -qtf "$HOME/.local/share/icons/hicolor" || true
systemctl --user daemon-reload 2>/dev/null || true

# --- input access on Wayland -------------------------------------------------

if [[ "$SESSION" == wayland ]] && ! id -nG | tr ' ' '\n' | grep -qx input; then
  warn "Wayland needs /dev/input access to see the dictation key:"
  echo "  sudo usermod -aG input $USER   # then log out and back in"
fi
if [[ "$SESSION" == wayland ]] && ! systemctl --user is-active --quiet ydotool 2>/dev/null; then
  warn "ydotool's daemon is not running — Jot cannot type without it:"
  echo "  systemctl --user enable --now ydotool"
fi

# --- report ------------------------------------------------------------------

echo
"$VENV_DIR/bin/jot" doctor || true
echo
say "Start it now:            jot"
say "Start it at every login: systemctl --user enable --now jot"
