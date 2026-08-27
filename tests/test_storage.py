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

"""History, retention, recovery, the retry queue, settings and the dictionary."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid

from conftest import FakeTranscription, offline_error

from jot.core import file_layout
from jot.core.services import TranscriptionError, TranscriptionErrorKind
from jot.core.session_meta import SessionMeta, Status
from jot.storage.dictionary import DictionaryStore
from jot.storage.history import HistoryStore
from jot.storage.recovery import RecoveryScanner
from jot.storage.retention import RetentionPolicy
from jot.storage.retry_queue import RetryOutcome, RetryQueue
from jot.storage.settings import SettingsStore


def make_session(
    status: Status = Status.INSERTED,
    started_at: dt.datetime | None = None,
    transcript: str | None = "Hello there world",
    duration: float | None = 2.0,
    error_code: str | None = None,
    with_audio: bool = True,
) -> tuple[SessionMeta, object]:
    session_id = uuid.uuid4()
    folder = file_layout.make_session_folder(session_id, started_at or dt.datetime.now())
    meta = SessionMeta(
        id=session_id, started_at=started_at or dt.datetime.now(), status=status
    )
    meta.raw_transcript = transcript
    meta.cleaned_transcript = transcript
    meta.audio_duration_seconds = duration
    meta.error_code = error_code
    meta.write(folder)
    if with_audio:
        file_layout.audio_wav(folder).write_bytes(b"\x00" * 64_000)
    return meta, folder


# MARK: - History


def test_visible_records_hide_silent_and_short_cancels():
    store = HistoryStore()
    inserted, folder = make_session()
    store.upsert(inserted, folder)
    silent, silent_folder = make_session(status=Status.SILENT, transcript=None)
    store.upsert(silent, silent_folder)
    short_cancel, cancel_folder = make_session(
        status=Status.CANCELLED, transcript=None, duration=3.0
    )
    store.upsert(short_cancel, cancel_folder)

    visible = [record.id for record in store.records()]
    assert str(inserted.id) in visible
    assert str(silent.id) not in visible
    assert str(short_cancel.id) not in visible
    # ...but every row is still indexed, so nothing becomes an invisible ghost.
    assert len(store.all_ids()) == 3


def test_long_cancels_stay_visible_for_retry():
    store = HistoryStore()
    meta, folder = make_session(status=Status.CANCELLED, transcript=None, duration=42.0)
    store.upsert(meta, folder)
    assert [record.id for record in store.records()] == [str(meta.id)]


def test_search_escapes_like_wildcards():
    store = HistoryStore()
    meta, folder = make_session(transcript="battery at 100% now")
    store.upsert(meta, folder)
    assert len(store.records(query="100%")) == 1
    assert len(store.records(query="%")) == 1
    assert len(store.records(query="99%")) == 0


def test_retryable_records_exclude_permanent_failures():
    """"tooNoisy" and bad_request must never re-upload on their own."""
    store = HistoryStore()
    for code in ("network", "timeout", "rate_limit"):
        meta, folder = make_session(status=Status.FAILED, transcript=None, error_code=code)
        store.upsert(meta, folder)
    for code in ("tooNoisy", "bad_request", "auth"):
        meta, folder = make_session(status=Status.FAILED, transcript=None, error_code=code)
        store.upsert(meta, folder)
    queued, queued_folder = make_session(status=Status.QUEUED_FOR_RETRY, transcript=None)
    store.upsert(queued, queued_folder)

    codes = {record.error_code for record in store.retryable_records()}
    assert codes == {"network", "timeout", "rate_limit", None}


def test_interrupted_records_are_the_crash_set():
    store = HistoryStore()
    for status in (Status.RECORDING, Status.RECORDED, Status.TRANSCRIBING):
        meta, folder = make_session(status=status, transcript=None)
        store.upsert(meta, folder)
    done, done_folder = make_session()
    store.upsert(done, done_folder)
    assert len(store.interrupted_records()) == 3


def test_reindex_prunes_rows_whose_folders_vanished():
    store = HistoryStore()
    meta, folder = make_session()
    store.upsert(meta, folder)
    import shutil

    shutil.rmtree(folder)
    store.reindex()
    assert store.all_ids() == []


def test_delete_all_sweeps_folders_but_spares_the_live_session():
    store = HistoryStore()
    old, old_folder = make_session()
    store.upsert(old, old_folder)
    live, live_folder = make_session(status=Status.RECORDING, transcript=None)
    store.upsert(live, live_folder)

    store.delete_all(remove_folders=True, sparing=live_folder)
    assert not old_folder.exists()
    assert live_folder.exists(), "the in-flight session must survive Delete All"


def test_stats_count_words_and_wpm():
    store = HistoryStore()
    for _ in range(4):
        meta, folder = make_session(transcript="one two three four five", duration=6.0)
        store.upsert(meta, folder)
    stats = store.stats()
    assert stats.total_dictations == 4
    assert stats.total_words == 20
    assert stats.average_wpm > 0


def test_a_corrupt_index_is_quarantined_not_fatal():
    path = file_layout.history_db()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"this is not a database")
    store = HistoryStore()  # must not raise
    meta, folder = make_session()
    store.upsert(meta, folder)
    assert len(store.records()) == 1
    assert list(path.parent.glob("*.corrupt-*.sqlite")), "the bad file is kept for forensics"


# MARK: - Retention


def test_retention_purges_old_audio_but_keeps_transcripts():
    old = dt.datetime.now() - dt.timedelta(days=30)
    meta, folder = make_session(started_at=old)
    assert RetentionPolicy(audio_retention_days=7).purge_expired_audio() == 1
    assert not file_layout.audio_wav(folder).exists()
    assert SessionMeta.read(folder).cleaned_transcript == "Hello there world"


def test_retention_zero_keeps_everything():
    meta, folder = make_session(started_at=dt.datetime.now() - dt.timedelta(days=999))
    assert RetentionPolicy(audio_retention_days=0).purge_expired_audio() == 0
    assert file_layout.audio_wav(folder).exists()


def test_never_keep_audio_purges_immediately_once_transcribed():
    meta, folder = make_session()
    assert RetentionPolicy(audio_retention_days=-1).purge_expired_audio() == 1
    assert not file_layout.audio_wav(folder).exists()


def test_transcript_less_cancels_are_retention_immune():
    """Their audio is the only artifact — History advertises "audio kept", and
    purging it would make that row a lie with a dead-end Retry."""
    old = dt.datetime.now() - dt.timedelta(days=90)
    meta, folder = make_session(
        status=Status.CANCELLED, transcript=None, duration=45.0, started_at=old
    )
    assert RetentionPolicy(audio_retention_days=7).purge_expired_audio() == 0
    assert file_layout.audio_wav(folder).exists()


# MARK: - Recovery


def test_recovery_transcribes_the_most_recent_interruption_only():
    store = HistoryStore()
    now = dt.datetime.now()
    newest, newest_folder = make_session(
        status=Status.RECORDING, transcript=None, started_at=now
    )
    older, older_folder = make_session(
        status=Status.RECORDING, transcript=None, started_at=now - dt.timedelta(minutes=5)
    )
    store.upsert(newest, newest_folder)
    store.upsert(older, older_folder)

    transcription = FakeTranscription("Recovered words.")
    scanner = RecoveryScanner(store, transcription)
    messages = []
    scanner.on_recovered = messages.append
    asyncio.run(scanner.scan_and_recover())

    assert len(transcription.calls) == 1, "quota-respectful: only the newest is re-sent"
    assert SessionMeta.read(newest_folder).status is Status.RECOVERED
    assert SessionMeta.read(older_folder).status is Status.QUEUED_FOR_RETRY
    assert messages


def test_recovery_surfaces_words_that_survived_without_audio():
    """Crashed after the transcript was stored, under "never keep audio": the WORDS
    exist and must not be buried as a no_audio_file failure."""
    store = HistoryStore()
    meta, folder = make_session(
        status=Status.TRANSCRIBING, transcript="Already transcribed.", with_audio=False
    )
    store.upsert(meta, folder)
    transcription = FakeTranscription()
    asyncio.run(RecoveryScanner(store, transcription).scan_and_recover())
    assert transcription.calls == []
    assert SessionMeta.read(folder).status is Status.RECOVERED


def test_recovery_marks_missing_audio_honestly():
    store = HistoryStore()
    meta, folder = make_session(status=Status.RECORDED, transcript=None, with_audio=False)
    store.upsert(meta, folder)
    asyncio.run(RecoveryScanner(store, FakeTranscription()).scan_and_recover())
    recovered = SessionMeta.read(folder)
    assert recovered.status is Status.FAILED
    assert recovered.error_code == "no_audio_file"


def test_recovery_queues_when_the_network_is_down():
    store = HistoryStore()
    meta, folder = make_session(status=Status.RECORDED, transcript=None)
    store.upsert(meta, folder)
    scanner = RecoveryScanner(store, FakeTranscription(error=offline_error()))
    asyncio.run(scanner.scan_and_recover())
    assert SessionMeta.read(folder).status is Status.QUEUED_FOR_RETRY


# MARK: - Retry queue


def test_drain_recovers_queued_rows():
    store = HistoryStore()
    meta, folder = make_session(status=Status.QUEUED_FOR_RETRY, transcript=None)
    store.upsert(meta, folder)
    queue = RetryQueue(store, FakeTranscription("Drained."))
    drained = []
    queue.on_drained = drained.append
    asyncio.run(queue.drain())
    assert drained == [1]
    assert SessionMeta.read(folder).status is Status.RECOVERED


def test_drain_stops_and_keeps_the_promise_on_an_account_wall():
    """Auth and daily quota apply to every remaining row: stop, keep them queued,
    say so once."""
    store = HistoryStore()
    for _ in range(3):
        meta, folder = make_session(status=Status.QUEUED_FOR_RETRY, transcript=None)
        store.upsert(meta, folder)
    error = TranscriptionError(TranscriptionErrorKind.AUTH)
    queue = RetryQueue(store, FakeTranscription(error=error))
    blocked = []
    queue.on_drain_blocked = blocked.append
    asyncio.run(queue.drain())

    assert len(blocked) == 1, "the user is told once, not once per row"
    assert all(record.status == "queuedForRetry" for record in store.retryable_records())


def test_drain_marks_permanent_failures_so_it_never_spins():
    store = HistoryStore()
    meta, folder = make_session(status=Status.QUEUED_FOR_RETRY, transcript=None)
    store.upsert(meta, folder)
    error = TranscriptionError(TranscriptionErrorKind.BAD_REQUEST, "malformed")
    asyncio.run(RetryQueue(store, FakeTranscription(error=error)).drain())
    recovered = SessionMeta.read(folder)
    assert recovered.status is Status.FAILED
    assert recovered.error_code == "bad_request"


def test_retry_single_reports_still_offline():
    store = HistoryStore()
    meta, folder = make_session(status=Status.QUEUED_FOR_RETRY, transcript=None)
    store.upsert(meta, folder)
    queue = RetryQueue(store, FakeTranscription(error=offline_error()))
    record = store.retryable_records()[0]
    assert asyncio.run(queue.retry_single(record)) is RetryOutcome.STILL_OFFLINE


def test_retry_skips_rows_another_path_already_finished():
    store = HistoryStore()
    meta, folder = make_session(status=Status.INSERTED)
    store.upsert(meta, folder)
    queue = RetryQueue(store, FakeTranscription())
    from jot.storage.history import DictationRecord

    record = DictationRecord.from_meta(meta, folder)
    assert asyncio.run(queue.retry_single(record)) is RetryOutcome.ALREADY_DONE


def test_retry_on_purged_audio_fails_cleanly():
    store = HistoryStore()
    meta, folder = make_session(
        status=Status.QUEUED_FOR_RETRY, transcript=None, with_audio=False
    )
    store.upsert(meta, folder)
    queue = RetryQueue(store, FakeTranscription())
    record = store.retryable_records()[0]
    assert asyncio.run(queue.retry_single(record)) is RetryOutcome.FAILED
    assert SessionMeta.read(folder).error_code == "audio_purged"


# MARK: - Settings


def test_settings_round_trip_and_defaults():
    settings = SettingsStore()
    assert settings.audio_retention_days == 7
    assert settings.show_idle_indicator is True
    assert settings.double_tap_lock_enabled is False
    assert settings.smart_transcription_enabled is True
    assert settings.smart_cleanup_pass_enabled is False

    settings.set_audio_retention_days(-1)
    settings.set_double_tap_lock(True)
    assert SettingsStore().audio_retention_days == -1
    assert SettingsStore().double_tap_lock_enabled is True


def test_endpoint_override_must_be_a_real_url():
    from jot.storage.settings import usable_endpoint

    assert usable_endpoint("https://example.test") == "https://example.test"
    assert usable_endpoint("  ") is None
    assert usable_endpoint("ftp://example.test") is None
    assert usable_endpoint("not a url") is None


def test_gate_trips_expire_after_a_day():
    settings = SettingsStore()
    now = dt.datetime.now(dt.UTC)
    assert settings.record_gate_trip(now) == 1
    assert settings.record_gate_trip(now) == 2
    # A day later the old ones no longer count.
    assert settings.record_gate_trip(now + dt.timedelta(days=1, seconds=1)) == 1


def test_re_enabling_the_tone_pass_clears_the_trip_counter():
    """A deliberate re-enable is a clean slate, or one stale trip instantly
    re-degrades it."""
    settings = SettingsStore()
    now = dt.datetime.now(dt.UTC)
    settings.record_gate_trip(now)
    settings.record_gate_trip(now)
    settings.set_smart_cleanup_pass(True)
    assert settings.record_gate_trip(now) == 1


def test_settings_writes_notify_listeners():
    from jot.core import events

    seen = []
    events.subscribe(events.SETTING_CHANGED, seen.append)
    SettingsStore().set_sounds_enabled(False)
    assert "soundsEnabled" in seen


# MARK: - Dictionary


def test_dictionary_add_rejects_duplicates_and_overlong_terms():
    store = DictionaryStore()
    assert store.add("Kubernetes") is True
    assert store.add("kubernetes") is False, "duplicates are case-insensitive"
    assert store.add("x" * 61) is False
    assert store.add("") is False


def test_starred_terms_come_first_in_both_prompt_inputs():
    store = DictionaryStore()
    store.add("Zebra", "zeeebra")
    store.add("Aardvark", "arrdvark")
    entries = store.entries()
    store.toggle_star(entries[0].id)  # star Zebra
    assert store.vocabulary()[0] == "Zebra"
    assert store.spellings()[0][1] == "Zebra"


def test_sanitized_vocabulary_strips_newlines_and_caps_bytes():
    store = DictionaryStore()
    store.add("safe\nterm")
    for index in range(200):
        store.add(f"term-{index}")
    terms = store.sanitized_vocabulary(max_bytes=64)
    assert all("\n" not in term for term in terms)
    assert sum(len(term.encode()) + 1 for term in terms) <= 64


def test_vocabulary_never_includes_misspellings():
    """Biasing a recogniser toward "cooper netties" is actively harmful."""
    store = DictionaryStore()
    store.add("Kubernetes", "cooper netties")
    assert store.vocabulary() == ["Kubernetes"]
    assert store.replacement_rules()[0].wrong == "cooper netties"


def test_csv_round_trip_survives_quotes_and_crlf():
    store = DictionaryStore()
    store.add('He said "hi"', "he sed hi")
    exported = store.export_csv()

    fresh = DictionaryStore(path=file_layout.config_root() / "other.json")
    assert fresh.import_csv(exported.replace("\n", "\r\n")) == 1
    assert fresh.entries()[0].term == 'He said "hi"'


def test_csv_import_only_drops_a_real_header():
    """A prefix match would eat a real first entry like "terminal"."""
    store = DictionaryStore()
    assert store.import_csv("terminal,terminl\nKubernetes,cooper netties") == 2
    assert {entry.term for entry in store.entries()} == {"terminal", "Kubernetes"}

    fresh = DictionaryStore(path=file_layout.config_root() / "second.json")
    assert fresh.import_csv("term,misspelling\nKubernetes,cooper netties") == 1
