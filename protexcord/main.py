"""Point d'entrée principal et CLI de Protexcord."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Literal

from protexcord import __version__
from protexcord.commands import CommandContext, CommandResult
from protexcord.config import Config, ConfigError
from protexcord.discovery import discover_alarms
from protexcord.formatting import format_webhook_notification
from protexcord.ngrok import NgrokMonitor, WebhookChange
from protexcord.notifications import (
    NotificationPreferences,
    NotificationType,
    infer_notification_type,
)
from protexcord.notifiers import TwilioWhatsAppNotifier, build_notifiers
from protexcord.protexiom import ProtexiomClient, ProtexiomError
from protexcord.state import (
    AlarmEvent,
    AlarmStatus,
    ElementStatus,
    Severity,
    diff_elements,
    diff_statuses,
)
from protexcord.system_info import collect_system_info, format_duration

logger = logging.getLogger(__name__)

DEFAULT_ENV_FILE = Path("/etc/protexcord/protexcord.env")

# Alertes mises en pause pendant le mode silence (les alertes critiques d'intrusion
# et de perte de connexion restent actives).
_SILENCE_MUTED_TYPES: frozenset[NotificationType] = frozenset(
    {
        NotificationType.ARM,
        NotificationType.DISARM,
        NotificationType.SENSOR,
        NotificationType.BATTERY,
        NotificationType.RADIO,
        NotificationType.CYCLIC_TEST,
    }
)


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _load_cyclic_hours(path: Path, default: float) -> float:
    """Charge l'intervalle de test cyclique persisté, sinon retourne `default`."""
    if not path.is_file():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        raw = data.get("cyclic_test_interval_hours")
        if isinstance(raw, (int, float)) and raw >= 0:
            return float(raw)
    except (OSError, json.JSONDecodeError, AttributeError) as exc:
        logger.warning("Impossible de lire %s (%s) ; valeur par défaut conservée.", path, exc)
    return default


def _save_cyclic_hours(path: Path, hours: float) -> None:
    """Persiste l'intervalle de test cyclique de façon atomique."""
    payload = json.dumps({"cyclic_test_interval_hours": hours}, indent=2) + "\n"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".cyclic_",
            suffix=".tmp",
            dir=str(path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                tmp_file.write(payload)
            os.replace(tmp_name, path)
        except BaseException:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
    except OSError as exc:
        logger.error("Impossible d'enregistrer %s : %s", path, exc)


def _format_elements_list(elements: tuple[ElementStatus, ...]) -> str:
    """Formate la liste complète des capteurs et de leurs états."""
    lines = [f"**Capteurs connus ({len(elements)})**"]
    for el in sorted(elements, key=lambda item: item.name.lower()):
        issues: list[str] = []
        if el.tamper_or_alarm:
            issues.append("🚨 alarme/autoprotection")
        if el.door_open:
            issues.append("🚪 ouvert/déclenché")
        if el.battery_low:
            issues.append("🔋 pile faible")
        if el.radio_fault:
            issues.append("📡 défaut radio")
        if issues:
            lines.append(f"• **{el.name}** — {', '.join(issues)}")
        else:
            lines.append(f"• 🟢 **{el.name}** — OK")
    return "\n".join(lines)


def _format_batteries_list(
    elements: tuple[ElementStatus, ...] | None,
    status: AlarmStatus | None,
) -> str:
    """Formate la liste des capteurs ayant une batterie faible."""
    global_fault = bool(status and status.faults.get("defaut0"))
    if elements is None:
        if global_fault:
            return (
                "🔋 **Alerte piles active** (`defaut0` = `nok`), mais la liste détaillée "
                "des capteurs n'a pas encore pu être récupérée."
            )
        return (
            "ℹ️ La liste détaillée des capteurs n'est pas encore disponible "
            "(essayez `!ping` pour vérifier la communication avec la centrale)."
        )

    low = [el.name for el in sorted(elements, key=lambda item: item.name.lower()) if el.battery_low]
    if low:
        lines = [f"🔋 **Batteries faibles ({len(low)})**"]
        lines.extend(f"• **{name}**" for name in low)
        return "\n".join(lines)

    if global_fault:
        return (
            "🔋 La centrale signale un **défaut piles global** (`defaut0` = `nok`), "
            "mais aucun capteur individuel n'est remonté en pile faible "
            "(il peut s'agir de la centrale elle-même ou d'un équipement non listé)."
        )
    return f"🟢 Toutes les batteries sont OK ({len(elements)} capteur(s) vérifié(s))."


class ServiceRunner:
    """Orchestre la scrutation de la centrale, les canaux de notification et ngrok."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.client = ProtexiomClient(config)
        self.notif_prefs = NotificationPreferences.load(config.notif_prefs_file)
        self._cyclic_state_file = config.notif_prefs_file.with_name("cyclic_test.json")
        self._cyclic_hours = _load_cyclic_hours(
            self._cyclic_state_file,
            config.cyclic_test_interval_hours,
        )
        self._started_at_monotonic = time.monotonic()

        self._last_status: AlarmStatus | None = None
        self._last_elements: tuple[ElementStatus, ...] | None = None
        self._last_details_fetch: float = 0.0
        self._online: bool = False
        self._last_error: str | None = None
        self._consecutive_failures: int = 0
        self._offline_alert_sent: bool = False

        self._silence_until_monotonic: float | None = None
        self._silence_restore_zones: tuple[str, ...] = ()
        self._silence_task: asyncio.Task[None] | None = None

        self._poll_task: asyncio.Task[None] | None = None
        self._ngrok_task: asyncio.Task[None] | None = None
        self._cyclic_task: asyncio.Task[None] | None = None
        self._cyclic_changed_event = asyncio.Event()
        self._stop_event = asyncio.Event()

        self.ngrok_monitor: NgrokMonitor | None = None
        if config.whatsapp_enabled and (config.ngrok_enabled or config.whatsapp_webhook_public_url):
            self.ngrok_monitor = NgrokMonitor(
                config=config,
                on_change=self._on_webhook_change,
            )

        self.notifiers = build_notifiers(
            config=config,
            get_snapshot=self.get_snapshot,
            get_webhook_url=self.get_webhook_url,
            notif_prefs=self.notif_prefs,
            action_handler=self.handle_command_action,
        )

    @property
    def silence_remaining_seconds(self) -> float | None:
        if self._silence_until_monotonic is None:
            return None
        remaining = self._silence_until_monotonic - time.monotonic()
        return remaining if remaining > 0 else None

    def get_snapshot(self) -> tuple[AlarmStatus | None, bool, str | None]:
        return self._last_status, self._online, self._last_error

    def get_webhook_url(self) -> str | None:
        if self.ngrok_monitor is not None:
            return self.ngrok_monitor.current_webhook_url
        if self.config.whatsapp_webhook_public_url:
            return (
                f"{self.config.whatsapp_webhook_public_url.rstrip('/')}"
                f"{self.config.twilio_webhook_path}"
            )
        return None

    async def _emit_event(self, event: AlarmEvent) -> bool:
        """Envoie un événement uniquement si sa catégorie est activée et hors silence."""
        resolved_type = (
            event.notif_type
            if event.notif_type is not None
            else infer_notification_type(event.code)
        )
        if self.silence_remaining_seconds is not None and resolved_type in _SILENCE_MUTED_TYPES:
            logger.debug("Notification ignorée (mode silence actif) : %s", event.code)
            return False
        if not self.notif_prefs.is_event_allowed(event.code, resolved_type):
            logger.debug("Notification ignorée (désactivée par l'utilisateur) : %s", event.code)
            return False
        return await self.notifiers.send_event(event)

    async def handle_command_action(self, result: CommandResult, ctx: CommandContext) -> str:
        """Routeur asynchrone commun pour toutes les commandes nécessitant le service."""
        if result.kind in {"arm", "disarm"}:
            return await self.control_alarm(result.kind, result.zones)
        if result.kind == "sensors":
            return await self.get_sensors_report()
        if result.kind == "batteries":
            return await self.get_batteries_report()
        if result.kind == "silence":
            return await self.handle_silence(
                duration_seconds=result.duration_seconds,
                stop=result.stop_silence,
                prefix=ctx.prefix,
            )
        if result.kind == "ping":
            return await self.run_end_to_end_test(ctx)
        if result.kind == "infos":
            alarm_host = (
                self._last_status.host if self._last_status else self.config.protexiom_host
            )
            return collect_system_info(
                started_at_monotonic=self._started_at_monotonic,
                channels=self.config.enabled_channels,
                alarm_host=alarm_host,
                alarm_online=self._online,
                cyclic_hours=self._cyclic_hours,
                silence_remaining_seconds=self.silence_remaining_seconds,
            )
        if result.kind == "cycle":
            return self.handle_cycle(result.cycle_hours, prefix=ctx.prefix)
        return result.text or "⚠️ Action non prise en charge."

    async def control_alarm(
        self,
        action: Literal["arm", "disarm"],
        zones: tuple[str, ...],
    ) -> str:
        """Exécute une commande d'armement ou de désarmement sur la centrale."""
        label_action = "d'armement" if action == "arm" else "de désarmement"
        zones_text = ", ".join(f"Zone {z}" for z in zones)
        try:
            if action == "arm":
                applied = await self.client.arm_zones(zones)
            else:
                applied = await self.client.disarm_zones(zones)
            zones_text = ", ".join(f"Zone {z}" for z in applied)
        except ProtexiomError as exc:
            logger.warning("Échec commande %s (%s) : %s", action, zones_text, exc)
            return f"❌ Impossible d'envoyer la demande {label_action} ({zones_text}) : {exc}"

        icon = "🛡️" if action == "arm" else "🔓"
        return (
            f"{icon} Demande {label_action} envoyée pour **{zones_text}**.\n"
            "La confirmation apparaîtra dès la prochaine lecture de l'état de la centrale."
        )

    async def _fetch_elements_or_cached(
        self,
    ) -> tuple[tuple[ElementStatus, ...] | None, str | None]:
        """Tente un relevé frais des capteurs et retombe sur le cache en cas d'erreur."""
        if not self.config.has_auth:
            return self._last_elements, "Authentification carte non configurée."
        try:
            elements = await self.client.fetch_elements()
            self._last_elements = tuple(elements)
            self._last_details_fetch = time.monotonic()
            return self._last_elements, None
        except ProtexiomError as exc:
            logger.warning("Relevé frais des capteurs impossible : %s", exc)
            return self._last_elements, str(exc)

    async def get_sensors_report(self) -> str:
        elements, err = await self._fetch_elements_or_cached()
        if elements is None:
            reason = f" ({err})" if err else ""
            return f"⚠️ Impossible de récupérer la liste des capteurs{reason}."
        if not elements:
            note = f"\n_(Note : relevé en direct échoué : {err})_" if err else ""
            return f"ℹ️ Aucun capteur détecté dans la réponse de la centrale.{note}"
        report = _format_elements_list(elements)
        if err:
            report += f"\n\n_(Dernières données en cache — erreur en direct : {err})_"
        return report

    async def get_batteries_report(self) -> str:
        elements, err = await self._fetch_elements_or_cached()
        report = _format_batteries_list(elements, self._last_status)
        if err and elements is not None:
            report += f"\n\n_(Dernières données en cache — erreur en direct : {err})_"
        return report

    def _armed_zone_letters(self, status: AlarmStatus | None) -> tuple[str, ...]:
        if status is None:
            return ()
        mapping = {"zone0": "A", "zone1": "B", "zone2": "C"}
        return tuple(
            letter
            for key, letter in mapping.items()
            if status.zones.get(key, False)
        )

    async def _end_silence(self, *, manual: bool) -> str:
        restore_zones = self._silence_restore_zones
        self._silence_until_monotonic = None
        self._silence_restore_zones = ()

        current_task = asyncio.current_task()
        if self._silence_task is not None and self._silence_task is not current_task:
            self._silence_task.cancel()
            try:
                await self._silence_task
            except asyncio.CancelledError:
                pass
        self._silence_task = None

        header = "🔊 Mode silence arrêté." if manual else "🔊 Fin du mode silence."
        if restore_zones:
            zones_text = ", ".join(f"Zone {z}" for z in restore_zones)
            try:
                await self.client.arm_zones(restore_zones)
                message = (
                    f"{header}\n"
                    f"🛡️ Réactivation de l'alarme envoyée (**{zones_text}**)."
                )
            except ProtexiomError as exc:
                logger.error("Échec réarmement après mode silence (%s) : %s", zones_text, exc)
                message = (
                    f"{header}\n"
                    f"⚠️ **Échec de la réactivation automatique** ({zones_text}) : {exc}\n"
                    "Pensez à réarmer manuellement."
                )
        else:
            message = f"{header}\nL'alarme reste désarmée (elle n'était pas activée avant)."

        if not manual:
            await self.notifiers.send_event(
                AlarmEvent(
                    code="silence_ended",
                    title="Fin du mode silence",
                    description=message,
                    severity=Severity.WARNING if "Échec" in message else Severity.INFO,
                )
            )
        return message

    async def _silence_timer(self, duration_seconds: float) -> None:
        try:
            await asyncio.sleep(duration_seconds)
        except asyncio.CancelledError:
            return
        await self._end_silence(manual=False)

    async def handle_silence(
        self,
        *,
        duration_seconds: float | None,
        stop: bool,
        prefix: str = "!",
    ) -> str:
        """Gère la commande `silence [<durée>|stop]` avec désarmement/réarmement auto."""
        remaining = self.silence_remaining_seconds

        if stop:
            if remaining is None:
                return "ℹ️ Aucun mode silence n'est actif actuellement."
            return await self._end_silence(manual=True)

        if duration_seconds is None:
            if remaining is not None:
                zones_restore_txt = ", ".join(f"Zone {z}" for z in self._silence_restore_zones)
                restore_note = (
                    f"Zones à réactiver : **{zones_restore_txt}**"
                    if self._silence_restore_zones
                    else "L'alarme ne sera pas réactivée (elle n'était pas armée avant)."
                )
                return (
                    f"🔇 **Mode silence actif** — temps restant : `{format_duration(remaining)}`.\n"
                    f"{restore_note}\n"
                    f"Arrêter : `{prefix}silence stop`"
                )
            return (
                "ℹ️ **Mode silence inactif.**\n"
                f"Syntaxe : `{prefix}silence <durée>` (ex. `{prefix}silence 30m`, "
                f"`{prefix}silence 1h30`) ou `{prefix}silence stop`.\n"
                "L'alarme est désarmée pendant la durée choisie puis réactivée automatiquement "
                "uniquement si elle était armée avant."
            )

        # Prolongation d'un silence déjà actif : conserver l'état initial des zones !
        if remaining is not None:
            restore_zones = self._silence_restore_zones
        else:
            current_status = self._last_status
            try:
                current_status = await self.client.fetch_status()
            except ProtexiomError as exc:
                logger.warning("Impossible de relire status.xml avant silence : %s", exc)
            restore_zones = self._armed_zone_letters(current_status)

            if restore_zones:
                zones_text = ", ".join(f"Zone {z}" for z in restore_zones)
                try:
                    await self.client.disarm_zones(restore_zones)
                except ProtexiomError as exc:
                    return (
                        f"❌ Mode silence annulé : impossible de désarmer **{zones_text}** ({exc})."
                    )

        if self._silence_task is not None:
            self._silence_task.cancel()
            try:
                await self._silence_task
            except asyncio.CancelledError:
                pass

        self._silence_restore_zones = restore_zones
        self._silence_until_monotonic = time.monotonic() + duration_seconds
        self._silence_task = asyncio.create_task(
            self._silence_timer(duration_seconds),
            name="protexcord-silence",
        )

        duration_label = format_duration(duration_seconds)
        if restore_zones:
            zones_text = ", ".join(f"Zone {z}" for z in restore_zones)
            action_note = (
                f"🔓 **{zones_text}** désarmée(s) et sera/seront **réactivée(s)** "
                f"dans `{duration_label}`."
            )
        else:
            action_note = (
                f"ℹ️ L'alarme n'était pas armée : elle restera désarmée après `{duration_label}`."
            )
        return (
            f"🔇 **Mode silence activé pour `{duration_label}`.**\n"
            f"{action_note}\n"
            "_(Les alertes d'intrusion et de perte de connexion restent actives.)_\n"
            f"Arrêter plus tôt : `{prefix}silence stop`"
        )

    async def run_end_to_end_test(self, ctx: CommandContext) -> str:
        """Exécute un test de bout en bout (`!ping` / `!test`)."""
        lines = ["🏓 **Test de bout en bout Protexcord**"]
        if ctx.latency_ms is not None:
            lines.append(f"• Passerelle ({ctx.source}) : 🟢 OK (`{ctx.latency_ms} ms`)")
        else:
            lines.append(f"• Passerelle ({ctx.source}) : 🟢 OK")

        t0 = time.monotonic()
        try:
            status = await self.client.fetch_status()
            status_ms = round((time.monotonic() - t0) * 1000)
            zones = ", ".join(status.active_zones) or "aucune armée"
            lines.append(
                f"• Centrale (`status.xml`) : 🟢 OK (`{status.host}`, `{status_ms} ms`, {zones})"
            )
        except ProtexiomError as exc:
            lines.append(f"• Centrale (`status.xml`) : 🔴 ÉCHEC ({exc})")
            lines.append("• Auth carte & capteurs : ⏭️ ignoré (centrale injoignable)")
            return "\n".join(lines)

        if self.config.has_auth:
            t1 = time.monotonic()
            try:
                elements = await self.client.fetch_elements()
                auth_ms = round((time.monotonic() - t1) * 1000)
                self._last_elements = tuple(elements)
                self._last_details_fetch = time.monotonic()
                low_count = sum(1 for el in elements if el.battery_low)
                lines.append(
                    f"• Auth carte & capteurs : 🟢 OK (`{auth_ms} ms`, "
                    f"{len(elements)} capteur(s), {low_count} pile(s) faible(s))"
                )
            except ProtexiomError as exc:
                lines.append(f"• Auth carte & capteurs : 🔴 ÉCHEC ({exc})")
        else:
            lines.append("• Auth carte & capteurs : ⚪ non configurée")

        remaining = self.silence_remaining_seconds
        if remaining is not None:
            lines.append(f"• Mode silence : 🔇 actif (reste `{format_duration(remaining)}`)")

        return "\n".join(lines)

    def handle_cycle(self, hours: float | None, *, prefix: str = "!") -> str:
        """Affiche ou modifie l'intervalle du test cyclique (persisté)."""
        if hours is None:
            if self._cyclic_hours > 0:
                status_text = f"toutes les **{self._cyclic_hours:g} h**"
            else:
                status_text = "**désactivé**"
            notif_on = self.notif_prefs.is_enabled(NotificationType.CYCLIC_TEST)
            notif_note = (
                "🟢 Notifications `test` activées."
                if notif_on
                else f"⚪ Notifications `test` désactivées (`{prefix}notif test on` pour activer)."
            )
            return (
                f"⏱️ Test cyclique actuel : {status_text}.\n"
                f"{notif_note}\n"
                f"Syntaxe : `{prefix}cycle <heures>` (`0` pour désactiver)."
            )

        self._cyclic_hours = hours
        _save_cyclic_hours(self._cyclic_state_file, hours)
        self._cyclic_changed_event.set()

        if hours <= 0:
            return "⏱️ Test cyclique **désactivé**."

        msg = f"⏱️ Test cyclique réglé toutes les **{hours:g} h**."
        if not self.notif_prefs.is_enabled(NotificationType.CYCLIC_TEST):
            msg += (
                f"\n⚠️ Les notifications `test` sont actuellement désactivées "
                f"(`{prefix}notif test on` pour les recevoir)."
            )
        return msg

    async def _on_webhook_change(self, change: WebhookChange) -> bool:
        """Envoie l'URL webhook Twilio aux destinataires WhatsApp (avec repli Discord)."""
        logger.info("Notification URL webhook (%s) : %s", change.reason, change.webhook_url)
        message = format_webhook_notification(
            change.webhook_url,
            change.reason,
            previous_url=change.previous_url,
        )

        whatsapp = self.notifiers.get("whatsapp")
        discord = self.notifiers.get("discord")

        whatsapp_ok = False
        if whatsapp is not None:
            whatsapp_ok = await whatsapp.send_text(message)

        if not whatsapp_ok and discord is not None:
            fallback = (
                f"{message}\n\n"
                "⚠️ _(Impossible d'envoyer ce lien sur WhatsApp — pensez à vérifier la fenêtre "
                "24h Twilio ou TWILIO_CONTENT_SID.)_"
            )
            await discord.send_text(fallback)

        return whatsapp_ok

    async def _announce_startup(self) -> None:
        channels = ", ".join(self.config.enabled_channels)
        details: str | None = None
        if self.ngrok_monitor is not None and self.ngrok_monitor.current_webhook_url:
            details = f"Webhook WhatsApp : {self.ngrok_monitor.current_webhook_url}"
        await self._emit_event(
            AlarmEvent(
                code="service_started",
                title="Protexcord démarré",
                description=(
                    f"Version `{__version__}` en ligne (canaux : {channels}). "
                    f"Scrutation toutes les `{self.config.poll_interval:.0f}s`."
                ),
                severity=Severity.INFO,
                details=details,
                notif_type=NotificationType.STARTUP,
            )
        )

    def _should_fetch_details(
        self,
        previous: AlarmStatus | None,
        current: AlarmStatus,
        now_monotonic: float,
    ) -> bool:
        if not self.config.protexiom_fetch_details or not self.config.has_auth:
            return False
        if self._last_elements is None:
            return True
        if previous is not None and previous.faults != current.faults:
            return True
        return (now_monotonic - self._last_details_fetch) >= self.config.protexiom_details_interval

    async def _refresh_elements(self, now_monotonic: float) -> list[AlarmEvent]:
        try:
            elements = await self.client.fetch_elements()
        except ProtexiomError as exc:
            logger.warning("Échec lecture détaillée des capteurs : %s", exc)
            self._last_details_fetch = now_monotonic
            return []

        self._last_details_fetch = now_monotonic
        previous_elements = self._last_elements
        self._last_elements = tuple(elements)
        return diff_elements(previous_elements, self._last_elements)

    def _build_cyclic_test_description(self) -> str:
        if not self._online or self._last_status is None:
            return (
                "La passerelle Protexcord est active, mais la centrale est actuellement "
                "**hors ligne**."
            )
        zones = ", ".join(self._last_status.active_zones) or "aucune zone armée"
        faults = ", ".join(self._last_status.active_faults) or "aucun défaut actif"
        return (
            f"Passerelle active et centrale joignable sur `{self._last_status.host}`.\n"
            f"Zones armées : **{zones}** • Défauts : **{faults}**."
        )

    async def _cyclic_test_loop(self) -> None:
        while not self._stop_event.is_set():
            self._cyclic_changed_event.clear()
            interval_seconds = self._cyclic_hours * 3600.0
            if interval_seconds <= 0:
                stop_task = asyncio.create_task(self._stop_event.wait())
                change_task = asyncio.create_task(self._cyclic_changed_event.wait())
                done, pending = await asyncio.wait(
                    {stop_task, change_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if stop_task in done:
                    return
                continue

            stop_task = asyncio.create_task(self._stop_event.wait())
            change_task = asyncio.create_task(self._cyclic_changed_event.wait())
            done, pending = await asyncio.wait(
                {stop_task, change_task},
                timeout=interval_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if stop_task in done:
                return
            if change_task in done:
                continue

            await self._emit_event(
                AlarmEvent(
                    code="cyclic_test",
                    title="Test cyclique Protexcord",
                    description=self._build_cyclic_test_description(),
                    severity=Severity.INFO,
                    notif_type=NotificationType.CYCLIC_TEST,
                )
            )

    async def _poll_loop(self) -> None:
        logger.info("Démarrage de la boucle de scrutation Protexiom.")
        while not self._stop_event.is_set():
            try:
                status = await self.client.fetch_status()
            except ProtexiomError as exc:
                self._consecutive_failures += 1
                self._last_error = str(exc)
                logger.warning(
                    "Échec lecture Protexiom (%d/%d) : %s",
                    self._consecutive_failures,
                    self.config.offline_threshold,
                    exc,
                )
                if (
                    self._consecutive_failures >= self.config.offline_threshold
                    and not self._offline_alert_sent
                ):
                    self._online = False
                    self._offline_alert_sent = True
                    await self._emit_event(
                        AlarmEvent(
                            code="alarm_offline",
                            title="Centrale Protexiom injoignable",
                            description=(
                                f"Aucune réponse après **{self._consecutive_failures}** "
                                f"tentatives consécutives."
                            ),
                            severity=Severity.CRITICAL,
                            details=str(exc),
                            notif_type=NotificationType.DISCONNECT,
                        )
                    )
            else:
                was_offline_alerted = self._offline_alert_sent
                previous_status = self._last_status
                self._consecutive_failures = 0
                self._last_error = None
                self._online = True
                self._offline_alert_sent = False

                element_events: list[AlarmEvent] = []
                now_monotonic = time.monotonic()
                if self._should_fetch_details(previous_status, status, now_monotonic):
                    element_events = await self._refresh_elements(now_monotonic)
                if self._last_elements is not None:
                    status = replace(status, elements=self._last_elements)

                if was_offline_alerted:
                    await self._emit_event(
                        AlarmEvent(
                            code="alarm_online",
                            title="Connexion rétablie avec la centrale",
                            description=f"La centrale répond de nouveau sur `{status.host}`.",
                            severity=Severity.RECOVERY,
                            notif_type=NotificationType.DISCONNECT,
                        )
                    )
                elif previous_status is None:
                    logger.info("Premier état récupéré depuis %s", status.host)
                    await self.notifiers.send_status(status, True, None)

                for event in [*diff_statuses(previous_status, status), *element_events]:
                    logger.info("Événement détecté : %s", event.title)
                    await self._emit_event(event)

                self._last_status = status

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.config.poll_interval)
            except TimeoutError:
                pass

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.request_stop)
            except NotImplementedError:
                pass

        await self.client.start()
        try:
            await self.notifiers.start()

            if self.ngrok_monitor is not None:
                await self.ngrok_monitor.start()
                await self.ngrok_monitor.check_once()
                self._ngrok_task = asyncio.create_task(
                    self.ngrok_monitor.run(self._stop_event),
                    name="protexcord-ngrok",
                )

            await self._announce_startup()
            self._poll_task = asyncio.create_task(self._poll_loop(), name="protexcord-poll")
            self._cyclic_task = asyncio.create_task(
                self._cyclic_test_loop(),
                name="protexcord-cyclic-test",
            )
            await self._stop_event.wait()
        finally:
            self._stop_event.set()
            for task in (self._poll_task, self._ngrok_task, self._cyclic_task, self._silence_task):
                if task is not None:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            if self.ngrok_monitor is not None:
                await self.ngrok_monitor.close()
            await self.notifiers.close()
            await self.client.close()

    def request_stop(self) -> None:
        logger.info("Arrêt demandé...")
        self._stop_event.set()


async def _run_probe(config: Config) -> int:
    async with ProtexiomClient(config) as client:
        report = await client.probe()
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


async def _run_discover(
    config: Config,
    *,
    as_json: bool,
    timeout: float,
    full_scan: bool,
) -> int:
    alarms = await discover_alarms(
        port=config.protexiom_port,
        use_https=config.protexiom_use_https,
        timeout=timeout,
        full_scan=full_scan,
    )
    if as_json:
        print(json.dumps([alarm.to_dict() for alarm in alarms], indent=2, ensure_ascii=False))
        return 0 if alarms else 1

    if not alarms:
        print("Aucune centrale Somfy Protexiom détectée automatiquement sur le réseau local.")
        print(
            "Astuce : vérifiez le menu réseau/IP sur le clavier LCD de l'alarme ou la liste "
            "des appareils connectés de votre box/routeur."
        )
        return 1

    print(f"{len(alarms)} centrale(s) Somfy Protexiom détectée(s) :")
    for idx, alarm in enumerate(alarms, start=1):
        meta: list[str] = []
        if alarm.hostname:
            meta.append(f"hôte : {alarm.hostname}")
        if alarm.vendor and alarm.mac:
            meta.append(f"{alarm.vendor} ({alarm.mac})")
        elif alarm.mac:
            meta.append(f"MAC : {alarm.mac}")
        meta.append(f"source : {alarm.source}")
        zones = ", ".join(alarm.active_zones) or "aucune zone armée"
        print(f"  {idx}) {alarm.url} [{', '.join(meta)} — {zones}]")
    return 0


async def _run_notify_webhook(config: Config, timeout: float) -> int:
    if not config.whatsapp_enabled:
        print("WhatsApp n'est pas activé dans la configuration.", file=sys.stderr)
        return 1

    monitor = NgrokMonitor(config)
    await monitor.start()
    try:
        webhook_url = await monitor.wait_for_url(timeout=timeout)
        if not webhook_url:
            print(
                "Impossible de récupérer l'URL HTTPS ngrok dans le délai imparti.",
                file=sys.stderr,
            )
            return 1

        print(f"URL webhook Twilio détectée : {webhook_url}")
        notifier = TwilioWhatsAppNotifier(
            config=config,
            get_snapshot=lambda: (None, False, None),
            get_webhook_url=lambda: webhook_url,
            start_server=False,
        )
        await notifier.start()
        try:
            message = format_webhook_notification(
                webhook_url,
                "Installation de Protexcord",
            )
            sent = await notifier.send_text(message)
        finally:
            await notifier.close()

        if sent:
            monitor.mark_announced(webhook_url)
            print("URL webhook envoyée sur WhatsApp avec succès.")
            return 0

        print(
            "L'URL webhook n'a pas pu être envoyée sur WhatsApp "
            "(vérifiez la fenêtre 24h Twilio, le sandbox ou TWILIO_CONTENT_SID).",
            file=sys.stderr,
        )
        return 1
    finally:
        await monitor.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="protexcord",
        description="Passerelle IP locale Somfy Protexiom vers Discord et/ou WhatsApp (Twilio).",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_FILE if DEFAULT_ENV_FILE.is_file() else Path(".env"),
        help="Chemin du fichier de configuration (.env).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Valide la configuration et quitte.",
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help="Inspecte les endpoints HTTP de la centrale et affiche un rapport JSON.",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Tente de détecter automatiquement la centrale Somfy Protexiom sur le réseau local.",
    )
    parser.add_argument(
        "--discover-json",
        action="store_true",
        help="Affiche le résultat de --discover au format JSON.",
    )
    parser.add_argument(
        "--discover-timeout",
        type=float,
        default=1.5,
        help="Délai maximal par hôte lors de --discover (secondes).",
    )
    parser.add_argument(
        "--discover-all",
        action="store_true",
        help="Forcer le scan complet du sous-réseau /24 même si un nom/MAC Somfy répond.",
    )
    parser.add_argument(
        "--notify-webhook",
        action="store_true",
        help="Récupère l'URL webhook ngrok et l'envoie aux destinataires WhatsApp.",
    )
    parser.add_argument(
        "--webhook-timeout",
        type=float,
        default=20.0,
        help="Délai d'attente maximal de l'URL ngrok pour --notify-webhook (secondes).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"protexcord {__version__}",
    )
    return parser


def cli(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    is_discover = args.discover or args.discover_json
    require_notifiers = not (args.probe or is_discover)
    require_auth = not (args.probe or is_discover or args.notify_webhook)
    require_host = not is_discover
    try:
        config = Config.from_env(
            args.env_file,
            require_notifiers=require_notifiers,
            require_auth=require_auth,
            require_host=require_host,
        )
    except ConfigError as exc:
        print(f"Erreur de configuration : {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    setup_logging("ERROR" if args.discover_json else config.log_level)

    if args.check:
        parts = [f"canaux : {', '.join(config.enabled_channels)}"]
        if config.discord_enabled:
            parts.append(f"Discord : {config.discord_target_type} {config.discord_target_id}")
        if config.whatsapp_enabled:
            parts.append(f"WhatsApp : {len(config.whatsapp_recipients)} destinataire(s)")
        mode_label = (
            "réseau existant" if config.protexiom_connection_mode == "network" else "direct DHCP"
        )
        if config.protexiom_host:
            mode_label += f" ({config.base_url(config.protexiom_host)})"
        parts.append(f"connexion : {mode_label}")
        auth_label = f"oui ({len(config.protexiom_card)} codes)" if config.has_auth else "non"
        parts.append(f"auth carte : {auth_label}")
        print(f"Configuration valide ({', '.join(parts)}).")
        return

    if is_discover:
        code = asyncio.run(
            _run_discover(
                config,
                as_json=args.discover_json,
                timeout=max(0.3, args.discover_timeout),
                full_scan=args.discover_all,
            )
        )
        raise SystemExit(code)

    if args.probe:
        try:
            code = asyncio.run(_run_probe(config))
        except ProtexiomError as exc:
            print(f"Erreur probe : {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        raise SystemExit(code)

    if args.notify_webhook:
        code = asyncio.run(_run_notify_webhook(config, timeout=args.webhook_timeout))
        raise SystemExit(code)

    runner = ServiceRunner(config)
    try:
        asyncio.run(runner.run())
    except KeyboardInterrupt:
        pass
