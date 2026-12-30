"""File d'attente persistée pour réessayer les notifications en cas de coupure réseau."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path

from protexcord.notifications import NotificationType
from protexcord.state import AlarmEvent, Severity
from protexcord.storage import read_json_file, write_json_atomic

logger = logging.getLogger(__name__)

DEFAULT_MAX_QUEUE_SIZE = 100


def _serialize_event(event: AlarmEvent) -> dict[str, str | None]:
    return {
        "code": event.code,
        "title": event.title,
        "description": event.description,
        "severity": event.severity.value,
        "timestamp": event.timestamp.isoformat(),
        "details": event.details,
        "notif_type": event.notif_type.value if event.notif_type is not None else None,
    }


def _deserialize_event(raw: object) -> AlarmEvent | None:
    if not isinstance(raw, dict):
        return None
    try:
        code = str(raw["code"])
        title = str(raw["title"])
        description = str(raw["description"])
        severity = Severity(str(raw.get("severity", Severity.INFO.value)))
        ts_raw = raw.get("timestamp")
        if isinstance(ts_raw, str) and ts_raw:
            timestamp = datetime.fromisoformat(ts_raw)
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
        else:
            timestamp = datetime.now(timezone.utc)
        details = str(raw["details"]) if raw.get("details") is not None else None
        notif_raw = raw.get("notif_type")
        notif_type = NotificationType(str(notif_raw)) if notif_raw else None
    except (KeyError, ValueError, TypeError) as exc:
        logger.warning("Événement en file d'attente ignoré (format invalide) : %s", exc)
        return None
    return AlarmEvent(
        code=code,
        title=title,
        description=description,
        severity=severity,
        timestamp=timestamp,
        details=details,
        notif_type=notif_type,
    )


class NotificationQueue:
    """Stocke temporairement sur disque les événements dont l'envoi a échoué."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        max_size: int = DEFAULT_MAX_QUEUE_SIZE,
    ) -> None:
        self.path = path
        self.max_size = max(1, max_size)
        self._items: list[AlarmEvent] = []
        if path is not None:
            self._load()

    def __len__(self) -> int:
        return len(self._items)

    @property
    def is_empty(self) -> bool:
        return not self._items

    def _load(self) -> None:
        assert self.path is not None
        raw = read_json_file(self.path)
        if not isinstance(raw, list):
            return
        loaded: list[AlarmEvent] = []
        for item in raw:
            event = _deserialize_event(item)
            if event is not None:
                loaded.append(event)
        self._items = loaded[-self.max_size :]

    def _save(self) -> None:
        if self.path is None:
            return
        write_json_atomic(
            self.path,
            [_serialize_event(ev) for ev in self._items],
            prefix=".queue_",
        )

    def enqueue(self, event: AlarmEvent) -> None:
        """Ajoute un événement à la file (en évictant le plus ancien si pleine)."""
        if len(self._items) >= self.max_size:
            dropped = self._items.pop(0)
            logger.warning(
                "File de notifications pleine (%d) : événement ancien abandonné (%s).",
                self.max_size,
                dropped.code,
            )
        self._items.append(event)
        self._save()

    async def flush(
        self,
        sender: Callable[[AlarmEvent], Awaitable[bool]],
    ) -> int:
        """Tente de renvoyer les événements en attente dans l'ordre FIFO.

        Retourne le nombre d'événements envoyés avec succès. S'arrête au premier
        échec pour préserver l'ordre et éviter d'inonder les API lors d'une panne.
        """
        if not self._items:
            return 0
        sent_count = 0
        while self._items:
            event = self._items[0]
            try:
                ok = await sender(event)
            except Exception:
                logger.exception("Erreur lors du renvoi différé de %s.", event.code)
                ok = False
            if not ok:
                break
            self._items.pop(0)
            sent_count += 1
        if sent_count:
            self._save()
        return sent_count
