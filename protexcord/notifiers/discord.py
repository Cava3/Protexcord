"""Canal de notification et commandes Discord."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

import discord

from protexcord.commands import CommandContext, handle_command
from protexcord.config import Config
from protexcord.formatting import SEVERITY_EMOJI, active_sensor_sections, truncate_message
from protexcord.notifications import NotificationPreferences
from protexcord.notifiers.base import (
    CommandActionCallback,
    SnapshotProvider,
    WebhookUrlProvider,
)
from protexcord.state import FAULT_META, ZONE_LABELS, AlarmEvent, AlarmStatus, Severity

logger = logging.getLogger(__name__)

_SEVERITY_COLOR: dict[Severity, int] = {
    Severity.INFO: 0x3498DB,
    Severity.WARNING: 0xF39C12,
    Severity.CRITICAL: 0xE74C3C,
    Severity.RECOVERY: 0x2ECC71,
}


def build_event_embed(event: AlarmEvent) -> discord.Embed:
    emoji = SEVERITY_EMOJI.get(event.severity, "ℹ️")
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

    sensor_sections = active_sensor_sections(status)
    if sensor_sections:
        sensor_lines = [f"{label} : **{names}**" for label, names in sensor_sections]
        embed.add_field(
            name="Capteurs signalés",
            value="\n".join(sensor_lines)[:1024],
            inline=False,
        )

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
        get_snapshot: SnapshotProvider,
        on_ready_callback: Callable[[], Awaitable[None]] | None = None,
        get_webhook_url: WebhookUrlProvider | None = None,
        notif_prefs: NotificationPreferences | None = None,
        action_handler: CommandActionCallback | None = None,
    ) -> None:
        intents = discord.Intents.default()
        if config.discord_target_type == "channel":
            intents.message_content = True
        super().__init__(intents=intents)
        self.config = config
        self._get_snapshot = get_snapshot
        self._on_ready_callback = on_ready_callback
        self._get_webhook_url = get_webhook_url
        self._notif_prefs = notif_prefs
        self._action_handler = action_handler
        self._target: discord.abc.Messageable | None = None
        self._ready_once = False
        self._ready_event = asyncio.Event()

    async def wait_until_initialized(self, timeout: float = 15.0) -> bool:
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False

    async def on_ready(self) -> None:
        logger.info(
            "Connecté à Discord en tant que %s (ID: %s)",
            self.user,
            self.user.id if self.user else "?",
        )
        await self._resolve_target()
        self._ready_event.set()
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

    async def send_status(
        self,
        destination: discord.abc.Messageable | None = None,
        *,
        status: AlarmStatus | None = None,
        online: bool | None = None,
        last_error: str | None = None,
    ) -> bool:
        target = destination or await self._resolve_target()
        if target is None:
            return False
        if online is None:
            status, online, last_error = self._get_snapshot()
        embed = build_status_embed(status, online, last_error)
        try:
            await target.send(embed=embed)
            return True
        except discord.DiscordException as exc:
            logger.error("Échec d'envoi du statut Discord : %s", exc)
            return False

    async def send_text(self, text: str) -> bool:
        target = await self._resolve_target()
        if target is None:
            logger.error("Message texte non envoyé (cible Discord indisponible).")
            return False
        try:
            await target.send(truncate_message(text, limit=1900))
            return True
        except discord.DiscordException as exc:
            logger.error("Échec d'envoi texte Discord : %s", exc)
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
        _, online, _ = self._get_snapshot()
        webhook_url = self._get_webhook_url() if self._get_webhook_url is not None else None
        ctx = CommandContext(
            source="Discord",
            latency_ms=round(self.latency * 1000),
            webhook_url=webhook_url,
            online=online,
            notif_prefs=self._notif_prefs,
            prefix="!",
        )
        result = handle_command(message.content, ctx, allow_without_prefix=False)
        if result is None:
            return
        if result.kind == "status":
            await self.send_status(destination=message.channel)
        elif result.kind == "text":
            if result.text:
                await message.channel.send(truncate_message(result.text, limit=1900))
        elif self._action_handler is not None:
            reply = await self._action_handler(result, ctx)
            await message.channel.send(truncate_message(reply, limit=1900))
        elif result.text:
            await message.channel.send(truncate_message(result.text, limit=1900))
        else:
            await message.channel.send("⚠️ Cette commande n'est pas disponible actuellement.")


class DiscordNotifier:
    """Adaptateur Notifier gérant le cycle de vie non bloquant de ProtexcordBot."""

    name = "discord"

    def __init__(
        self,
        config: Config,
        get_snapshot: SnapshotProvider,
        get_webhook_url: WebhookUrlProvider | None = None,
        notif_prefs: NotificationPreferences | None = None,
        action_handler: CommandActionCallback | None = None,
    ) -> None:
        self.config = config
        self.bot = ProtexcordBot(
            config=config,
            get_snapshot=get_snapshot,
            get_webhook_url=get_webhook_url,
            notif_prefs=notif_prefs,
            action_handler=action_handler,
        )
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._run_bot(), name="protexcord-discord")
        ready = await self.bot.wait_until_initialized(timeout=15.0)
        if not ready:
            logger.warning(
                "Le bot Discord n'est pas encore prêt après 15s ; démarrage poursuivi."
            )

    async def _run_bot(self) -> None:
        try:
            await self.bot.start(self.config.discord_bot_token)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Erreur fatale du client Discord.")

    async def close(self) -> None:
        if not self.bot.is_closed():
            await self.bot.close()
        if self._task is not None:
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def send_event(self, event: AlarmEvent) -> bool:
        return await self.bot.send_event(event)

    async def send_status(
        self,
        status: AlarmStatus | None,
        online: bool,
        last_error: str | None,
    ) -> bool:
        return await self.bot.send_status(status=status, online=online, last_error=last_error)

    async def send_text(self, text: str) -> bool:
        return await self.bot.send_text(text)
