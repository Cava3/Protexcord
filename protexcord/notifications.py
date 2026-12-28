"""Types de notifications et persistance des préférences utilisateur."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import unicodedata
from enum import Enum
from pathlib import Path

logger = logging.getLogger(__name__)


class NotificationType(str, Enum):
    """Catégories de notifications activables/désactivables."""

    ARM = "armement"
    DISARM = "desarmement"
    ALARM = "declenchement"
    SENSOR = "capteur"
    BATTERY = "batterie"
    RADIO = "radio"
    DISCONNECT = "deconnexion"
    CYCLIC_TEST = "test"
    STARTUP = "demarrage"


NOTIFICATION_META: dict[NotificationType, tuple[str, str]] = {
    NotificationType.ARM: ("Armement", "Activation d'une ou plusieurs zones"),
    NotificationType.DISARM: ("Désarmement", "Désactivation d'une ou plusieurs zones"),
    NotificationType.ALARM: (
        "Déclenchement général",
        "Intrusion, autoprotection, alarme ou défaut global / GSM",
    ),
    NotificationType.SENSOR: (
        "Capteur déclenché",
        "Ouverture ou détection signalée par un capteur",
    ),
    NotificationType.BATTERY: ("Batterie faible", "Piles faibles (centrale ou capteur)"),
    NotificationType.RADIO: ("Liaison radio", "Défaut ou reprise de communication radio"),
    NotificationType.DISCONNECT: (
        "Déconnexion",
        "Perte et reprise de connexion avec la centrale",
    ),
    NotificationType.CYCLIC_TEST: (
        "Test cyclique",
        "Message périodique confirmant que la passerelle est active",
    ),
    NotificationType.STARTUP: ("Démarrage", "Notification envoyée au lancement de Protexcord"),
}

DEFAULT_NOTIFICATION_PREFS: dict[NotificationType, bool] = {
    notif_type: True for notif_type in NotificationType
}

_ALIASES: dict[str, NotificationType] = {
    # Canonical names
    **{notif_type.value: notif_type for notif_type in NotificationType},
    # Friendly synonyms
    "arm": NotificationType.ARM,
    "armer": NotificationType.ARM,
    "disarm": NotificationType.DISARM,
    "desarm": NotificationType.DISARM,
    "desarmer": NotificationType.DISARM,
    "alarme": NotificationType.ALARM,
    "intrusion": NotificationType.ALARM,
    "general": NotificationType.ALARM,
    "gsm": NotificationType.ALARM,
    "capteurs": NotificationType.SENSOR,
    "ouverture": NotificationType.SENSOR,
    "sensor": NotificationType.SENSOR,
    "pile": NotificationType.BATTERY,
    "piles": NotificationType.BATTERY,
    "battery": NotificationType.BATTERY,
    "bat": NotificationType.BATTERY,
    "com": NotificationType.RADIO,
    "connexion": NotificationType.DISCONNECT,
    "offline": NotificationType.DISCONNECT,
    "deconn": NotificationType.DISCONNECT,
    "cyclique": NotificationType.CYCLIC_TEST,
    "test_cyclique": NotificationType.CYCLIC_TEST,
    "heartbeat": NotificationType.CYCLIC_TEST,
    "startup": NotificationType.STARTUP,
    "start": NotificationType.STARTUP,
}

_ON_VALUES = {"on", "oui", "yes", "true", "1", "actif", "active", "enable", "enabled"}
_OFF_VALUES = {"off", "non", "no", "false", "0", "inactif", "inactive", "disable", "disabled"}


def _strip_accents(value: str) -> str:
    normalized = unicodedata.normalize("NFD", value)
    return "".join(ch for ch in normalized if unicodedata.category(ch) != "Mn")


def parse_notification_type(raw: str) -> NotificationType | None:
    """Résout un identifiant ou alias de type de notification."""
    cleaned = _strip_accents(raw.strip().lower()).replace("-", "_")
    return _ALIASES.get(cleaned)


def parse_toggle_value(raw: str) -> bool | None:
    """Parse une valeur d'activation (`on`/`off` et synonymes courants)."""
    cleaned = _strip_accents(raw.strip().lower())
    if cleaned in _ON_VALUES:
        return True
    if cleaned in _OFF_VALUES:
        return False
    return None


def infer_notification_type(event_code: str) -> NotificationType | None:
    """Déduit la catégorie d'un événement à partir de son code technique."""
    code = event_code.strip().lower()
    if code.startswith("zone") and code.endswith("_on"):
        return NotificationType.ARM
    if code.startswith("zone") and code.endswith("_off"):
        return NotificationType.DISARM
    if code.startswith("defaut0_") or code.startswith("battery_"):
        return NotificationType.BATTERY
    if code.startswith("defaut1_") or code.startswith("radio_"):
        return NotificationType.RADIO
    if code.startswith("defaut2_") or code.startswith("sensor_triggered") or code.startswith(
        "sensor_restored"
    ):
        return NotificationType.SENSOR
    if (
        code.startswith("defaut3_")
        or code.startswith("defaut4_")
        or code.startswith("sensor_alarm")
    ):
        return NotificationType.ALARM
    if code in {"alarm_offline", "alarm_online"}:
        return NotificationType.DISCONNECT
    if code == "cyclic_test":
        return NotificationType.CYCLIC_TEST
    if code == "service_started":
        return NotificationType.STARTUP
    return None


class NotificationPreferences:
    """Gère l'état activé/désactivé des notifications avec persistance JSON atomique."""

    def __init__(
        self,
        path: Path | None = None,
        states: dict[NotificationType, bool] | None = None,
    ) -> None:
        self.path = path
        self._states: dict[NotificationType, bool] = dict(DEFAULT_NOTIFICATION_PREFS)
        if states:
            for notif_type, enabled in states.items():
                self._states[notif_type] = bool(enabled)

    @classmethod
    def load(cls, path: Path) -> NotificationPreferences:
        """Charge les préférences depuis un fichier JSON (valeurs par défaut si absent)."""
        prefs = cls(path=path)
        if not path.is_file():
            return prefs
        try:
            raw_data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(
                "Impossible de lire %s (%s) ; utilisation des réglages par défaut.",
                path,
                exc,
            )
            return prefs
        if not isinstance(raw_data, dict):
            logger.warning("Format invalide dans %s ; utilisation des réglages par défaut.", path)
            return prefs
        for key, value in raw_data.items():
            notif_type = parse_notification_type(str(key))
            if notif_type is not None and isinstance(value, bool):
                prefs._states[notif_type] = value
        return prefs

    def save(self) -> None:
        """Persiste les préférences de façon atomique sur disque."""
        if self.path is None:
            return
        payload = {notif_type.value: self._states[notif_type] for notif_type in NotificationType}
        encoded = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".notif_prefs_",
                suffix=".tmp",
                dir=str(self.path.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                    tmp_file.write(encoded)
                os.replace(tmp_name, self.path)
            except BaseException:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise
        except OSError as exc:
            logger.error("Impossible d'enregistrer les préférences dans %s : %s", self.path, exc)

    def is_enabled(self, notif_type: NotificationType) -> bool:
        return self._states.get(notif_type, True)

    def set_enabled(self, notif_type: NotificationType, enabled: bool) -> None:
        self._states[notif_type] = bool(enabled)
        self.save()

    def set_all(self, enabled: bool) -> None:
        for notif_type in NotificationType:
            self._states[notif_type] = bool(enabled)
        self.save()

    def snapshot(self) -> dict[NotificationType, bool]:
        return dict(self._states)

    def is_event_allowed(self, event_code: str, notif_type: NotificationType | None = None) -> bool:
        resolved = notif_type if notif_type is not None else infer_notification_type(event_code)
        if resolved is None:
            return True
        return self.is_enabled(resolved)

    def format_summary(self, *, prefix: str = "!") -> str:
        """Formate l'aide et l'état actuel des notifications."""
        lines = [
            "**Configuration des notifications**",
            f"Syntaxe : `{prefix}notif <type> <on/off>` (ex. `{prefix}notif batterie off`)",
            f"Tout basculer : `{prefix}notif tout on` ou `{prefix}notif tout off`",
            "",
        ]
        for notif_type in NotificationType:
            enabled = self.is_enabled(notif_type)
            badge = "🟢 ON" if enabled else "⚪ OFF"
            label, desc = NOTIFICATION_META[notif_type]
            lines.append(f"{badge} `{notif_type.value}` — **{label}** ({desc})")
        return "\n".join(lines)
