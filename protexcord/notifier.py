"""Point d'import rétro-compatible pour les composants de notification."""

from protexcord.notifiers.discord import (
    DiscordNotifier,
    ProtexcordBot,
    build_event_embed,
    build_status_embed,
)
from protexcord.notifiers.manager import MultiNotifier, build_notifiers
from protexcord.notifiers.whatsapp import TwilioWhatsAppNotifier

__all__ = [
    "DiscordNotifier",
    "MultiNotifier",
    "ProtexcordBot",
    "TwilioWhatsAppNotifier",
    "build_event_embed",
    "build_status_embed",
    "build_notifiers",
]
