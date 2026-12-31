"""Orchestrateur principal du service Protexcord."""

from __future__ import annotations

import asyncio
import logging
import signal
import time
from dataclasses import replace
from pathlib import Path
from typing import Literal

from protexcord import __version__
from protexcord.commands import CommandContext, CommandResult
from protexcord.config import Config
from protexcord.formatting import (
    format_batteries_list,
    format_elements_list,
    format_webhook_notification,
)
from protexcord.ngrok import NgrokMonitor, WebhookChange
from protexcord.notifications import (
    NotificationPreferences,
    NotificationType,
    infer_notification_type,
)
from protexcord.notifiers import build_notifiers
from protexcord.protexiom import PartialZoneCommandError, ProtexiomClient, ProtexiomError
from protexcord.queue import NotificationQueue
from protexcord.state import (
    AlarmEvent,
    AlarmStatus,
    ElementStatus,
    Severity,
    diff_elements,
    diff_statuses,
)
from protexcord.storage import read_json_file, remove_file_quiet, write_json_atomic
from protexcord.system_info import (
    collect_system_info,
    format_duration,
    read_cpu_temperature_c,
    read_disk_usage,
)

logger = logging.getLogger(__name__)

# Alertes mises en pause pendant le mode silence (les alertes critiques d'intrusion,
# de perte de connexion et système restent actives).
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

_ZONE_LETTER_TO_KEY: dict[str, str] = {"A": "zone0", "B": "zone1", "C": "zone2"}

# Seuils de surveillance Raspberry Pi (avec hystérésis pour éviter le spam).
CPU_TEMP_ALERT_C = 85.0
CPU_TEMP_RECOVER_C = 80.0
DISK_USAGE_ALERT_PCT = 90.0
DISK_USAGE_RECOVER_PCT = 85.0
SYSTEM_CHECK_INTERVAL_SECONDS = 60.0

# Confirmation rapide après armement/désarmement (intervalle espacé pour limiter les logins sid).
COMMAND_CONFIRM_TIMEOUT_SECONDS = 12.0
COMMAND_CONFIRM_INTERVAL_SECONDS = 2.5

# Backoff exponentiel en cas d'échec d'authentification (évite le verrouillage de la centrale).
AUTH_BACKOFF_BASE_SECONDS = 60.0
AUTH_BACKOFF_MAX_SECONDS = 1800.0

# Intervalle de tentative de renvoi de la file d'attente réseau.
QUEUE_FLUSH_INTERVAL_SECONDS = 30.0


def _is_auth_error(exc: BaseException) -> bool:
    """Détecte une erreur d'authentification ou de carte nécessitant un backoff."""
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "authentification refusée",
            "authentification non configurée",
            "code manquant dans la carte",
            "coordonnée de carte introuvable",
            "aucun cookie de session",
            "error.htm",
        )
    )


def _load_cyclic_hours(path: Path, default: float) -> float:
    """Charge l'intervalle de test cyclique persisté, sinon retourne ``default``."""
    data = read_json_file(path)
    if isinstance(data, dict):
        raw = data.get("cyclic_test_interval_hours")
        if isinstance(raw, (int, float)) and raw >= 0:
            return float(raw)
    return default


def _save_cyclic_hours(path: Path, hours: float) -> None:
    """Persiste l'intervalle de test cyclique de façon atomique."""
    write_json_atomic(path, {"cyclic_test_interval_hours": hours}, prefix=".cyclic_")


def _load_silence_state(path: Path) -> tuple[float, tuple[str, ...]] | None:
    """Charge ``(until_epoch, restore_zones)`` depuis ``silence.json`` si valide."""
    data = read_json_file(path)
    if not isinstance(data, dict):
        return None
    until_epoch = data.get("until_epoch")
    raw_zones = data.get("restore_zones", [])
    if not isinstance(until_epoch, (int, float)):
        return None
    if not isinstance(raw_zones, list):
        raw_zones = []
    zones = tuple(
        str(z).strip().upper()
        for z in raw_zones
        if str(z).strip().upper() in _ZONE_LETTER_TO_KEY
    )
    return float(until_epoch), zones


def _save_silence_state(path: Path, until_epoch: float, restore_zones: tuple[str, ...]) -> None:
    """Persiste l'état du mode silence sur disque de façon atomique."""
    write_json_atomic(
        path,
        {
            "until_epoch": until_epoch,
            "restore_zones": list(restore_zones),
        },
        prefix=".silence_",
    )


class ServiceRunner:
    """Orchestre la scrutation de la centrale, les notifications, la file et ngrok."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.client = ProtexiomClient(config)
        self.notif_prefs = NotificationPreferences.load(config.notif_prefs_file)

        state_dir = config.notif_prefs_file.parent
        self._cyclic_state_file = state_dir / "cyclic_test.json"
        self._silence_state_file = state_dir / "silence.json"
        self._queue_state_file = state_dir / "retry_queue.json"

        self._cyclic_hours = _load_cyclic_hours(
            self._cyclic_state_file,
            config.cyclic_test_interval_hours,
        )
        self.queue = NotificationQueue(self._queue_state_file)
        self._network_down_detected: bool = not self.queue.is_empty

        self._started_at_monotonic = time.monotonic()

        self._last_status: AlarmStatus | None = None
        self._last_elements: tuple[ElementStatus, ...] | None = None
        self._last_details_fetch: float = 0.0
        self._online: bool = False
        self._last_error: str | None = None
        self._consecutive_failures: int = 0
        self._offline_alert_sent: bool = False
        self._auth_failures: int = 0
        self._auth_backoff_until: float = 0.0

        self._silence_until_epoch: float | None = None
        self._silence_restore_zones: tuple[str, ...] = ()
        self._silence_task: asyncio.Task[None] | None = None

        self._cpu_temp_alert_active: bool = False
        self._disk_alert_active: bool = False

        self._poll_task: asyncio.Task[None] | None = None
        self._ngrok_task: asyncio.Task[None] | None = None
        self._cyclic_task: asyncio.Task[None] | None = None
        self._queue_task: asyncio.Task[None] | None = None
        self._health_task: asyncio.Task[None] | None = None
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
        if self._silence_until_epoch is None:
            return None
        remaining = self._silence_until_epoch - time.time()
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

    def _is_event_permitted(self, event: AlarmEvent) -> bool:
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
        return True

    async def _emit_event(self, event: AlarmEvent, *, enqueue_on_failure: bool = True) -> bool:
        """Envoie un événement si autorisé, sinon le met en file d'attente sur échec réseau."""
        if not self._is_event_permitted(event):
            return False
        ok = await self.notifiers.send_event(event)
        if not ok and enqueue_on_failure:
            self._network_down_detected = True
            self.queue.enqueue(event)
            logger.warning(
                "Échec d'envoi de '%s' : mis en file d'attente (%d en attente).",
                event.code,
                len(self.queue),
            )
        elif ok and self._network_down_detected and self.queue.is_empty:
            self._network_down_detected = False
            await self._notify_internet_recovered()
        return ok

    async def _notify_internet_recovered(self, *, flushed_count: int = 0) -> None:
        extra = (
            f" ({flushed_count} notification(s) en attente transmise(s))"
            if flushed_count > 0
            else ""
        )
        event = AlarmEvent(
            code="internet_online",
            title="Connexion Internet rétablie",
            description=f"Les notifications vers Discord/WhatsApp fonctionnent de nouveau{extra}.",
            severity=Severity.RECOVERY,
            notif_type=NotificationType.INTERNET,
        )
        if self._is_event_permitted(event):
            await self.notifiers.send_event(event)

    async def flush_notification_queue(self) -> int:
        """Tente de vider la file d'attente de notifications différées."""
        if self.queue.is_empty:
            return 0
        sent = await self.queue.flush(self.notifiers.send_event)
        if sent > 0 and self.queue.is_empty:
            self._network_down_detected = False
            await self._notify_internet_recovered(flushed_count=sent)
        return sent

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

    async def _wait_for_zones_state(
        self,
        zones: tuple[str, ...],
        *,
        expected_armed: bool,
        timeout: float = COMMAND_CONFIRM_TIMEOUT_SECONDS,
        interval: float = COMMAND_CONFIRM_INTERVAL_SECONDS,
    ) -> tuple[bool, AlarmStatus | None]:
        """Relit ``status.xml`` jusqu'à confirmation rapide de l'état des zones."""
        deadline = time.monotonic() + timeout
        last_status: AlarmStatus | None = None
        while True:
            try:
                status = await self.client.fetch_status()
                last_status = status
                if self._last_elements is not None:
                    status = replace(status, elements=self._last_elements)
                self._last_status = status
                if all(
                    status.zones.get(_ZONE_LETTER_TO_KEY[z]) is expected_armed
                    for z in zones
                    if z in _ZONE_LETTER_TO_KEY
                ):
                    return True, status
            except ProtexiomError as exc:
                logger.debug("Attente confirmation zones : %s", exc)
                if _is_auth_error(exc):
                    return False, last_status
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False, last_status
            await asyncio.sleep(min(interval, remaining))

    async def control_alarm(
        self,
        action: Literal["arm", "disarm"],
        zones: tuple[str, ...],
    ) -> str:
        """Exécute une commande d'armement ou de désarmement avec confirmation rapide."""
        label_action = "d'armement" if action == "arm" else "de désarmement"
        expected_armed = action == "arm"
        zones_text = ", ".join(f"Zone {z}" for z in zones)
        try:
            if action == "arm":
                applied = await self.client.arm_zones(zones)
            else:
                applied = await self.client.disarm_zones(zones)
            zones_text = ", ".join(f"Zone {z}" for z in applied)
        except PartialZoneCommandError as exc:
            applied_txt = ", ".join(f"Zone {z}" for z in exc.applied_zones)
            failed_txt = ", ".join(f"Zone {z}" for z in exc.failed_zones)
            logger.warning("Commande %s partielle : %s", action, exc)
            return (
                f"⚠️ **Commande {label_action} appliquée partiellement !**\n"
                f"• Zones traitées : **{applied_txt}**\n"
                f"• Zones en échec : **{failed_txt}**\n"
                f"Vérifiez l'état actuel avec `!status`."
            )
        except ProtexiomError as exc:
            logger.warning("Échec commande %s (%s) : %s", action, zones_text, exc)
            return f"❌ Impossible d'envoyer la demande {label_action} ({zones_text}) : {exc}"

        confirmed, _ = await self._wait_for_zones_state(
            applied,
            expected_armed=expected_armed,
        )
        icon = "🛡️" if expected_armed else "🔓"
        state_word = "armée(s)" if expected_armed else "désarmée(s)"
        if confirmed:
            return f"{icon} Confirmation : **{zones_text}** {state_word}."
        return (
            f"{icon} Demande {label_action} envoyée pour **{zones_text}**, "
            "mais l'état n'est pas encore confirmé par la centrale "
            "(vérifiez avec `!status`)."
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
        report = format_elements_list(elements)
        if err:
            report += f"\n\n_(Dernières données en cache — erreur en direct : {err})_"
        return report

    async def get_batteries_report(self) -> str:
        elements, err = await self._fetch_elements_or_cached()
        report = format_batteries_list(elements, self._last_status)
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

    def _clear_silence_state(self) -> None:
        self._silence_until_epoch = None
        self._silence_restore_zones = ()
        remove_file_quiet(self._silence_state_file)

    async def _restore_persisted_silence(self) -> None:
        """Restaure ou clôt un mode silence interrompu par un redémarrage."""
        saved = _load_silence_state(self._silence_state_file)
        if saved is None:
            return
        until_epoch, restore_zones = saved
        remaining = until_epoch - time.time()
        self._silence_until_epoch = until_epoch
        self._silence_restore_zones = restore_zones
        if remaining <= 0:
            logger.info("Mode silence expiré pendant l'arrêt : réarmement immédiat.")
            await self._end_silence(manual=False)
        else:
            logger.info(
                "Reprise du mode silence persisté (reste %.0fs, zones=%s).",
                remaining,
                ",".join(restore_zones) or "aucune",
            )
            self._silence_task = asyncio.create_task(
                self._silence_timer(remaining),
                name="protexcord-silence",
            )

    async def _end_silence(self, *, manual: bool) -> str:
        restore_zones = self._silence_restore_zones
        self._clear_silence_state()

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
            event = AlarmEvent(
                code="silence_ended",
                title="Fin du mode silence",
                description=message,
                severity=Severity.WARNING if "Échec" in message else Severity.INFO,
            )
            ok = await self.notifiers.send_event(event)
            if not ok:
                self.queue.enqueue(event)
        return message

    async def _silence_timer(self, duration_seconds: float) -> None:
        try:
            await asyncio.sleep(max(0.0, duration_seconds))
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
        """Gère la commande ``silence [<durée>|stop]`` avec persistance sur disque."""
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
            current_status: AlarmStatus | None = None
            fetch_error: str | None = None
            try:
                current_status = await self.client.fetch_status()
                self._last_status = current_status
            except ProtexiomError as exc:
                fetch_error = str(exc)
                logger.warning("Impossible de relire status.xml avant silence : %s", exc)
                if self._last_status is not None:
                    current_status = self._last_status

            if current_status is None or not current_status.zones:
                detail = f" ({fetch_error})" if fetch_error else ""
                reason = (
                    "n'est pas initialisé"
                    if current_status is None
                    else "ne contient aucune zone (état non disponible)"
                )
                return (
                    "❌ Mode silence impossible : l'état actuel de la centrale "
                    f"{reason}{detail}.\n"
                    "Réessayez dès que la centrale est joignable (`!status`)."
                )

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

        until_epoch = time.time() + duration_seconds
        self._silence_restore_zones = restore_zones
        self._silence_until_epoch = until_epoch
        _save_silence_state(self._silence_state_file, until_epoch, restore_zones)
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

        if not self.queue.is_empty:
            lines.append(f"• File d'attente réseau : ⏳ {len(self.queue)} notification(s)")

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

    async def check_system_health(self) -> list[AlarmEvent]:
        """Vérifie température CPU (> 85 °C) et stockage `/` (> 90 %) avec hystérésis."""
        events: list[AlarmEvent] = []

        cpu_temp = read_cpu_temperature_c()
        if cpu_temp is not None:
            if not self._cpu_temp_alert_active and cpu_temp > CPU_TEMP_ALERT_C:
                self._cpu_temp_alert_active = True
                events.append(
                    AlarmEvent(
                        code="system_cpu_temp_high",
                        title="Température CPU élevée",
                        description=(
                            f"Le Raspberry Pi atteint **`{cpu_temp:.1f} °C`** "
                            f"(seuil : `{CPU_TEMP_ALERT_C:.0f} °C`)."
                        ),
                        severity=Severity.WARNING,
                        notif_type=NotificationType.SYSTEM,
                    )
                )
            elif self._cpu_temp_alert_active and cpu_temp < CPU_TEMP_RECOVER_C:
                self._cpu_temp_alert_active = False
                events.append(
                    AlarmEvent(
                        code="system_cpu_temp_ok",
                        title="Température CPU revenue à la normale",
                        description=(
                            f"La température CPU est redescendue à **`{cpu_temp:.1f} °C`**."
                        ),
                        severity=Severity.RECOVERY,
                        notif_type=NotificationType.SYSTEM,
                    )
                )

        disk = read_disk_usage("/")
        if disk is not None:
            used_gb, total_gb = disk
            if total_gb > 0:
                pct = (used_gb / total_gb) * 100.0
                if not self._disk_alert_active and pct > DISK_USAGE_ALERT_PCT:
                    self._disk_alert_active = True
                    events.append(
                        AlarmEvent(
                            code="system_disk_high",
                            title="Stockage presque plein",
                            description=(
                                f"La partition `/` est utilisée à **`{pct:.1f} %`** "
                                f"(`{used_gb:.1f} / {total_gb:.1f} Go`, seuil : "
                                f"`{DISK_USAGE_ALERT_PCT:.0f} %`)."
                            ),
                            severity=Severity.WARNING,
                            notif_type=NotificationType.SYSTEM,
                        )
                    )
                elif self._disk_alert_active and pct < DISK_USAGE_RECOVER_PCT:
                    self._disk_alert_active = False
                    events.append(
                        AlarmEvent(
                            code="system_disk_ok",
                            title="Stockage revenu sous le seuil",
                            description=(
                                f"La partition `/` est utilisée à **`{pct:.1f} %`** "
                                f"(`{used_gb:.1f} / {total_gb:.1f} Go`)."
                            ),
                            severity=Severity.RECOVERY,
                            notif_type=NotificationType.SYSTEM,
                        )
                    )

        for event in events:
            logger.info("Alerte système : %s", event.title)
            await self._emit_event(event)
        return events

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
            if _is_auth_error(exc):
                self._record_auth_failure(exc)
            return []

        self._reset_auth_backoff()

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

    async def _queue_flush_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=QUEUE_FLUSH_INTERVAL_SECONDS,
                )
                return
            except TimeoutError:
                pass
            if not self.queue.is_empty:
                await self.flush_notification_queue()

    async def _health_check_loop(self) -> None:
        while not self._stop_event.is_set():
            await self.check_system_health()
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=SYSTEM_CHECK_INTERVAL_SECONDS,
                )
                return
            except TimeoutError:
                pass

    def _record_auth_failure(self, exc: BaseException) -> float:
        self._auth_failures += 1
        delay = min(
            AUTH_BACKOFF_MAX_SECONDS,
            AUTH_BACKOFF_BASE_SECONDS * (2 ** (self._auth_failures - 1)),
        )
        self._auth_backoff_until = time.monotonic() + delay
        logger.warning(
            "Erreur d'authentification Protexiom (#%d) : nouvelle tentative dans %.0fs (%s)",
            self._auth_failures,
            delay,
            exc,
        )
        return delay

    def _reset_auth_backoff(self) -> None:
        self._auth_failures = 0
        self._auth_backoff_until = 0.0

    async def _poll_loop(self) -> None:
        logger.info("Démarrage de la boucle de scrutation Protexiom.")
        while not self._stop_event.is_set():
            now_monotonic = time.monotonic()
            if now_monotonic < self._auth_backoff_until:
                wait_s = min(
                    self.config.poll_interval,
                    max(1.0, self._auth_backoff_until - now_monotonic),
                )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=wait_s)
                    return
                except TimeoutError:
                    continue

            details_due = (
                self.config.protexiom_fetch_details
                and self.config.has_auth
                and (
                    self._last_elements is None
                    or (now_monotonic - self._last_details_fetch)
                    >= self.config.protexiom_details_interval
                )
            )
            fetched_elements_in_cycle = False
            element_events: list[AlarmEvent] = []
            try:
                if details_due:
                    status, fresh_elements = await self.client.fetch_status_and_elements()
                    self._last_details_fetch = now_monotonic
                    previous_elements = self._last_elements
                    self._last_elements = tuple(fresh_elements)
                    element_events = diff_elements(previous_elements, self._last_elements)
                    fetched_elements_in_cycle = True
                else:
                    status = await self.client.fetch_status()
            except ProtexiomError as exc:
                self._consecutive_failures += 1
                self._last_error = str(exc)
                if _is_auth_error(exc):
                    self._record_auth_failure(exc)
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
                self._reset_auth_backoff()

                if (
                    not fetched_elements_in_cycle
                    and self._should_fetch_details(previous_status, status, now_monotonic)
                ):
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

            await self.flush_notification_queue()
            await self._announce_startup()
            await self._restore_persisted_silence()
            self._poll_task = asyncio.create_task(self._poll_loop(), name="protexcord-poll")
            self._cyclic_task = asyncio.create_task(
                self._cyclic_test_loop(),
                name="protexcord-cyclic-test",
            )
            self._queue_task = asyncio.create_task(
                self._queue_flush_loop(),
                name="protexcord-queue-flush",
            )
            self._health_task = asyncio.create_task(
                self._health_check_loop(),
                name="protexcord-health-check",
            )
            await self._stop_event.wait()
        finally:
            self._stop_event.set()
            for task in (
                self._poll_task,
                self._ngrok_task,
                self._cyclic_task,
                self._silence_task,
                self._queue_task,
                self._health_task,
            ):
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
