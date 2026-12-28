"""Traitement centralisé des commandes utilisateur (Discord et WhatsApp)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

from protexcord.notifications import (
    NOTIFICATION_META,
    NotificationPreferences,
    parse_notification_type,
    parse_toggle_value,
)

CommandKind = Literal[
    "status",
    "text",
    "arm",
    "disarm",
    "sensors",
    "batteries",
    "silence",
    "ping",
    "infos",
    "cycle",
]

_COMMAND_ALIASES: dict[str, str] = {
    "status": "status",
    "capteurs": "capteurs",
    "capteur": "capteurs",
    "piles": "piles",
    "pile": "piles",
    "armer": "armer",
    "desarmer": "desarmer",
    "silence": "silence",
    "notif": "notif",
    "cycle": "cycle",
    "ping": "ping",
    "test": "ping",
    "infos": "infos",
    "info": "infos",
    "webhook": "webhook",
    "aide": "aide",
    "help": "aide",
}

_ALL_ZONES: tuple[str, ...] = ("A", "B", "C")

MAX_SILENCE_SECONDS = 24 * 3600
MIN_SILENCE_SECONDS = 10
MAX_CYCLE_HOURS = 720.0

_DURATION_FULL_RE = re.compile(
    r"^\s*(?:(\d+(?:[.,]\d+)?)\s*(?:j|d|jour|jours))?"
    r"\s*(?:(\d+(?:[.,]\d+)?)\s*(?:h|hr|heure|heures))?"
    r"\s*(?:(\d+(?:[.,]\d+)?)\s*(?:m|min|minute|minutes))?"
    r"\s*(?:(\d+(?:[.,]\d+)?)\s*(?:s|sec|seconde|secondes))?\s*$",
    re.IGNORECASE,
)
_COMPACT_HM_RE = re.compile(r"^\s*(\d+)h(\d{1,2})\s*$", re.IGNORECASE)
_BARE_NUMBER_RE = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*$")
_CYCLE_HOURS_RE = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*(?:h|heure|heures)?\s*$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class CommandContext:
    """Contexte transmis au routeur de commandes."""

    source: str
    latency_ms: int | None = None
    webhook_url: str | None = None
    online: bool = False
    notif_prefs: NotificationPreferences | None = None
    prefix: str = "!"


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Résultat agnostique du canal à renvoyer à l'utilisateur."""

    kind: CommandKind
    text: str | None = None
    zones: tuple[str, ...] = ()
    duration_seconds: float | None = None
    stop_silence: bool = False
    cycle_hours: float | None = None


def _normalize_token(raw: str) -> str:
    decomposed = unicodedata.normalize("NFD", raw.strip().lower())
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def parse_command_parts(
    raw_text: str, *, allow_without_prefix: bool = False
) -> tuple[str, list[str]] | None:
    """Extrait le nom de commande canonique et ses arguments depuis un message."""
    content = raw_text.strip()
    if not content:
        return None
    has_prefix = content.startswith("!")
    if has_prefix:
        body = content[1:].strip()
    elif allow_without_prefix:
        body = content
    else:
        return None
    if not body:
        return None
    tokens = body.split()
    canonical = _COMMAND_ALIASES.get(_normalize_token(tokens[0]))
    if canonical is None:
        return None
    return canonical, tokens[1:]


def parse_command(raw_text: str, *, allow_without_prefix: bool = False) -> str | None:
    """Extrait le nom de commande normalisé depuis un message texte."""
    parsed = parse_command_parts(raw_text, allow_without_prefix=allow_without_prefix)
    return parsed[0] if parsed is not None else None


def parse_zones_argument(args: list[str]) -> tuple[str, ...] | None:
    """Parse un argument de zones optionnel (`A`, `B`, `C`, `AB`, `ABC`, `tout`)."""
    if not args:
        return _ALL_ZONES
    joined = _normalize_token("".join(args))
    if joined in {"tout", "tous", "toutes", "total", "all", "abc"}:
        return _ALL_ZONES
    # Permet aussi "armer zone a"
    if joined.startswith("zones"):
        joined = joined[5:]
    elif joined.startswith("zone"):
        joined = joined[4:]
    joined = joined.replace(",", "").replace("+", "").replace("-", "")
    if not joined or any(ch not in {"a", "b", "c"} for ch in joined):
        return None
    return tuple(sorted({ch.upper() for ch in joined}))


def parse_duration_seconds(raw: str) -> float | None:
    """Parse une durée (ex. `30m`, `1h`, `1h30`, `1h30m`, `90s`, `45` = minutes)."""
    text = raw.strip()
    if not text:
        return None

    compact = _COMPACT_HM_RE.match(text)
    if compact:
        hours = int(compact.group(1))
        minutes = int(compact.group(2))
        return float(hours * 3600 + minutes * 60)

    bare = _BARE_NUMBER_RE.match(text)
    if bare:
        return float(bare.group(1).replace(",", ".")) * 60.0

    match = _DURATION_FULL_RE.match(text)
    if not match or not any(match.groups()):
        return None

    days, hours, minutes, seconds = (
        float(g.replace(",", ".")) if g is not None else 0.0 for g in match.groups()
    )
    return days * 86400.0 + hours * 3600.0 + minutes * 60.0 + seconds


def parse_cycle_hours(raw: str) -> float | None:
    """Parse un intervalle de test cyclique en heures (`0` pour désactiver)."""
    match = _CYCLE_HOURS_RE.match(raw.strip())
    if not match:
        return None
    value = float(match.group(1).replace(",", "."))
    if value < 0 or value > MAX_CYCLE_HOURS:
        return None
    return value


def _handle_notif_command(args: list[str], ctx: CommandContext) -> CommandResult:
    prefs = ctx.notif_prefs
    if prefs is None:
        return CommandResult(
            kind="text",
            text="⚠️ La gestion des notifications n'est pas disponible sur ce canal.",
        )

    prefix = ctx.prefix
    if not args:
        return CommandResult(kind="text", text=prefs.format_summary(prefix=prefix))

    if len(args) != 2:
        return CommandResult(
            kind="text",
            text=(
                f"ℹ️ Syntaxe attendue : `{prefix}notif <type> <on/off>` "
                f"(ou `{prefix}notif` pour afficher la configuration actuelle)."
            ),
        )

    target_raw, state_raw = args[0], args[1]
    enabled = parse_toggle_value(state_raw)
    if enabled is None:
        return CommandResult(
            kind="text",
            text=(
                f"⚠️ Valeur invalide : `{state_raw}`. "
                f"Utilisez `on` ou `off` (ex. `{prefix}notif {target_raw} off`)."
            ),
        )

    if _normalize_token(target_raw) in {"tout", "tous", "toutes", "all"}:
        prefs.set_all(enabled)
        badge = "activées" if enabled else "désactivées"
        icon = "🟢" if enabled else "⚪"
        return CommandResult(
            kind="text",
            text=f"{icon} Toutes les notifications sont désormais **{badge}**.",
        )

    notif_type = parse_notification_type(target_raw)
    if notif_type is None:
        return CommandResult(
            kind="text",
            text=(
                f"⚠️ Type de notification inconnu : `{target_raw}`.\n\n"
                + prefs.format_summary(prefix=prefix)
            ),
        )

    prefs.set_enabled(notif_type, enabled)
    label, _ = NOTIFICATION_META[notif_type]
    badge = "🟢 activées" if enabled else "⚪ désactivées"
    return CommandResult(
        kind="text",
        text=f"Notifications **{label}** (`{notif_type.value}`) : **{badge}**.",
    )


def _handle_silence_command(args: list[str], ctx: CommandContext) -> CommandResult:
    prefix = ctx.prefix
    if not args:
        return CommandResult(kind="silence")

    joined = " ".join(args).strip()
    if _normalize_token(joined) in {"stop", "off", "fin", "annuler", "cancel", "0"}:
        return CommandResult(kind="silence", stop_silence=True)

    duration = parse_duration_seconds(joined)
    if duration is None:
        return CommandResult(
            kind="text",
            text=(
                f"⚠️ Durée invalide : `{joined}`.\n"
                f"Exemples : `{prefix}silence 30m`, `{prefix}silence 1h`, "
                f"`{prefix}silence 1h30`, `{prefix}silence stop`."
            ),
        )
    if duration < MIN_SILENCE_SECONDS or duration > MAX_SILENCE_SECONDS:
        return CommandResult(
            kind="text",
            text=(
                f"⚠️ La durée de silence doit être comprise entre `{MIN_SILENCE_SECONDS} s` "
                f"et `24 h` (ex. `{prefix}silence 45m`)."
            ),
        )
    return CommandResult(kind="silence", duration_seconds=duration)


def _handle_cycle_command(args: list[str], ctx: CommandContext) -> CommandResult:
    prefix = ctx.prefix
    if not args:
        return CommandResult(kind="cycle")

    if len(args) != 1:
        return CommandResult(
            kind="text",
            text=f"ℹ️ Syntaxe : `{prefix}cycle [<heures>]` (`0` pour désactiver).",
        )

    token = _normalize_token(args[0])
    if token in {"off", "stop", "non", "desactive"}:
        return CommandResult(kind="cycle", cycle_hours=0.0)

    hours = parse_cycle_hours(args[0])
    if hours is None:
        return CommandResult(
            kind="text",
            text=(
                f"⚠️ Intervalle invalide : `{args[0]}`.\n"
                f"Utilisez un nombre d'heures entre `0` et `{int(MAX_CYCLE_HOURS)}` "
                f"(ex. `{prefix}cycle 12`, `{prefix}cycle 24`, `{prefix}cycle 0`)."
            ),
        )
    return CommandResult(kind="cycle", cycle_hours=hours)


def handle_command(
    raw_text: str,
    ctx: CommandContext,
    *,
    allow_without_prefix: bool = False,
) -> CommandResult | None:
    """Évalue une commande utilisateur et retourne la réponse attendue."""
    parsed = parse_command_parts(raw_text, allow_without_prefix=allow_without_prefix)
    if parsed is None:
        return None
    command, args = parsed
    prefix = ctx.prefix

    if command == "status":
        return CommandResult(kind="status")

    if command == "capteurs":
        return CommandResult(kind="sensors")

    if command == "piles":
        return CommandResult(kind="batteries")

    if command in {"armer", "desarmer"}:
        zones = parse_zones_argument(args)
        if zones is None:
            return CommandResult(
                kind="text",
                text=(
                    f"⚠️ Zone(s) invalide(s). Syntaxe : `{prefix}{command} [A|B|C|AB|AC|BC|ABC]` "
                    f"(vide = toutes les zones)."
                ),
            )
        return CommandResult(
            kind="arm" if command == "armer" else "disarm",
            zones=zones,
        )

    if command == "silence":
        return _handle_silence_command(args, ctx)

    if command == "notif":
        return _handle_notif_command(args, ctx)

    if command == "cycle":
        return _handle_cycle_command(args, ctx)

    if command == "ping":
        if ctx.latency_ms is not None:
            fallback_text = f"🏓 Pong ! (latence {ctx.source} : `{ctx.latency_ms} ms`)"
        else:
            state = "en ligne" if ctx.online else "hors ligne"
            fallback_text = f"🏓 Pong ! Passerelle active (centrale : {state})."
        return CommandResult(kind="ping", text=fallback_text)

    if command == "infos":
        return CommandResult(kind="infos")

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

    if command == "aide":
        lines = [
            "**Commandes disponibles :**",
            f"• `{prefix}status` — État complet de la centrale (zones, défauts, capteurs)",
            f"• `{prefix}capteurs` — Liste détaillée de tous les capteurs",
            f"• `{prefix}piles` — Capteurs ayant une batterie faible",
            f"• `{prefix}armer [A|B|C|ABC]` — Armer toutes les zones (ou les zones indiquées)",
            f"• `{prefix}desarmer [A|B|C|ABC]` — Désarmer toutes les zones (ou celles indiquées)",
            f"• `{prefix}silence [<durée>|stop]` — Pause des alertes + désarmement temporaire",
            f"• `{prefix}notif [<type> <on/off>]` — Afficher ou régler les notifications",
            f"• `{prefix}cycle [<heures>]` — Afficher ou régler le test cyclique (`0` = off)",
            f"• `{prefix}ping` (alias `{prefix}test`) — Test complet de bout en bout",
            f"• `{prefix}infos` — État système du Raspberry Pi et de Protexcord",
        ]
        if ctx.webhook_url or ctx.source.lower() == "whatsapp":
            lines.append(f"• `{prefix}webhook` — Afficher l'URL webhook Twilio actuelle")
        lines.append(f"• `{prefix}aide` (alias `{prefix}help`) — Afficher cette aide")
        return CommandResult(kind="text", text="\n".join(lines))

    return None
