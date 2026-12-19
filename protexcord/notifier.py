"""Bot Discord pour l'envoi des alertes et les commandes de statut."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

import discord

from protexcord.config import Config
from protexcord.state import FAULT_META, ZONE_LABELS, AlarmEvent, AlarmStatus, Severity

logger = logging.getLogger(__name__)

_SEVERITY_COLOR: dict[Severity, int] = {
    Severity.INFO: 0x3498DB,
    Severity.WARNING: 0xF39C12,
    Severity.CRITICAL: 0xE74C3C,
    Severity.RECOVERY: 0x2ECC71,
}

_SEVERITY_EMOJI: dict[Severity, str] = {
    Severity.INFO: "ℹ️",
    Severity.WARNING: "⚠️",
    Severity.CRITICAL: "🚨",
    Severity.RECOVERY: "✅",
}


def build_event_embed(event: AlarmEvent) -> discord.Embed:
    emoji = _SEVERITY_EMOJI.get(event.severity, "ℹ️")
    embed = discord.Embed(
        title=f"{emoji} {event.title}",
        description=event.description,
        color=_SEVERITY_COLOR.get(event.severity, 0x3498DB),
        timestamp=event.timestamp,
    )
    if event.details:
        embed.add_field(name="Détails", value=event.details[:1024], inline=False)
    embed.set_footer(text="Protexcord • Somfy Protexiom")
    return embed


def build_status_embed(
    status: AlarmStatus | None, online: bool, last_error: str | None
) -> discord.Embed:
    if not online or status is None:
        embed = discord.Embed(
            title="🔴 Centrale Somfy Protexiom hors ligne",
            description=last_error or "Aucune donnée reçue pour le moment.",
            color=_SEVERITY_COLOR[Severity.CRITICAL],
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text="Protexcord • Somfy Protexiom")
        return embed

    if status.has_critical_fault:
        color = _SEVERITY_COLOR[Severity.CRITICAL]
        title = "🚨 État de l'alarme — Alerte critique"
    elif status.active_faults:
        color = _SEVERITY_COLOR[Severity.WARNING]
        title = "⚠️ État de l'alarme — Défaut détecté"
    else:
        color = _SEVERITY_COLOR[Severity.RECOVERY]
        title = "✅ État de l'alarme — Normal"

    embed = discord.Embed(
        title=title,
        color=color,
        timestamp=status.fetched_at,
    )

    if status.zones:
        zone_lines = [
            f"{'🟢' if armed else '⚪'} **{ZONE_LABELS.get(k, k)}** : "
            f"{'Armée' if armed else 'Désarmée'}"
            for k, armed in sorted(status.zones.items())
        ]
        embed.add_field(name="Zones", value="\n".join(zone_lines), inline=False)

    if status.faults:
        fault_lines = [
            f"{'🔴' if faulty else '🟢'} **{FAULT_META[k][0] if k in FAULT_META else k}** : "
            f"{'DÉFAUT' if faulty else 'OK'}"
            for k, faulty in sorted(status.faults.items())
        ]
        embed.add_field(name="Contrôles", value="\n".join(fault_lines), inline=False)

    if status.host:
        embed.add_field(name="IP centrale", value=f"`{status.host}`", inline=True)
    if status.gsm_signal and status.gsm_signal != "-":
        embed.add_field(name="Signal GSM", value=f"`{status.gsm_signal}`", inline=True)

    embed.set_footer(text="Protexcord • Somfy Protexiom")
    return embed


class ProtexcordBot(discord.Client):
    """Client Discord minimaliste dédié aux alertes Protexiom."""

    def __init__(
        self,
        config: Config,
        get_snapshot: Callable[[], tuple[AlarmStatus | None, bool, str | None]],
        on_ready_callback: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        intents = discord.Intents.default()
        if config.discord_target_type == "channel":
            intents.message_content = True
        super().__init__(intents=intents)
        self.config = config
        self._get_snapshot = get_snapshot
        self._on_ready_callback = on_ready_callback
        self._target: discord.abc.Messageable | None = None
        self._ready_once = False

    async def on_ready(self) -> None:
        logger.info(
            "Connecté à Discord en tant que %s (ID: %s)",
            self.user,
            self.user.id if self.user else "?",
        )
        await self._resolve_target()
        if not self._ready_once and self._on_ready_callback is not None:
            self._ready_once = True
            await self._on_ready_callback()

    async def _resolve_target(self) -> discord.abc.Messageable | None:
        if self._target is not None:
            return self._target
        target_id = self.config.discord_target_id
        try:
            if self.config.discord_target_type == "channel":
                channel = self.get_channel(target_id) or await self.fetch_channel(target_id)
                if isinstance(channel, discord.abc.Messageable):
                    self._target = channel
                else:
                    logger.error(
                        "Le salon Discord %s ne permet pas l'envoi de messages.", target_id
                    )
            else:
                user = self.get_user(target_id) or await self.fetch_user(target_id)
                self._target = user
            logger.info(
                "Cible Discord résolue : %s (%s)",
                self.config.discord_target_type,
                target_id,
            )
        except discord.DiscordException as exc:
            logger.error("Impossible de résoudre la cible Discord %s : %s", target_id, exc)
        return self._target

    async def send_event(self, event: AlarmEvent) -> bool:
        target = await self._resolve_target()
        if target is None:
            logger.error("Alerte non envoyée (cible Discord indisponible) : %s", event.title)
            return False
        embed = build_event_embed(event)
        try:
            await target.send(embed=embed)
            return True
        except discord.DiscordException as exc:
            logger.error("Échec d'envoi Discord : %s", exc)
            return False

    async def send_status(self, destination: discord.abc.Messageable | None = None) -> bool:
        target = destination or await self._resolve_target()
        if target is None:
            return False
        status, online, last_error = self._get_snapshot()
        embed = build_status_embed(status, online, last_error)
        try:
            await target.send(embed=embed)
            return True
        except discord.DiscordException as exc:
            logger.error("Échec d'envoi du statut Discord : %s", exc)
            return False

    def _is_authorized_message(self, message: discord.Message) -> bool:
        if message.author.bot:
            return False
        if self.config.discord_target_type == "channel":
            return message.channel.id == self.config.discord_target_id
        return message.author.id == self.config.discord_target_id and isinstance(
            message.channel, discord.DMChannel
        )

    async def on_message(self, message: discord.Message) -> None:
        if not self._is_authorized_message(message):
            return
        content = message.content.strip().lower()
        if content == "!status":
            await self.send_status(destination=message.channel)
        elif content == "!ping":
            latency_ms = round(self.latency * 1000)
            await message.channel.send(f"🏓 Pong ! (latence Discord : `{latency_ms} ms`)")
