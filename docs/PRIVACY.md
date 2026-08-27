# Privacy

Jot is a dictation tool that sends your voice to Google. That is the one thing it
does that leaves your machine, and this page says exactly what that means.

## What leaves this machine

One host: `generativelanguage.googleapis.com`, or whatever endpoint you pin in
Settings → Advanced.

Per dictation, Jot sends:

- the audio, as FLAC (or WAV when `flac` is not installed)
- your Dictionary terms, as `custom_vocabulary`, so the recogniser spells your
  jargon right
- your API key, in the `x-goog-api-key` header - never in a query string, because
  those end up in proxy logs

If you turn on tone matching in Settings → Dictation, the transcript text is sent
a second time to the cleanup model, along with your Dictionary terms and spelling
hints. That setting is off by default and costs an extra round trip.

Nothing else. No account, no telemetry, no crash reporting, no analytics, no
usage counts. There is no Jot server to send them to.

## What stays here

Everything else, under `~/.local/share/jot/recordings`, one folder per dictation:

- `audio.wav` - the recording, kept for as long as Settings → Privacy says
  (7 days by default, or never)
- `meta.json` - timestamps, the window you dictated into, the transcript, the
  measured room noise, any error
- `history.sqlite` - an index over those folders, so search is fast. The folders
  are the source of truth; delete one and the row disappears on next launch.

Settings live in `~/.config/jot/settings.json`. Your Dictionary lives next to it
in `dictionary.json`. Both are plain files you can read, edit or delete.

## Your API key

Stored in the system keyring through the Secret Service API - gnome-keyring,
KWallet and KeePassXC all implement it.

If no keyring is available (a headless box, a bare tty, a locked keyring), Jot
falls back to `~/.config/jot/api-key` with mode 0600 and says so plainly in
Settings → Advanced rather than implying a security property your machine is not
providing. If that file ever becomes readable by other users, Jot logs a warning
with the `chmod` to fix it.

## What Jot never does

- No keystroke logging. The key backends classify each event into one of four
  buckets - the dictation key, Escape, Space, or something else - and keep no
  history. On Wayland the evdev reader can see every key you press; it is
  deliberately written so that nothing but that classification happens.
- No screenshots, no screen reading, no clipboard monitoring. The clipboard is
  read once per paste, to put your own content back afterwards.
- No transcript text in the logs. `JOT_LOG=debug` logs lengths and shapes, never
  words.

## Deleting things

Settings → Privacy → Delete all history removes every transcript and recording,
including the ones History hides (silent sessions, short cancels), and forgets
the paste-last buffer. It spares only the dictation currently in flight.

Deleting a single row from History removes its folder with it.

To remove Jot entirely:

```bash
systemctl --user disable --now jot
rm -rf ~/.local/share/jot ~/.config/jot
rm -f ~/.local/bin/jot ~/.local/share/applications/com.github.tazhate.Jot.desktop
rm -f ~/.config/systemd/user/jot.service
```

Your API key also lives in the keyring; remove it with your keyring manager, or
clear the field in Settings → Advanced before uninstalling.

## Google's side

What Google does with the audio is governed by the
[Gemini API terms](https://ai.google.dev/gemini-api/terms) for the key you paste,
and the free tier and paid tier differ on this. Read them - Jot has no influence
over that half, and cannot promise anything about it.
