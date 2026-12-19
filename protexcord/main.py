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
from protexcord.notifier import ProtexcordBot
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
    """Orchestre la scrutation de la centrale et l'envoi vers Discord."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.client = ProtexiomClient(config)
        self._last_status: AlarmStatus | None = None
        self._online: bool = False
        self._last_error: str | None = None
        self._consecutive_failures: int = 0
        self._offline_alert_sent: bool = False
        self._poll_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self.bot = ProtexcordBot(
            config=config,
            get_snapshot=self.get_snapshot,
            on_ready_callback=self._on_bot_ready,
        )

    def get_snapshot(self) -> tuple[AlarmStatus | None, bool, str | None]:
        return self._last_status, self._online, self._last_error

    async def _on_bot_ready(self) -> None:
        await self.bot.send_event(
            AlarmEvent(
                code="service_started",
                title="Protexcord démarré",
                description=(
                    f"Version `{__version__}` en ligne. "
                    f"Scrutation toutes les `{self.config.poll_interval:.0f}s`."
                ),
                severity=Severity.INFO,
            )
        )
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._poll_loop())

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
                    await self.bot.send_event(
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
                    await self.bot.send_event(
                        AlarmEvent(
                            code="alarm_online",
                            title="Connexion rétablie avec la centrale",
                            description=f"La centrale répond de nouveau sur `{status.host}`.",
                            severity=Severity.RECOVERY,
                        )
                    )
                elif self._last_status is None:
                    logger.info("Premier état récupéré depuis %s", status.host)
                    await self.bot.send_status()

                events = diff_statuses(self._last_status, status)
                for event in events:
                    logger.info("Événement détecté : %s", event.title)
                    await self.bot.send_event(event)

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
            await self.bot.start(self.config.discord_bot_token)
        finally:
            self._stop_event.set()
            if self._poll_task is not None:
                self._poll_task.cancel()
                try:
                    await self._poll_task
                except asyncio.CancelledError:
                    pass
            await self.client.close()
            if not self.bot.is_closed():
                await self.bot.close()

    def request_stop(self) -> None:
        logger.info("Arrêt demandé...")
        self._stop_event.set()
        asyncio.create_task(self.bot.close())


async def _run_probe(config: Config) -> int:
    async with ProtexiomClient(config) as client:
        report = await client.probe()
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="protexcord",
        description="Passerelle IP locale Somfy Protexiom vers Discord.",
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
        "--version",
        action="version",
        version=f"protexcord {__version__}",
    )
    return parser


def cli(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        config = Config.from_env(args.env_file, require_discord=not args.probe)
    except ConfigError as exc:
        print(f"Erreur de configuration : {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    setup_logging(config.log_level)

    if args.check:
        print(
            f"Configuration valide (cible Discord : {config.discord_target_type} "
            f"{config.discord_target_id}, auth carte : {'oui' if config.has_auth else 'non'})."
        )
        return

    if args.probe:
        try:
            code = asyncio.run(_run_probe(config))
        except ProtexiomError as exc:
            print(f"Erreur probe : {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        raise SystemExit(code)

    runner = ServiceRunner(config)
    try:
        asyncio.run(runner.run())
    except KeyboardInterrupt:
        pass
