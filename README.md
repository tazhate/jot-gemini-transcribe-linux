<div align="center">

<img src="packaging/jot.svg" width="128" alt="Jot">

# Jot for Linux

**Hold a key. Speak. It types.**

Smart dictation that puts polished text wherever your cursor is, powered by
[Gemini 3.5 Transcribe](https://ai.google.dev/gemini-api/docs/models/gemini-3.5-transcribe).

<sub>A Linux rewrite of [google-gemini/jot-gemini-transcribe-macOS](https://github.com/google-gemini/jot-gemini-transcribe-macOS)
by [Ammaar Reshi](https://x.com/ammaar) · Apache 2.0</sub>

</div>

This is not an officially supported Google product, and it is not affiliated with
the upstream project beyond the license.

---

## What it is

Hold `Right Ctrl`, say the thing, let go. A moment later your words are in the
app you were already using - punctuated, filler words removed, cleaned up. No
window to switch to, no transcript to copy, no account to make.

It is deliberately small: a tray icon, a pill at the bottom of the screen while
you talk, and a History window that proves nothing was ever lost.

## The three gestures

| Gesture | What happens |
| --- | --- |
| **Hold `Right Ctrl`** | Records while held. Release and the text lands at your cursor. |
| **`Right Ctrl` + tap `Space`** | Hands-free: keeps recording after you let go. Tap the key to finish. |
| **`Esc`** | Cancels. Anything over 10 seconds is still kept in History. |

The key is rebindable in Settings → General. macOS Jot used `fn`; Linux never
sees that key, because laptop firmware handles it internally and no scancode ever
reaches X11 or evdev. Right Ctrl is the closest equivalent: a bare modifier
nothing binds by default, on every layout, held the same way.

## What makes it different

**It follows a change of mind.** Say *"let's meet at 1pm - actually, no, make it
2pm"* and Jot writes **"Let's meet at 2pm."** That is the whole pitch.

**It never loses your words.** Audio goes to disk from the first millisecond, so
a crash, a `kill -9`, or a flat battery costs you nothing. The WAV header is
written before the first sample with streaming sizes, which means an interrupted
recording still opens in ffmpeg instead of reading as an empty file; recovery
patches the real sizes back in on next launch. Offline, dictations queue and land
when NetworkManager says you are back. Release the key mid-word and it keeps
listening until you actually stop.

**Private by architecture.** Your voice goes from this machine straight to the
Gemini API with *your* key. No middleman server, no account, no analytics, no
keystroke logging. One network host, and you can read every line of the code that
talks to it. See [docs/PRIVACY.md](docs/PRIVACY.md).

**Your jargon, spelled right.** Names and product terms go in the Dictionary and
ride along with the audio, so the model hears "Kubernetes" instead of guessing
"cooper netties". Corrected at the source, not patched afterwards. Tone matching
for email vs chat vs terminal is available too, in Settings → Dictation, keyed on
WM_CLASS rather than the bundle identifiers the macOS build used.

## Install

Ubuntu 24.04 or newer, Fedora 40+, Arch. Python 3.12+.

```bash
git clone https://github.com/tazhate/jot-gemini-transcribe-linux
cd jot-gemini-transcribe-linux
./install.sh
```

The script installs into a virtualenv under `~/.local/share/jot`, links `jot`
into `~/.local/bin`, drops a desktop entry and a systemd user unit, and then runs
`jot doctor` so you can see what is still missing. It never runs `sudo` for you -
if a package is missing it prints the command and stops.

Then run `jot`, paste a Gemini API key from
[Google AI Studio](https://aistudio.google.com/apikey), and hold the key.

To start it at every login:

```bash
systemctl --user enable --now jot
```

### What it needs

| | X11 | Wayland |
| --- | --- | --- |
| Watching the key | XRecord extension (standard) | `/dev/input` via the `input` group |
| Typing text | `xdotool` | `ydotool` plus its daemon |
| Clipboard | `xclip` | `wl-clipboard` |
| Pill placement | works | needs `gtk4-layer-shell` |
| Tray icon | StatusNotifier host - on GNOME, the AppIndicator extension | same |

`flac` is optional. Without it the audio uploads as WAV, which is roughly twice
the bytes and no other difference.

If any of that is missing, Jot says so rather than failing quietly at the moment
you are mid-sentence: `jot doctor` lists every gap with the command that fixes
it, the tray status line carries the blocking one, and the pill says it once at
launch. On Wayland the list is specific - group membership, the ydotool daemon,
layer-shell - and Settings → Advanced keeps it visible with a copy button per
command.

No tray icon? On GNOME the AppIndicator extension is usually installed and just
switched off, so the advice is `gnome-extensions enable
ubuntu-appindicators@ubuntu.com` rather than an install. Either way the windows
stay reachable:

```bash
jot settings
jot history
jot dictionary
```

Those talk to the copy already running, so they open a window instead of
starting a second Jot.

**Cost:** you pay Google for what you dictate at
[Gemini API pricing](https://ai.google.dev/pricing). A free tier exists and a
typical dictation is a few seconds of audio. Jot itself is free and has no
account.

## X11 or Wayland

X11 is the better experience today, and it is worth saying why rather than
burying it.

Wayland deliberately forbids one client from watching another's input or asking
what window has focus. Both are load-bearing here. On X11 the never-blind-paste
guard compares the focused window at key-down with the one at insert time, so a
dictation cannot land in the window you alt-tabbed to. On Wayland that comparison
cannot be made at all, so the guard degrades to "proceed" - alt-tab mid-dictation
and the text may land in the wrong place. Password prompts are the same story: on
X11 an exclusive keyboard grab is a reliable signal that something is asking for
a secret, and Jot refuses to record over it. On Wayland there is no such signal.

Neither backend intercepts keys. macOS Jot ran an event tap and could swallow the
keystroke it had claimed, so `Esc` cancelled without also reaching the app, and
the `Space` of a Space-lock typed nothing. XRecord and evdev both hand over a
copy of the stream and can suppress nothing. Doing better would mean grabbing the
whole keyboard and replaying every keystroke through a virtual device - a much
larger blast radius than a dictation tool has any business having. So `Esc`
cancels and also reaches your app, and the Space-lock arrives as Ctrl+Space,
which types nothing in almost every program.

## How it works

```
key down ─▶ capture (WAV on disk from t=0) ─▶ key up ─▶ FLAC ─▶ Gemini transcribe
                                                                      │
   cursor ◀─ insert (type → paste → clipboard) ◀─ [validate ◀─ tone] ─┘
                                                (optional, off by default)
                                                      │
                                                History (SQLite)
```

A few decisions worth knowing about:

- **The mic drains one buffer past the stop**, because the recorder only delivers
  whole ~100ms chunks and tearing down immediately threw away the tail of the
  last word.
- **Insertion is a ladder**: type the text directly (no clipboard involved), then
  a guarded paste that restores your clipboard afterwards, then a "copied - press
  Ctrl+V" chip. Multi-line transcripts skip typing entirely: a newline typed into
  a chat box sends the message half-finished, and typed into a shell it runs the
  command. Terminals get Ctrl+Shift+V, because Ctrl+V is literal-next in readline
  and vim.
- **A validation gate** guards the optional tone pass, catching the classic
  failure where the model *answers* your audio instead of transcribing it, and
  falls back to the raw transcript.
- **The paths that can lose words are tested.** 152 tests run headless - no
  microphone, no display, no network - which is why the failure modes above are
  exercised on every commit rather than discovered in the field.

## Development

```bash
python3 -m pytest -q      # 152 tests, no desktop needed
ruff check jot tests
jot doctor                # what this machine can and cannot do
JOT_LOG=debug jot         # watch it work
```

```
jot/
  core/          the engine: hotkey grammar, state machine, coordinator, level curve
  audio/         parec capture, streaming WAV, FLAC
  transcription/ Gemini calls, cleanup prompt, validation gate, dictionary rules
  insertion/     the type → paste → clipboard ladder, per-app quirks
  input/         XRecord and evdev key watching
  platform/      session type, focus, password-prompt detection, connectivity
  storage/       settings, dictionary, secrets, History index, retry queue
  ui/            GTK4 pill, tray, windows
packaging/       desktop entry, systemd unit, icon
docs/design/     the upstream design specs, including the failure matrix
```

Nothing in `core`, `storage` or `transcription` imports GTK, X11 or the network.
That is what makes the whole session lifecycle testable with fakes, and it is the
constraint to keep if you add to it.

## What changed from the macOS build

The engine logic is a direct port: the hold/lock/cancel grammar, the session
state machine, the level curve and its thresholds, the noise floor estimator, the
cleanup prompt, the validation gate constants, the dictionary rules, the retry
and retention policies. Same numbers, same edge cases, same comments explaining
why.

Everything that touched a macOS API was rebuilt:

| macOS | Linux |
| --- | --- |
| CGEventTap on `fn` | XRecord / evdev on Right Ctrl |
| AVAudioEngine → CAF | `parec` → streaming WAV |
| Accessibility API insertion | `xdotool` / `ydotool` typing |
| NSPasteboard with type snapshot | `xclip` / `wl-copy` with MIME snapshot |
| Keychain | Secret Service, falling back to a 0600 file |
| `IsSecureEventInputEnabled` | X11 keyboard-grab probe |
| NSWorkspace frontmost app | `_NET_ACTIVE_WINDOW` + WM_CLASS |
| GRDB | `sqlite3` |
| SwiftUI + AppKit | GTK4 + libadwaita |
| Menu bar item | StatusNotifierItem over D-Bus |
| UserDefaults | JSON under `$XDG_CONFIG_HOME` |
| NWPathMonitor | NetworkManager on D-Bus, polling otherwise |

The tray is worth one note. AppIndicator is the obvious library and it is a GTK3
one, so it cannot share a process with GTK4. Jot speaks the StatusNotifierItem
and dbusmenu protocols directly instead, which is what every tray host consumes
anyway.

## License

Apache License 2.0 - see [LICENSE](LICENSE). Bundled fonts (Google Sans Flex,
Google Sans Code) are SIL OFL 1.1. The earcons are original works under the same
Apache 2.0 license. Details in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md),
and the list of changes from upstream is in [NOTICE](NOTICE).
