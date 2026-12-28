"""Traitement centralisé des commandes utilisateur (Discord et WhatsApp)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

CommandKind = Literal["status", "text"]

_KNOWN_COMMANDS = {"status", "ping", "webhook", "help"}


@dataclass(frozen=True, slots=True)
class CommandContext:
    """Contexte transmis au routeur de commandes."""

    source: str
    latency_ms: int | None = None
    webhook_url: str | None = None
    online: bool = False


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Résultat agnostique du canal à renvoyer à l'utilisateur."""

    kind: CommandKind
    text: str | None = None


def parse_command(raw_text: str, *, allow_without_prefix: bool = False) -> str | None:
    """Extrait le nom de commande normalisé depuis un message texte."""
    content = raw_text.strip().lower()
    if not content:
        return None
    if content.startswith("!"):
        cmd = content[1:].strip().split(maxsplit=1)[0]
        return cmd if cmd in _KNOWN_COMMANDS else None
    if allow_without_prefix:
        cmd = content.split(maxsplit=1)[0]
        return cmd if cmd in _KNOWN_COMMANDS else None
    return None


def handle_command(
    raw_text: str,
    ctx: CommandContext,
    *,
    allow_without_prefix: bool = False,
) -> CommandResult | None:
    """Évalue une commande utilisateur et retourne la réponse attendue."""
    command = parse_command(raw_text, allow_without_prefix=allow_without_prefix)
    if command is None:
        return None

    if command == "status":
        return CommandResult(kind="status")

    if command == "ping":
        if ctx.latency_ms is not None:
            return CommandResult(
                kind="text",
                text=f"🏓 Pong ! (latence {ctx.source} : `{ctx.latency_ms} ms`)",
            )
        state = "en ligne" if ctx.online else "hors ligne"
        return CommandResult(
            kind="text",
            text=f"🏓 Pong ! Passerelle active (centrale : {state}).",
        )

    if command == "webhook":
        if ctx.webhook_url:
            return CommandResult(
                kind="text",
                text=f"🔗 URL webhook Twilio actuelle :\n{ctx.webhook_url}",
            )
        return CommandResult(
            kind="text",
            text="ℹ️ Aucune URL webhook ngrok détectée pour le moment.",
        )

    if command == "help":
        lines = [
            "Commandes disponibles :",
            "• `!status` — État complet de la centrale",
            "• `!ping` — Vérifier que la passerelle répond",
        ]
        if ctx.webhook_url or ctx.source.lower() == "whatsapp":
            lines.append("• `!webhook` — Afficher l'URL webhook Twilio actuelle")
        lines.append("• `!help` — Afficher cette aide")
        return CommandResult(kind="text", text="\n".join(lines))

    return None
