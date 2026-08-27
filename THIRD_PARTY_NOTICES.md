# Third-party notices

## Fonts

### Google Sans Flex
- File: `jot/resources/fonts/GoogleSansFlex/GoogleSansFlex-Regular.ttf` (variable font)
- Copyright: Google LLC / Font Bureau (David Berlow)
- License: SIL Open Font License 1.1 — see `jot/resources/fonts/GoogleSansFlex/OFL-GoogleSansFlex.txt`
- Source: served via Google Fonts (fonts.google.com/specimen/Google+Sans+Flex); binary
  pinned in-repo. The font is used unmodified (the OFL Reserved Font Name clause
  requires renaming if modified). Registered with fontconfig for this process only,
  so a user's system font set is untouched.

### Google Sans Code
- File: `jot/resources/fonts/GoogleSansCode/GoogleSansCode-VF.ttf` (variable font, v7.001)
- Copyright: Google LLC
- License: SIL Open Font License 1.1 — see `jot/resources/fonts/GoogleSansCode/OFL-GoogleSansCode.txt`
- Source: github.com/googlefonts/googlesans-code (release v7.001), unmodified.

## Sounds

None — no third-party audio ships in this app. The earcons are original works,
synthesized from scratch by `scripts/generate-earcons.py` (sine fundamentals plus
soft harmonics; no samples, no recorded material) and covered by this
repository's Apache 2.0 license. See `jot/resources/sounds/ATTRIBUTION.md`.

## Python dependencies

| Package | License | Why |
|---|---|---|
| [PyGObject](https://gitlab.gnome.org/GNOME/pygobject) | LGPL-2.1-or-later | GTK4, libadwaita and D-Bus bindings |
| [python-xlib](https://github.com/python-xlib/python-xlib) | LGPL-2.1-or-later | XRecord key watching, window placement |
| [python-evdev](https://github.com/gvalkov/python-evdev) | BSD-3-Clause | key watching on Wayland |
| [httpx](https://github.com/encode/httpx) | BSD-3-Clause | the Gemini transport |
| [NumPy](https://github.com/numpy/numpy) | BSD-3-Clause | RMS metering on the capture thread |
| [SecretStorage](https://github.com/mitya57/secretstorage) | BSD-3-Clause | the API key in the system keyring |

GTK4 and libadwaita themselves are LGPL-2.1-or-later and come from the
distribution, not from this repository.

## External programs

Invoked as subprocesses, never linked or bundled: `parec` / `pw-record`
(PulseAudio / PipeWire), `pactl`, `flac`, `xdotool`, `ydotool`, `xclip`,
`wl-copy` / `wl-paste`, and one of `pw-play` / `paplay` / `aplay` for earcons.
Each keeps its own license and is installed by the user's package manager.

## Upstream

The engine logic is ported from
[google-gemini/jot-gemini-transcribe-macOS](https://github.com/google-gemini/jot-gemini-transcribe-macOS),
Copyright 2026 Google LLC, Apache 2.0. See [NOTICE](NOTICE) for what was carried
over, what was rebuilt, and where behaviour differs.

## Trademarks

"Google", the Google logo, the Gemini spark, and related marks are trademarks of
Google LLC. This repository ships no Google logo assets; the app icon is an
original work.
