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

"""The personal dictionary: terms (spelling hints fed to the recogniser and the
cleanup prompt) and explicit wrong->right rules (enforced deterministically
post-model)."""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

from ..core import file_layout, log
from ..transcription.replacement import Rule


@dataclass
class DictionaryEntry:
    #: The correct term ("Kubernetes", "Ammaar", "gRPC"). 1-60 chars.
    term: str
    #: Optional misspelling the model tends to produce ("cooper netties").
    misspelling: str | None = None
    starred: bool = False
    created_at: dt.datetime = None  # type: ignore[assignment]
    id: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            self.id = str(uuid.uuid4())
        if self.created_at is None:
            self.created_at = dt.datetime.now(dt.UTC)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "term": self.term,
            "misspelling": self.misspelling,
            "starred": self.starred,
            "createdAt": self.created_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, raw: dict) -> DictionaryEntry:
        created = raw.get("createdAt")
        try:
            when = dt.datetime.fromisoformat(created) if created else dt.datetime.now(dt.UTC)
        except ValueError:
            when = dt.datetime.now(dt.UTC)
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt.UTC)
        return cls(
            term=raw.get("term", ""),
            misspelling=raw.get("misspelling") or None,
            starred=bool(raw.get("starred", False)),
            created_at=when,
            id=raw.get("id") or str(uuid.uuid4()),
        )


class DictionaryStore:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path or (file_layout.config_root() / "dictionary.json")

    def entries(self) -> list[DictionaryEntry]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(raw, list):
            return []
        return [DictionaryEntry.from_dict(item) for item in raw if isinstance(item, dict)]

    def save(self, entries: list[DictionaryEntry]) -> None:
        path = self.path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".dictionary-", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump([entry.to_dict() for entry in entries], handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except OSError as error:
            log.session.error("dictionary write failed: %s", error)

    def add(self, term: str, misspelling: str | None = None) -> bool:
        trimmed = term.strip()
        if not 1 <= len(trimmed) <= 60:
            return False
        current = self.entries()
        if any(entry.term.lower() == trimmed.lower() for entry in current):
            return False
        current.append(DictionaryEntry(term=trimmed, misspelling=(misspelling or "").strip() or None))
        self.save(current)
        return True

    def remove(self, entry_id: str) -> None:
        self.save([entry for entry in self.entries() if entry.id != entry_id])

    def toggle_star(self, entry_id: str) -> None:
        current = self.entries()
        for entry in current:
            if entry.id == entry_id:
                entry.starred = not entry.starred
                self.save(current)
                return

    # MARK: - Pipeline inputs

    def _sorted(self) -> list[DictionaryEntry]:
        return sorted(self.entries(), key=lambda e: (not e.starred, -e.created_at.timestamp()))

    def vocabulary(self) -> list[str]:
        """Vocabulary for the recogniser and the cleanup prompt: starred first,
        then newest. Cap 100."""
        return [entry.term for entry in self._sorted()[:100]]

    def sanitized_vocabulary(self, max_bytes: int = 2_048) -> list[str]:
        """Vocabulary as it goes over the wire — the SHARED sanitizer for both the
        cleanup prompt and the transcription request's custom_vocabulary.

        Dictionary entries are user/CSV data, so newlines are stripped and each
        term capped: a crafted entry must not be able to smuggle its own
        instruction line into the prompt. Both consumers call this so they cannot
        drift apart, and a total-byte ceiling bounds the request whatever the
        per-term caps allow. Only CORRECT terms — never misspellings; biasing a
        recogniser toward "cooper netties" is actively harmful.
        """
        used = 0
        out: list[str] = []
        for term in self.vocabulary():
            clean = term.replace("\n", " ").replace("\r", " ")[:60].strip()
            if not clean:
                continue
            cost = len(clean.encode("utf-8")) + 1
            if used + cost > max_bytes:
                break  # truncate from the END: starred survive
            used += cost
            out.append(clean)
        return out

    def spellings(self) -> list[tuple[str, str]]:
        """Spelling hints for the prompt (top 10 with misspellings) — starred
        first, matching vocabulary(): "Starred words are prioritized" must be true
        for both prompt inputs, not just one."""
        pairs = [
            (entry.misspelling, entry.term)
            for entry in self._sorted()
            if entry.misspelling
        ]
        return pairs[:10]

    def replacement_rules(self) -> list[Rule]:
        """Deterministic rules for the ReplacementEngine (ALL entries with
        misspellings)."""
        return [
            Rule(wrong=entry.misspelling, right=entry.term)
            for entry in self.entries()
            if entry.misspelling
        ]

    # MARK: - CSV (data portability)

    def export_csv(self) -> str:
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(["term", "misspelling"])
        for entry in self.entries():
            writer.writerow([entry.term, entry.misspelling or ""])
        return buffer.getvalue()

    def import_csv(self, raw: str) -> int:
        """Returns the number of entries actually imported.

        Uses the stdlib CSV reader, which already handles RFC-4180 escaped quotes,
        quoted newlines and CRLF endings — the three things the hand-rolled parser
        this replaces had to be patched for twice.
        """
        rows = list(csv.reader(io.StringIO(raw)))
        # Only drop the first line when its first CELL is exactly a header word —
        # a prefix match would eat a real first entry like "terminal" from a
        # headerless file.
        if rows and rows[0] and rows[0][0].strip().lower() in ("term", "word", "phrase"):
            rows = rows[1:]

        # Batch: one load + one save. Per-row add() re-reads the whole store every
        # time — a visible hitch at the cap.
        current = self.entries()
        seen = {entry.term.lower() for entry in current}
        imported = 0
        for row in rows:
            if imported >= 1000 or not row:
                break
            term = row[0].strip()
            if not 1 <= len(term) <= 60 or term.lower() in seen:
                continue
            misspelling = row[1].strip() if len(row) > 1 and row[1].strip() else None
            current.append(DictionaryEntry(term=term, misspelling=misspelling))
            seen.add(term.lower())
            imported += 1
        if imported:
            self.save(current)
        return imported
