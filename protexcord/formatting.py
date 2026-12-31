"""Formatage des notifications Protexcord (texte / WhatsApp)."""

from __future__ import annotations

import re

from protexcord.state import (
    FAULT_META,
    ZONE_LABELS,
    AlarmEvent,
    AlarmStatus,
    ElementStatus,
    Severity,
)

SEVERITY_EMOJI: dict[Severity, str] = {
    Severity.INFO: "ℹ️",
    Severity.WARNING: "⚠️",
    Severity.CRITICAL: "🚨",
    Severity.RECOVERY: "✅",
}

_MARKDOWN_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")


def to_whatsapp_markdown(text: str) -> str:
    """Convertit le gras Markdown (**texte**) au format WhatsApp (*texte*)."""
    return _MARKDOWN_BOLD_RE.sub(r"*\1*", text)


def truncate_message(text: str, limit: int = 1500) -> str:
    """Tronque proprement un message pour respecter les limites de l'API."""
    if len(text) <= limit:
        return text
    return f"{text[: limit - 1].rstrip()}…"


def active_sensor_sections(status: AlarmStatus) -> list[tuple[str, str]]:
    """Retourne les sections détaillées de capteurs en anomalie (si disponibles)."""
    sections: list[tuple[str, str]] = []
    if status.alarm_elements:
        sections.append(("🚨 Alarme / Autoprotection", ", ".join(status.alarm_elements)))
    if status.box_fault_elements:
        sections.append(("🛡️ Autoprotection boîtier", ", ".join(status.box_fault_elements)))
    if status.open_elements:
        sections.append(("🚪 Capteurs ouverts / déclenchés", ", ".join(status.open_elements)))
    if status.low_battery_elements:
        sections.append(("🔋 Batteries faibles", ", ".join(status.low_battery_elements)))
    if status.radio_fault_elements:
        sections.append(("📡 Défauts radio", ", ".join(status.radio_fault_elements)))
    return sections


def format_event_text(event: AlarmEvent, *, limit: int = 1500) -> str:
    """Formate un événement d'alarme en texte compatible WhatsApp."""
    emoji = SEVERITY_EMOJI.get(event.severity, "ℹ️")
    lines = [
        f"{emoji} *{event.title}*",
        to_whatsapp_markdown(event.description),
    ]
    if event.details:
        lines.append(f"\nDétails : {to_whatsapp_markdown(event.details)}")
    lines.append("\n_Protexcord • Somfy Protexiom_")
    return truncate_message("\n".join(lines), limit=limit)


def format_status_text(
    status: AlarmStatus | None,
    online: bool,
    last_error: str | None,
    *,
    limit: int = 1500,
) -> str:
    """Formate l'instantané de statut en texte compatible WhatsApp."""
    if not online or status is None:
        reason = last_error or "Aucune donnée reçue pour le moment."
        text = (
            "🔴 *Centrale Somfy Protexiom hors ligne*\n"
            f"{reason}\n\n"
            "_Protexcord • Somfy Protexiom_"
        )
        return truncate_message(text, limit=limit)

    if not status.zones and not status.faults:
        title = "❓ *État de l'alarme — Données indisponibles*"
    elif status.has_critical_fault:
        title = "🚨 *État de l'alarme — Alerte critique*"
    elif status.active_faults:
        title = "⚠️ *État de l'alarme — Défaut détecté*"
    else:
        title = "✅ *État de l'alarme — Normal*"

    lines = [title]
    if not status.zones and not status.faults:
        lines.append(
            "\nAucune donnée de zone ou de défaut reçue (session expirée ou réponse vide)."
        )

    if status.zones:
        lines.append("\n*Zones*")
        for key, armed in sorted(status.zones.items()):
            label = ZONE_LABELS.get(key, key)
            lines.append(f"{'🟢' if armed else '⚪'} {label} : {'Armée' if armed else 'Désarmée'}")

    if status.faults:
        lines.append("\n*Contrôles*")
        for key, faulty in sorted(status.faults.items()):
            label = FAULT_META[key][0] if key in FAULT_META else key
            raw_val = status.raw_fields.get(key, "").lower()
            if not faulty:
                state_str = "OK"
            elif raw_val == "nok_int":
                state_str = "INTRUSION"
            elif raw_val == "nok_dom":
                state_str = "DÉFAUT DOMESTIQUE"
            else:
                state_str = "DÉFAUT"
            lines.append(f"{'🔴' if faulty else '🟢'} {label} : {state_str}")

    sensor_sections = active_sensor_sections(status)
    if sensor_sections:
        lines.append("\n*Capteurs signalés*")
        for section_label, names in sensor_sections:
            lines.append(f"{section_label} : {names}")

    meta_lines: list[str] = []
    if status.host:
        meta_lines.append(f"IP centrale : `{status.host}`")
    if status.gsm_signal and status.gsm_signal != "-":
        gsm_val = status.gsm_signal
        if gsm_val.lower().startswith("k") and gsm_val[1:].isdigit():
            meta_lines.append(f"Signal GSM : `{gsm_val[1:]}/5 (hors réseau / NOK)`")
        else:
            meta_lines.append(f"Signal GSM : `{gsm_val}`")
    if meta_lines:
        lines.append("")
        lines.extend(meta_lines)

    lines.append("\n_Protexcord • Somfy Protexiom_")
    return truncate_message("\n".join(lines), limit=limit)


def format_webhook_notification(
    webhook_url: str,
    reason: str,
    *,
    previous_url: str | None = None,
    limit: int = 1500,
) -> str:
    """Formate le message indiquant l'URL webhook Twilio à configurer."""
    lines = [
        "🔗 *URL Webhook Twilio (WhatsApp) à configurer*",
        f"Motif : {reason}",
        "",
        f"URL actuelle :\n{webhook_url}",
    ]
    if previous_url and previous_url != webhook_url:
        lines.extend(["", f"Ancienne URL :\n{previous_url}"])
    lines.extend(
        [
            "",
            "À renseigner dans *Twilio Console → Messaging → WhatsApp* "
            "(champ *When a message comes in*, méthode *HTTP POST*).",
            "",
            "_Protexcord • Somfy Protexiom_",
        ]
    )
    return truncate_message("\n".join(lines), limit=limit)


def format_elements_list(elements: tuple[ElementStatus, ...]) -> str:
    """Formate la liste complète des capteurs et de leurs états."""
    lines = [f"**Capteurs connus ({len(elements)})**"]
    for el in sorted(elements, key=lambda item: (item.name.lower(), item.element_id or "")):
        issues: list[str] = []
        if el.tamper_or_alarm:
            issues.append("🚨 alarme/autoprotection")
        if el.box_fault:
            issues.append("🛡️ défaut boîtier")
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


def format_batteries_list(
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

    low = [
        el.name
        for el in sorted(elements, key=lambda item: (item.name.lower(), item.element_id or ""))
        if el.battery_low
    ]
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
