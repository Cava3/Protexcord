"""Point d'entrée CLI de Protexcord."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

from protexcord import __version__
from protexcord.config import Config, ConfigError
from protexcord.discovery import discover_alarms
from protexcord.formatting import format_webhook_notification
from protexcord.ngrok import NgrokMonitor
from protexcord.notifiers import TwilioWhatsAppNotifier
from protexcord.protexiom import ProtexiomClient, ProtexiomError
from protexcord.service import ServiceRunner
from protexcord.updater import UpdateError, perform_update

DEFAULT_ENV_FILE = Path("/etc/protexcord/protexcord.env")


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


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
        "--update",
        nargs="?",
        const="",
        default=None,
        metavar="COMMIT",
        help=(
            "Met à jour Protexcord (branche main, ou un début de hash de commit Git optionnel) "
            "et redémarre le service."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"protexcord {__version__}",
    )
    return parser


def cli(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)

    if args.update is not None:
        setup_logging("INFO")
        commit_ref = args.update.strip() or None
        try:
            resolved = perform_update(commit_ref)
        except UpdateError as exc:
            print(f"Erreur de mise à jour : {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        print(f"Protexcord mis à jour vers le commit {resolved[:12]}.")
        return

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
