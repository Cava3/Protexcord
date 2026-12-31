"""Modèles d'état de la centrale Somfy Protexiom et génération d'événements."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum

from protexcord.notifications import NotificationType


class Severity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"
    RECOVERY = "recovery"


ZONE_LABELS: dict[str, str] = {
    "zone0": "Zone A",
    "zone1": "Zone B",
    "zone2": "Zone C",
}

FAULT_META: dict[str, tuple[str, Severity, NotificationType]] = {
    "defaut0": ("Piles", Severity.WARNING, NotificationType.BATTERY),
    "defaut1": ("Liaisons radio", Severity.WARNING, NotificationType.RADIO),
    "defaut2": ("Ouverture (porte / fenêtre)", Severity.WARNING, NotificationType.SENSOR),
    "defaut3": ("Alarme / Intrusion", Severity.CRITICAL, NotificationType.ALARM),
    "defaut4": ("Autoprotection boîtier", Severity.CRITICAL, NotificationType.ALARM),
}


@dataclass(frozen=True, slots=True)
class ElementStatus:
    """État individuel d'un périphérique (capteur, sirène, clavier, etc.)."""

    name: str
    battery_low: bool = False
    radio_fault: bool = False
    door_open: bool = False
    tamper_or_alarm: bool = False
    element_id: str | None = None
    box_fault: bool = False


@dataclass(frozen=True, slots=True)
class AlarmStatus:
    """Instantané normalisé retourné par status.xml (et capteurs optionnels)."""

    zones: dict[str, bool] = field(default_factory=dict)  # True = armée ("on")
    faults: dict[str, bool] = field(default_factory=dict)  # True = défaut actif ("nok")
    raw_fields: dict[str, str] = field(default_factory=dict)
    host: str = ""
    fetched_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    elements: tuple[ElementStatus, ...] = ()

    @property
    def gsm_status(self) -> str | None:
        return self.raw_fields.get("gsm")

    @property
    def gsm_signal(self) -> str | None:
        return self.raw_fields.get("recgsm")

    @property
    def gsm_operator(self) -> str | None:
        return self.raw_fields.get("opegsm")

    @property
    def active_zones(self) -> list[str]:
        return [ZONE_LABELS.get(k, k) for k, active in self.zones.items() if active]

    @property
    def active_faults(self) -> list[str]:
        return [
            FAULT_META[k][0] if k in FAULT_META else k
            for k, faulty in self.faults.items()
            if faulty
        ]

    @property
    def low_battery_elements(self) -> list[str]:
        return [el.name for el in self.elements if el.battery_low]

    @property
    def radio_fault_elements(self) -> list[str]:
        return [el.name for el in self.elements if el.radio_fault]

    @property
    def open_elements(self) -> list[str]:
        return [el.name for el in self.elements if el.door_open]

    @property
    def alarm_elements(self) -> list[str]:
        return [el.name for el in self.elements if el.tamper_or_alarm]

    @property
    def box_fault_elements(self) -> list[str]:
        return [el.name for el in self.elements if el.box_fault]

    @property
    def has_critical_fault(self) -> bool:
        for key, faulty in self.faults.items():
            if not faulty:
                continue
            if self.raw_fields.get(key, "").lower() == "nok_int":
                return True
            _, sev, _ = FAULT_META.get(key, (key, Severity.WARNING, NotificationType.ALARM))
            if sev == Severity.CRITICAL:
                return True
        return any(el.tamper_or_alarm or el.box_fault for el in self.elements)


@dataclass(frozen=True, slots=True)
class AlarmEvent:
    """Événement humain généré lors d'un changement d'état."""

    code: str
    title: str
    description: str
    severity: Severity
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    details: str | None = None
    notif_type: NotificationType | None = None


def diff_statuses(previous: AlarmStatus | None, current: AlarmStatus) -> list[AlarmEvent]:
    """Compare deux états consécutifs et retourne les événements à notifier."""
    if previous is None:
        return []

    events: list[AlarmEvent] = []
    now = current.fetched_at

    # Changements de zones (armement / désarmement)
    for key in sorted(set(previous.zones) | set(current.zones)):
        old_val = previous.zones.get(key)
        new_val = current.zones.get(key)
        if old_val == new_val or old_val is None or new_val is None:
            continue
        label = ZONE_LABELS.get(key, key)
        if new_val:
            events.append(
                AlarmEvent(
                    code=f"{key}_on",
                    title=f"{label} activée",
                    description=f"La **{label}** est maintenant **armée**.",
                    severity=Severity.INFO,
                    timestamp=now,
                    notif_type=NotificationType.ARM,
                )
            )
        else:
            events.append(
                AlarmEvent(
                    code=f"{key}_off",
                    title=f"{label} désactivée",
                    description=f"La **{label}** est maintenant **désarmée**.",
                    severity=Severity.INFO,
                    timestamp=now,
                    notif_type=NotificationType.DISARM,
                )
            )

    # Changements de défauts / alertes
    for key in sorted(set(previous.faults) | set(current.faults)):
        old_val = previous.faults.get(key)
        new_val = current.faults.get(key)
        if old_val == new_val or old_val is None or new_val is None:
            continue
        label, active_severity, notif_type = FAULT_META.get(
            key, (key, Severity.WARNING, NotificationType.ALARM)
        )
        if new_val:
            raw_val = current.raw_fields.get(key, "").lower()
            sev = active_severity
            if raw_val == "nok_int":
                sev = Severity.CRITICAL
                detail_val = "intrusion / `nok_int`"
            elif raw_val == "nok_dom":
                detail_val = "défaut domestique / `nok_dom`"
            else:
                detail_val = f"`{raw_val or 'nok'}`"
            events.append(
                AlarmEvent(
                    code=f"{key}_nok",
                    title=f"Alerte : {label}",
                    description=f"Défaut détecté sur **{label}** (`{key}` = {detail_val}).",
                    severity=sev,
                    timestamp=now,
                    notif_type=notif_type,
                )
            )
        else:
            events.append(
                AlarmEvent(
                    code=f"{key}_ok",
                    title=f"Rétabli : {label}",
                    description=f"Retour à la normale sur **{label}** (`{key}` = `ok`).",
                    severity=Severity.RECOVERY,
                    timestamp=now,
                    notif_type=notif_type,
                )
            )

    return events


def _index_elements(elements: Sequence[ElementStatus]) -> dict[str, ElementStatus]:
    """Indexe les capteurs par ``element_id`` si présent, sinon par ``(name, occurrence)``."""
    indexed: dict[str, ElementStatus] = {}
    name_counts: dict[str, int] = {}
    for el in elements:
        if el.element_id:
            key = f"id:{el.element_id}"
            if key not in indexed:
                indexed[key] = el
                continue
        count = name_counts.get(el.name, 0)
        name_counts[el.name] = count + 1
        indexed[f"name:{el.name}#{count}"] = el
    return indexed


def diff_elements(
    previous: Sequence[ElementStatus] | None,
    current: Sequence[ElementStatus],
    *,
    now: datetime | None = None,
) -> list[AlarmEvent]:
    """Compare deux relevés détaillés des capteurs pour notifier les changements précis."""
    if previous is None:
        return []

    timestamp = now or datetime.now(timezone.utc)
    prev_by_key = _index_elements(previous)
    curr_by_key = _index_elements(current)
    events: list[AlarmEvent] = []

    for key in sorted(set(prev_by_key) & set(curr_by_key)):
        old_el = prev_by_key[key]
        new_el = curr_by_key[key]
        name = new_el.name

        if old_el.battery_low != new_el.battery_low:
            if new_el.battery_low:
                events.append(
                    AlarmEvent(
                        code="battery_low",
                        title=f"Batterie faible : {name}",
                        description=f"Les piles du capteur **{name}** doivent être remplacées.",
                        severity=Severity.WARNING,
                        timestamp=timestamp,
                        notif_type=NotificationType.BATTERY,
                    )
                )
            else:
                events.append(
                    AlarmEvent(
                        code="battery_ok",
                        title=f"Batterie rétablie : {name}",
                        description=f"Le niveau des piles de **{name}** est redevenu normal.",
                        severity=Severity.RECOVERY,
                        timestamp=timestamp,
                        notif_type=NotificationType.BATTERY,
                    )
                )

        if old_el.radio_fault != new_el.radio_fault:
            if new_el.radio_fault:
                events.append(
                    AlarmEvent(
                        code="radio_fault",
                        title=f"Défaut radio : {name}",
                        description=f"Perte de liaison radio avec **{name}**.",
                        severity=Severity.WARNING,
                        timestamp=timestamp,
                        notif_type=NotificationType.RADIO,
                    )
                )
            else:
                events.append(
                    AlarmEvent(
                        code="radio_ok",
                        title=f"Liaison radio rétablie : {name}",
                        description=f"La communication avec **{name}** est rétablie.",
                        severity=Severity.RECOVERY,
                        timestamp=timestamp,
                        notif_type=NotificationType.RADIO,
                    )
                )

        if old_el.door_open != new_el.door_open:
            if new_el.door_open:
                events.append(
                    AlarmEvent(
                        code="sensor_triggered",
                        title=f"Capteur déclenché : {name}",
                        description=f"Ouverture ou déclenchement détecté sur **{name}**.",
                        severity=Severity.WARNING,
                        timestamp=timestamp,
                        notif_type=NotificationType.SENSOR,
                    )
                )
            else:
                events.append(
                    AlarmEvent(
                        code="sensor_restored",
                        title=f"Capteur refermé : {name}",
                        description=f"Le capteur **{name}** est revenu au repos.",
                        severity=Severity.RECOVERY,
                        timestamp=timestamp,
                        notif_type=NotificationType.SENSOR,
                    )
                )

        if old_el.tamper_or_alarm != new_el.tamper_or_alarm:
            if new_el.tamper_or_alarm:
                events.append(
                    AlarmEvent(
                        code="sensor_alarm",
                        title=f"Alarme capteur : {name}",
                        description=(
                            f"Alerte d'intrusion ou d'autoprotection sur le capteur **{name}**."
                        ),
                        severity=Severity.CRITICAL,
                        timestamp=timestamp,
                        notif_type=NotificationType.ALARM,
                    )
                )
            else:
                events.append(
                    AlarmEvent(
                        code="sensor_alarm_cleared",
                        title=f"Fin d'alarme capteur : {name}",
                        description=f"L'alerte sur **{name}** est levée.",
                        severity=Severity.RECOVERY,
                        timestamp=timestamp,
                        notif_type=NotificationType.ALARM,
                    )
                )

        if old_el.box_fault != new_el.box_fault:
            if new_el.box_fault:
                events.append(
                    AlarmEvent(
                        code="box_fault",
                        title=f"Autoprotection boîtier : {name}",
                        description=f"Défaut d'autoprotection boîtier détecté sur **{name}**.",
                        severity=Severity.CRITICAL,
                        timestamp=timestamp,
                        notif_type=NotificationType.ALARM,
                    )
                )
            else:
                events.append(
                    AlarmEvent(
                        code="box_fault_cleared",
                        title=f"Autoprotection boîtier rétablie : {name}",
                        description=f"Le boîtier de **{name}** est redevenu normal.",
                        severity=Severity.RECOVERY,
                        timestamp=timestamp,
                        notif_type=NotificationType.ALARM,
                    )
                )

    return events
