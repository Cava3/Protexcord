"""Point d'entrée principal et CLI de Protexcord."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from pathlib import Path

from protexcord import __version__
from protexcord.config import Config, ConfigError
from protexcord.formatting import format_webhook_notification
from protexcord.ngrok import NgrokMonitor, WebhookChange
from protexcord.notifiers import TwilioWhatsAppNotifier, build_notifiers
from protexcord.protexiom import ProtexiomClient, ProtexiomError
from protexcord.state import AlarmEvent, AlarmStatus, Severity, diff_statuses

logger = logging.getLogger(__name__)

DEFAULT_ENV_FILE = Path("/etc/protexcord/protexcord.env")


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


class ServiceRunner:
    """Orchestre la scrutation de la centrale, les canaux de notification et ngrok."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.client = ProtexiomClient(config)
        self._last_status: AlarmStatus | None = None
        self._online: bool = False
        self._last_error: str | None = None
        self._consecutive_failures: int = 0
        self._offline_alert_sent: bool = False
        self._poll_task: asyncio.Task[None] | None = None
        self._ngrok_task: asyncio.Task[None] | None = None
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
        )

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
        await self.notifiers.send_event(
            AlarmEvent(
                code="service_started",
                title="Protexcord démarré",
                description=(
                    f"Version `{__version__}` en ligne (canaux : {channels}). "
                    f"Scrutation toutes les `{self.config.poll_interval:.0f}s`."
                ),
                severity=Severity.INFO,
                details=details,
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
                    await self.notifiers.send_event(
                        AlarmEvent(
                            code="alarm_offline",
                            title="Centrale Protexiom injoignable",
                            description=(
                                f"Aucune réponse après **{self._consecutive_failures}** "
                                f"tentatives consécutives."
                            ),
                            severity=Severity.CRITICAL,
                            details=str(exc),
                        )
                    )
            else:
                was_offline_alerted = self._offline_alert_sent
                self._consecutive_failures = 0
                self._last_error = None
                self._online = True
                self._offline_alert_sent = False

                if was_offline_alerted:
                    await self.notifiers.send_event(
                        AlarmEvent(
                            code="alarm_online",
                            title="Connexion rétablie avec la centrale",
                            description=f"La centrale répond de nouveau sur `{status.host}`.",
                            severity=Severity.RECOVERY,
                        )
                    )
                elif self._last_status is None:
                    logger.info("Premier état récupéré depuis %s", status.host)
                    await self.notifiers.send_status(status, True, None)

                events = diff_statuses(self._last_status, status)
                for event in events:
                    logger.info("Événement détecté : %s", event.title)
                    await self.notifiers.send_event(event)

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
            await self._stop_event.wait()
        finally:
            self._stop_event.set()
            for task in (self._poll_task, self._ngrok_task):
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
    try:
        config = Config.from_env(args.env_file, require_notifiers=not args.probe)
    except ConfigError as exc:
        print(f"Erreur de configuration : {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    setup_logging(config.log_level)

    if args.check:
        parts = [f"canaux : {', '.join(config.enabled_channels)}"]
        if config.discord_enabled:
            parts.append(f"Discord : {config.discord_target_type} {config.discord_target_id}")
        if config.whatsapp_enabled:
            parts.append(f"WhatsApp : {len(config.whatsapp_recipients)} destinataire(s)")
        parts.append(f"auth carte : {'oui' if config.has_auth else 'non'}")
        print(f"Configuration valide ({', '.join(parts)}).")
        return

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
