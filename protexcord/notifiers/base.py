"""Interface commune pour les canaux de notification Protexcord."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

from protexcord.commands import CommandContext, CommandResult
from protexcord.state import AlarmEvent, AlarmStatus

SnapshotProvider = Callable[[], tuple[AlarmStatus | None, bool, str | None]]
WebhookUrlProvider = Callable[[], str | None]
CommandActionCallback = Callable[[CommandResult, CommandContext], Awaitable[str]]


class Notifier(Protocol):
    """Contrat minimal implémenté par chaque canal de notification."""

    name: str

    async def start(self) -> None:
        """Démarre le canal (connexion bot, serveur webhook, session HTTP, etc.)."""

    async def close(self) -> None:
        """Arrête proprement le canal et libère ses ressources."""

    async def send_event(self, event: AlarmEvent) -> bool:
        """Envoie un événement d'alarme."""

    async def send_status(
        self,
        status: AlarmStatus | None,
        online: bool,
        last_error: str | None,
    ) -> bool:
        """Envoie l'état courant de la centrale."""

    async def send_text(self, text: str) -> bool:
        """Envoie un message texte brut (ex. notification d'URL webhook)."""
