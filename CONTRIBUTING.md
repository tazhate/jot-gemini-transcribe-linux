# Contributing

Bug reports, fixes and features are welcome through pull requests.

This is a community fork. It carries no Contributor License Agreement — the
upstream Google project does, and if your change belongs there rather than here,
send it to
[google-gemini/jot-gemini-transcribe-macOS](https://github.com/google-gemini/jot-gemini-transcribe-macOS)
and sign theirs. Everything Linux-specific belongs here.

## Before you open an issue

Run `jot doctor` and paste its output. It reports the session type, which key
backend is in use, whether typing and clipboard tools are installed, and where
recordings live. Most reports resolve to one missing package, and that output
names it.

For anything about a dictation going wrong, `JOT_LOG=debug jot` prints the state
machine transitions. Transcript text never appears in the logs, so you can paste
them without redacting.

## The shape of the codebase

Nothing in `jot/core`, `jot/storage` or `jot/transcription` may import GTK, X11,
evdev or the network. That boundary is what lets the whole session lifecycle run
under pytest with fakes — no microphone, no display, no API key. Keep it.

- `jot/core` — the engine. Pure logic, injectable seams, exhaustively tested.
- `jot/audio`, `jot/input`, `jot/insertion`, `jot/platform` — everything that
  touches the machine, behind interfaces the core talks to.
- `jot/ui` — GTK4 only. Never blocks; never reaches into the coordinator directly.

Two loops share the process: GTK owns the main thread, asyncio owns one of its
own. `jot/ui/runtime.py` is the only place they may see each other. If you find
yourself calling `GLib.idle_add` or `call_soon_threadsafe` anywhere else, the
call belongs there instead.

## Running things

```bash
python3 -m pytest -q        # the full suite, headless, about two seconds
ruff check jot tests        # must be clean
jot doctor
JOT_LOG=debug jot
```

The CI runs the suite on Python 3.12 and 3.13, lints, and separately imports
every UI module under xvfb — that last job exists to catch GTK typos the headless
tests never reach.

## Changing constants

Several files hold numbers that were tuned against real dictations and carry
comments explaining what breaks when they move: the level curve in
`jot/core/audio_level.py`, the thresholds in `jot/core/coordinator.py`, the gate
ratios in `jot/transcription/validation_gate.py`, and the cleanup prompt in
`jot/transcription/prompt.py`.

A wrong constant in any of them loses words silently, which is the one failure
this project takes seriously. Changing one means running the eval set and saying
in the PR what moved and why. "It felt better" is not enough; a recording where
the old value dropped a word is.

## Adding a per-app quirk

`jot/insertion/quirks.py` keys on WM_CLASS, lowercased. Find yours with:

```bash
xprop WM_CLASS      # then click the window
```

On Wayland, ask your compositor — `lg` on GNOME, `qdbus` on KDE — or check the
app's desktop file.

## Style

Match the surrounding code. Comments explain *why*, not *what*; the upstream
codebase is unusually good about this and the port keeps that habit. If a line
exists because of a specific bug, say which one.
