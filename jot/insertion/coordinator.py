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

"""The insertion ladder, with the two guards that fix the most-reported bugs of
every tool in this category:

  guard 1: the focused window changed since dictation started -> NEVER paste
           blind (text goes to the clipboard; the HUD offers it — F17)
  guard 2: a password prompt has the keyboard -> refuse entirely, no clipboard
           leak (F18)

  tier 1: type the text directly (no clipboard involved)
  tier 2: clipboard + the app's paste chord, with a guarded restore
  tier 3: text left on the clipboard, visible hint

macOS put the Accessibility API on tier 1 because it inserts without touching the
keyboard at all. Linux has no cross-toolkit equivalent — AT-SPI can read a text
field but cannot reliably write to one outside GTK — so tier 1 here is synthetic
typing, which shares the property that matters: the user's clipboard is never
touched.

Tier 1 is skipped for multi-line text in every app, not just terminals. A newline
typed into a chat box sends the message half-finished, and typed into a shell it
runs the command. Multi-line transcripts go straight to paste.
"""

from __future__ import annotations

import asyncio

from ..core import log
from ..core.services import DictationContext, InsertionOutcome
from ..platform import focus, secure_input
from . import clipboard, injector, quirks

#: How long the transcript stays on the clipboard before the user's own content
#: goes back. Slow apps read the clipboard late; a too-early restore pastes the
#: user's OLD clipboard.
RESTORE_DELAY = 1.0
#: Long transcripts are slow to type character by character — a 400-character
#: dictation at 12ms/char is nearly five seconds of visible typing. Above this,
#: paste is simply the better experience.
MAX_TYPED_CHARACTERS = 240


class InsertionCoordinator:
    def __init__(self) -> None:
        self._restore_task: asyncio.Task | None = None

    async def insert(self, text: str, context: DictationContext) -> InsertionOutcome:
        # Guard 2: a password prompt is up — the transcript stays in History only.
        if secure_input.is_active():
            log.insertion.warning("password prompt active at insert time — refusing "
                                  "(text in History only)")
            return InsertionOutcome.BLOCKED_SECURE_FIELD

        # Guard 1: is the user still where they started dictating?
        if focus.focus_changed_since(context):
            log.insertion.info("focus changed since key-down — no blind paste")
            self._copy_only(text)
            return InsertionOutcome.FRONTMOST_CHANGED

        # Tier 1: type it. Skipped when the text has newlines (they would submit or
        # execute), when the app is known to eat synthetic keys, or when the text
        # is long enough that typing would be visibly slow.
        if self._should_type(text, context):
            if await asyncio.to_thread(injector.type_text, text):
                log.insertion.info("typed directly")
                return InsertionOutcome.INSERTED
            log.insertion.info("typing rejected — falling through to paste")

        # Guard 1 re-check: the typing attempt can take a while, and an alt-tab in
        # that window would land the paste in the wrong app.
        if focus.focus_changed_since(context):
            log.insertion.info("focus changed during the typing attempt — no blind paste")
            self._copy_only(text)
            return InsertionOutcome.FRONTMOST_CHANGED

        # Tier 2: guarded paste. Note that success here means the chord was SENT —
        # there is no delivery receipt for synthetic input on X11 or Wayland (the
        # industry-wide floor; the text also stays recoverable in History).
        if await self._paste(text, context):
            log.insertion.info("paste chord sent (delivery is best-effort)")
            return InsertionOutcome.INSERTED

        # Tier 3: clipboard floor.
        self._copy_only(text)
        return InsertionOutcome.FELL_BACK_TO_CLIPBOARD

    # MARK: - Tiers

    @staticmethod
    def _should_type(text: str, context: DictationContext) -> bool:
        if not injector.typing_available():
            return False
        if "\n" in text or "\r" in text:
            return False
        if len(text) > MAX_TYPED_CHARACTERS:
            return False
        return not quirks.prefers_paste(context.target_app_id)

    async def _paste(self, text: str, context: DictationContext) -> bool:
        if not clipboard.available():
            log.insertion.error("no clipboard tool — install %s", clipboard.missing_tool_hint())
            return False
        if self._restore_task is not None:
            self._restore_task.cancel()
            self._restore_task = None

        snapshot = await asyncio.to_thread(clipboard.snapshot)
        if not await asyncio.to_thread(clipboard.set_text, text):
            return False

        chord = quirks.paste_shortcut(context.target_app_id)
        if not await asyncio.to_thread(injector.press_chord, chord):
            # Leave the text on the clipboard — it is the fallback content.
            return False

        # The restore runs in the background so the session is not pinned in
        # "inserting" for a second after the text visibly landed — the next
        # dictation's begin was silently rejected in exactly that window.
        self._restore_task = asyncio.get_running_loop().create_task(
            self._restore_later(snapshot, text)
        )
        return True

    async def _restore_later(self, snapshot: clipboard.ClipboardSnapshot, ours: str) -> None:
        try:
            await asyncio.sleep(RESTORE_DELAY)
        except asyncio.CancelledError:
            return
        # Restore only if nothing else touched the clipboard since our write. A
        # user copy mid-flight wins — putting their old content back over the thing
        # they just copied is worse than leaving a transcript behind.
        current = await asyncio.to_thread(clipboard.read_text)
        if current is not None and current.strip() != ours.strip():
            log.insertion.debug("clipboard changed since the paste — leaving it alone")
            return
        await asyncio.to_thread(clipboard.restore, snapshot)

    @staticmethod
    def _copy_only(text: str) -> None:
        """Puts text on the clipboard WITHOUT restore — the tier-3 floor and the
        focus-changed path ("Copied — press Ctrl+V")."""
        clipboard.set_text(text)
