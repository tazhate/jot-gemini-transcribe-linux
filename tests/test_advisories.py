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

"""What we tell the user about their machine."""

from __future__ import annotations

import pytest

from jot.platform import advisories
from jot.platform.advisories import Severity


@pytest.fixture
def wayland(monkeypatch):
    """A Wayland session with everything installed and permitted."""
    monkeypatch.setattr(advisories, "is_wayland", lambda: True)
    monkeypatch.setattr(advisories, "_can_read_input_devices", lambda: True)
    monkeypatch.setattr(advisories, "_ydotool_daemon_running", lambda: True)
    monkeypatch.setattr(advisories, "_layer_shell_available", lambda: True)
    monkeypatch.setattr(advisories.shutil, "which", lambda name: f"/usr/bin/{name}")


def test_x11_says_nothing(monkeypatch):
    monkeypatch.setattr(advisories, "is_wayland", lambda: False)
    assert advisories.wayland_advisories() == []
    assert advisories.startup_advisory() is None


def test_a_fully_equipped_wayland_box_only_gets_the_inherent_note(wayland):
    found = advisories.wayland_advisories()
    assert [item.severity for item in found] == [Severity.INHERENT]
    # Nothing to nag about at launch — the inherent limit is documentation, not
    # a toast on every login.
    assert advisories.startup_advisory() is None


def test_missing_input_group_blocks_and_names_the_command(wayland, monkeypatch):
    monkeypatch.setattr(advisories, "_can_read_input_devices", lambda: False)
    first = advisories.startup_advisory()
    assert first.severity is Severity.BLOCKING
    assert "usermod -aG input" in first.fix


def test_a_stopped_ydotool_daemon_is_distinguished_from_a_missing_binary(
    wayland, monkeypatch
):
    """"Install ydotool" is useless advice to someone who already has it."""
    monkeypatch.setattr(advisories, "_ydotool_daemon_running", lambda: False)
    fixes = [item.fix for item in advisories.blocking_advisories()]
    assert any("systemctl --user enable --now ydotool" in fix for fix in fixes)
    assert not any("apt install ydotool" in fix for fix in fixes)

    monkeypatch.setattr(advisories.shutil, "which", lambda name: None)
    fixes = [item.fix for item in advisories.blocking_advisories()]
    assert any("apt install ydotool" in fix for fix in fixes)


def test_missing_layer_shell_degrades_but_never_blocks(wayland, monkeypatch):
    monkeypatch.setattr(advisories, "_layer_shell_available", lambda: False)
    degraded = [item for item in advisories.wayland_advisories()
                if item.severity is Severity.DEGRADED]
    assert degraded and "gtk4layershell" in degraded[0].fix
    assert advisories.blocking_advisories() == []


def test_blocking_problems_are_reported_before_cosmetic_ones(wayland, monkeypatch):
    monkeypatch.setattr(advisories, "_layer_shell_available", lambda: False)
    monkeypatch.setattr(advisories, "_can_read_input_devices", lambda: False)
    assert advisories.startup_advisory().severity is Severity.BLOCKING


def test_every_actionable_advisory_carries_a_fix(wayland, monkeypatch):
    monkeypatch.setattr(advisories, "_can_read_input_devices", lambda: False)
    monkeypatch.setattr(advisories, "_ydotool_daemon_running", lambda: False)
    monkeypatch.setattr(advisories, "_layer_shell_available", lambda: False)
    monkeypatch.setattr(advisories.shutil, "which", lambda name: None)
    for item in advisories.wayland_advisories():
        if item.severity is Severity.INHERENT:
            assert item.fix == "", "nothing fixes a protocol decision"
        else:
            assert item.fix, f"{item.summary} has no fix to offer"
        assert item.one_line
