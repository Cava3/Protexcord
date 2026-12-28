"""Canaux de notification modulaires de Protexcord."""

from protexcord.notifiers.base import Notifier, SnapshotProvider, WebhookUrlProvider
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
    "Notifier",
    "ProtexcordBot",
    "SnapshotProvider",
    "TwilioWhatsAppNotifier",
    "WebhookUrlProvider",
    "build_event_embed",
    "build_notifiers",
    "build_status_embed",
]
