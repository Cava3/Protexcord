"""Modèles d'état de la centrale Somfy Protexiom et génération d'événements."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum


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

FAULT_META: dict[str, tuple[str, Severity]] = {
    "defaut0": ("Piles", Severity.WARNING),
    "defaut1": ("Liaisons radio", Severity.WARNING),
    "defaut2": ("Ouverture (porte / fenêtre)", Severity.WARNING),
    "defaut3": ("Intrusion / Autoprotection", Severity.CRITICAL),
    "defaut4": ("Défaut global / Alarme / GSM", Severity.CRITICAL),
}


@dataclass(frozen=True, slots=True)
class AlarmStatus:
    """Instantané normalisé retourné par status.xml."""

    zones: dict[str, bool] = field(default_factory=dict)  # True = armée ("on")
    faults: dict[str, bool] = field(default_factory=dict)  # True = défaut actif ("nok")
    raw_fields: dict[str, str] = field(default_factory=dict)
    host: str = ""
    fetched_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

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
    def has_critical_fault(self) -> bool:
        for key, faulty in self.faults.items():
            if not faulty:
                continue
            _, sev = FAULT_META.get(key, (key, Severity.WARNING))
            if sev == Severity.CRITICAL:
                return True
        return False


@dataclass(frozen=True, slots=True)
class AlarmEvent:
    """Événement humain généré lors d'un changement d'état."""

    code: str
    title: str
    description: str
    severity: Severity
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    details: str | None = None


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
                )
            )

    # Changements de défauts / alertes
    for key in sorted(set(previous.faults) | set(current.faults)):
        old_val = previous.faults.get(key)
        new_val = current.faults.get(key)
        if old_val == new_val or old_val is None or new_val is None:
            continue
        label, active_severity = FAULT_META.get(key, (key, Severity.WARNING))
        if new_val:
            events.append(
                AlarmEvent(
                    code=f"{key}_nok",
                    title=f"Alerte : {label}",
                    description=f"Défaut détecté sur **{label}** (`{key}` = `nok`).",
                    severity=active_severity,
                    timestamp=now,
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
                )
            )

    return events
