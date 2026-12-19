"""Tests unitaires pour protexcord.state."""

from __future__ import annotations

from protexcord.state import AlarmStatus, Severity, diff_statuses


def test_diff_first_snapshot_emits_no_events() -> None:
    current = AlarmStatus(
        zones={"zone0": False, "zone1": False, "zone2": False},
        faults={"defaut0": False, "defaut3": False},
    )
    assert diff_statuses(None, current) == []


def test_diff_zone_and_fault_transitions() -> None:
    prev = AlarmStatus(
        zones={"zone0": False, "zone1": True},
        faults={"defaut0": False, "defaut3": False},
    )
    curr = AlarmStatus(
        zones={"zone0": True, "zone1": False},
        faults={"defaut0": True, "defaut3": True},
    )
    events = diff_statuses(prev, curr)
    by_code = {e.code: e for e in events}

    assert set(by_code) == {"zone0_on", "zone1_off", "defaut0_nok", "defaut3_nok"}
    assert by_code["zone0_on"].severity == Severity.INFO
    assert by_code["zone1_off"].severity == Severity.INFO
    assert by_code["defaut0_nok"].severity == Severity.WARNING
    assert by_code["defaut3_nok"].severity == Severity.CRITICAL


def test_diff_fault_recovery() -> None:
    prev = AlarmStatus(faults={"defaut1": True})
    curr = AlarmStatus(faults={"defaut1": False})
    events = diff_statuses(prev, curr)
    assert len(events) == 1
    assert events[0].code == "defaut1_ok"
    assert events[0].severity == Severity.RECOVERY
