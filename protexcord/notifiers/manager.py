"""Orchestrateur multi-canal pour les notifications Protexcord."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence

from protexcord.config import Config
from protexcord.notifications import NotificationPreferences
from protexcord.notifiers.base import (
    CommandActionCallback,
    Notifier,
    SnapshotProvider,
    WebhookUrlProvider,
)
from protexcord.notifiers.discord import DiscordNotifier
from protexcord.notifiers.whatsapp import TwilioWhatsAppNotifier
from protexcord.state import AlarmEvent, AlarmStatus

logger = logging.getLogger(__name__)


class MultiNotifier:
    """Diffuse les notifications vers tous les canaux actifs sans blocage mutuel."""

    def __init__(self, notifiers: Sequence[Notifier]) -> None:
        self._notifiers: list[Notifier] = list(notifiers)
        self._by_name: dict[str, Notifier] = {n.name: n for n in self._notifiers}

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(n.name for n in self._notifiers)

    def get(self, name: str) -> Notifier | None:
        return self._by_name.get(name)

    async def start(self) -> None:
        for notifier in self._notifiers:
            logger.info("Démarrage du canal de notification : %s", notifier.name)
            try:
                await notifier.start()
            except Exception:
                logger.exception("Échec au démarrage du canal %s.", notifier.name)

    async def close(self) -> None:
        for notifier in reversed(self._notifiers):
            try:
                await notifier.close()
            except Exception:
                logger.exception("Erreur lors de la fermeture du canal %s.", notifier.name)

    async def _fanout(self, method_name: str, *args: object) -> bool:
        if not self._notifiers:
            return False
        coros = [getattr(notifier, method_name)(*args) for notifier in self._notifiers]
        results = await asyncio.gather(*coros, return_exceptions=True)
        any_ok = False
        for notifier, result in zip(self._notifiers, results, strict=True):
            if isinstance(result, BaseException):
                logger.error("Erreur sur le canal %s (%s) : %s", notifier.name, method_name, result)
            elif result:
                any_ok = True
        return any_ok

    async def send_event(self, event: AlarmEvent) -> bool:
        return await self._fanout("send_event", event)

    async def send_status(
        self,
        status: AlarmStatus | None,
        online: bool,
        last_error: str | None,
    ) -> bool:
        return await self._fanout("send_status", status, online, last_error)

    async def send_text(self, text: str) -> bool:
        return await self._fanout("send_text", text)


def build_notifiers(
    config: Config,
    get_snapshot: SnapshotProvider,
    get_webhook_url: WebhookUrlProvider | None = None,
    notif_prefs: NotificationPreferences | None = None,
    action_handler: CommandActionCallback | None = None,
) -> MultiNotifier:
    """Instancie les canaux activés dans la configuration."""
    notifiers: list[Notifier] = []
    if config.discord_enabled:
        notifiers.append(
            DiscordNotifier(
                config=config,
                get_snapshot=get_snapshot,
                get_webhook_url=get_webhook_url,
                notif_prefs=notif_prefs,
                action_handler=action_handler,
            )
        )
    if config.whatsapp_enabled:
        notifiers.append(
            TwilioWhatsAppNotifier(
                config=config,
                get_snapshot=get_snapshot,
                get_webhook_url=get_webhook_url,
                notif_prefs=notif_prefs,
                action_handler=action_handler,
            )
        )
    return MultiNotifier(notifiers)
