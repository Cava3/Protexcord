"""Tests unitaires pour protexcord.state."""

from __future__ import annotations

from protexcord.notifications import NotificationType
from protexcord.state import AlarmStatus, ElementStatus, Severity, diff_elements, diff_statuses


def test_diff_first_snapshot_emits_no_events() -> None:
    current = AlarmStatus(
        zones={"zone0": False, "zone1": False, "zone2": False},
        faults={"defaut0": False, "defaut3": False},
    )
    assert diff_statuses(None, current) == []


def test_diff_zone_and_fault_transitions() -> None:
    prev = AlarmStatus(
        zones={"zone0": False, "zone1": True},
        faults={"defaut0": False, "defaut2": False, "defaut3": False},
    )
    curr = AlarmStatus(
        zones={"zone0": True, "zone1": False},
        faults={"defaut0": True, "defaut2": True, "defaut3": True},
    )
    events = diff_statuses(prev, curr)
    by_code = {e.code: e for e in events}

    assert set(by_code) == {"zone0_on", "zone1_off", "defaut0_nok", "defaut2_nok", "defaut3_nok"}
    assert by_code["zone0_on"].severity == Severity.INFO
    assert by_code["zone0_on"].notif_type == NotificationType.ARM
    assert by_code["zone1_off"].severity == Severity.INFO
    assert by_code["zone1_off"].notif_type == NotificationType.DISARM
    assert by_code["defaut0_nok"].severity == Severity.WARNING
    assert by_code["defaut0_nok"].notif_type == NotificationType.BATTERY
    assert by_code["defaut2_nok"].notif_type == NotificationType.SENSOR
    assert by_code["defaut3_nok"].severity == Severity.CRITICAL
    assert by_code["defaut3_nok"].notif_type == NotificationType.ALARM


def test_diff_fault_recovery() -> None:
    prev = AlarmStatus(faults={"defaut1": True})
    curr = AlarmStatus(faults={"defaut1": False})
    events = diff_statuses(prev, curr)
    assert len(events) == 1
    assert events[0].code == "defaut1_ok"
    assert events[0].severity == Severity.RECOVERY
    assert events[0].notif_type == NotificationType.RADIO


def test_diff_elements_first_snapshot_empty() -> None:
    elements = [ElementStatus(name="Porte entrée", battery_low=True)]
    assert diff_elements(None, elements) == []


def test_diff_elements_detects_sensor_transitions() -> None:
    prev = [
        ElementStatus(name="Porte entrée"),
        ElementStatus(name="Salon", battery_low=True),
    ]
    curr = [
        ElementStatus(
            name="Porte entrée",
            battery_low=True,
            door_open=True,
            radio_fault=True,
            tamper_or_alarm=True,
        ),
        ElementStatus(name="Salon", battery_low=False),
    ]
    events = diff_elements(prev, curr)
    by_pair = {(e.code, e.title): e for e in events}

    assert ("battery_low", "Batterie faible : Porte entrée") in by_pair
    assert by_pair[("battery_low", "Batterie faible : Porte entrée")].notif_type == (
        NotificationType.BATTERY
    )
    assert ("sensor_triggered", "Capteur déclenché : Porte entrée") in by_pair
    assert by_pair[("sensor_triggered", "Capteur déclenché : Porte entrée")].notif_type == (
        NotificationType.SENSOR
    )
    assert ("radio_fault", "Défaut radio : Porte entrée") in by_pair
    assert ("sensor_alarm", "Alarme capteur : Porte entrée") in by_pair
    assert by_pair[("sensor_alarm", "Alarme capteur : Porte entrée")].severity == (
        Severity.CRITICAL
    )
    assert ("battery_ok", "Batterie rétablie : Salon") in by_pair


def test_diff_elements_handles_duplicate_names_with_ids() -> None:
    prev = [
        ElementStatus(name="Détecteur", element_id="elt_0", battery_low=False),
        ElementStatus(name="Détecteur", element_id="elt_1", battery_low=False),
    ]
    curr = [
        ElementStatus(name="Détecteur", element_id="elt_0", battery_low=True),
        ElementStatus(name="Détecteur", element_id="elt_1", battery_low=False),
        ElementStatus(name="Nouveau capteur", element_id="elt_2", door_open=True),
    ]
    events = diff_elements(prev, curr)
    assert len(events) == 1
    assert events[0].code == "battery_low"
    assert events[0].title == "Batterie faible : Détecteur"

