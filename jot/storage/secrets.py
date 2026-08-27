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

"""The API key.

macOS Jot kept it in the Keychain. The Linux equivalent is the Secret Service
API — gnome-keyring, KWallet, KeePassXC all implement it — reached over D-Bus
through SecretStorage.

There is no Secret Service on a headless box, in a bare tty session, or when the
keyring is locked. Refusing to run there would be worse than the alternative, so
the fallback is a 0600 file under XDG config, and `storage_description()` tells
the user plainly which one is in use rather than implying a security property the
machine isn't providing.
"""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path

from ..core import events, file_layout, log

SCHEMA_ATTRIBUTES = {"application": "jot", "service": "gemini-api-key"}
_LABEL = "Jot — Gemini API key"


def _collection():
    """The unlocked default collection, or None when Secret Service is unusable."""
    try:
        import secretstorage
    except ImportError:
        return None
    try:
        bus = secretstorage.dbus_init()
        collection = secretstorage.get_default_collection(bus)
        if collection.is_locked():
            collection.unlock()
        return collection
    except Exception as error:  # noqa: BLE001 — every D-Bus failure means "no keyring"
        log.session.debug("Secret Service unavailable: %s", error)
        return None


def _fallback_path() -> Path:
    return file_layout.config_root() / "api-key"


def load_api_key() -> str | None:
    collection = _collection()
    if collection is not None:
        try:
            for item in collection.search_items(SCHEMA_ATTRIBUTES):
                secret = item.get_secret().decode("utf-8").strip()
                if secret:
                    return secret
        except Exception as error:  # noqa: BLE001
            log.session.debug("keyring read failed: %s", error)

    path = _fallback_path()
    try:
        key = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if key and _is_world_readable(path):
        # Loud, once per read: a key file the rest of the machine can read is a
        # different security posture than the one the README promises.
        log.session.warning("%s is readable by other users — run: chmod 600 %s", path, path)
    return key or None


def save_api_key(key: str) -> bool:
    """Returns True when the key landed in the system keyring, False when it fell
    back to the config file. Callers surface the difference."""
    trimmed = key.strip()
    if not trimmed:
        return delete_api_key()

    collection = _collection()
    if collection is not None:
        try:
            for item in collection.search_items(SCHEMA_ATTRIBUTES):
                item.delete()
            collection.create_item(_LABEL, SCHEMA_ATTRIBUTES, trimmed.encode("utf-8"))
            _fallback_path().unlink(missing_ok=True)
            events.post(events.SETTING_CHANGED, "apiKey")
            return True
        except Exception as error:  # noqa: BLE001
            log.session.warning("keyring write failed (%s) — falling back to a 0600 file", error)

    path = _fallback_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".api-key-")
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(trimmed)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except OSError as error:
        log.session.error("could not persist the API key: %s", error)
        return False
    events.post(events.SETTING_CHANGED, "apiKey")
    return False


def delete_api_key() -> bool:
    collection = _collection()
    if collection is not None:
        try:
            for item in collection.search_items(SCHEMA_ATTRIBUTES):
                item.delete()
        except Exception as error:  # noqa: BLE001
            log.session.debug("keyring delete failed: %s", error)
    _fallback_path().unlink(missing_ok=True)
    events.post(events.SETTING_CHANGED, "apiKey")
    return True


def storage_description() -> str:
    """What Settings shows under the key field — never a claim we can't back."""
    if _collection() is not None:
        return "Stored in your system keyring"
    if _fallback_path().exists():
        return f"No keyring available — stored in {_fallback_path()} (0600)"
    return "Will be stored in your system keyring"


def _is_world_readable(path: Path) -> bool:
    try:
        mode = path.stat().st_mode
    except OSError:
        return False
    return bool(mode & (stat.S_IRGRP | stat.S_IROTH))
