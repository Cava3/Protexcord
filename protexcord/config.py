"""Chargement et validation de la configuration Protexcord."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

TargetType = Literal["channel", "user"]
ConnectionMode = Literal["direct", "network"]

CARD_ROWS: tuple[str, ...] = ("A", "B", "C", "D", "E", "F")
CARD_COLS: tuple[str, ...] = ("1", "2", "3", "4", "5")
REQUIRED_CARD_COORDINATES: tuple[str, ...] = tuple(
    f"{row}{col}" for row in CARD_ROWS for col in CARD_COLS
)

_CARD_CODE_RE = re.compile(r"^\d{4}$")
_E164_CLEAN_RE = re.compile(r"[\s.\-()]")
_E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
_DOMAIN_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class ConfigError(ValueError):
    """Erreur de validation de la configuration."""


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "oui", "on"}


def _parse_int(name: str, value: str | None, default: int, *, minimum: int | None = None) -> int:
    if value is None or value.strip() == "":
        result = default
    else:
        try:
            result = int(value.strip())
        except ValueError as exc:
            raise ConfigError(f"{name} doit être un entier (reçu : {value!r}).") from exc
    if minimum is not None and result < minimum:
        raise ConfigError(f"{name} doit être >= {minimum} (reçu : {result}).")
    return result


def _parse_float(
    name: str, value: str | None, default: float, *, minimum: float | None = None
) -> float:
    if value is None or value.strip() == "":
        result = default
    else:
        try:
            result = float(value.strip())
        except ValueError as exc:
            raise ConfigError(f"{name} doit être un nombre (reçu : {value!r}).") from exc
    if minimum is not None and result < minimum:
        raise ConfigError(f"{name} doit être >= {minimum} (reçu : {result}).")
    return result


def normalize_whatsapp_address(raw: str, *, field_name: str = "Numéro WhatsApp") -> str:
    """Normalise un numéro au format Twilio ``whatsapp:+<E.164>``."""
    value = raw.strip()
    if value.lower().startswith("whatsapp:"):
        value = value[len("whatsapp:") :].strip()
    value = _E164_CLEAN_RE.sub("", value)
    if not _E164_RE.match(value):
        raise ConfigError(
            f"{field_name} invalide (format international E.164 attendu, ex. +33612345678 ; "
            f"reçu : {raw!r})."
        )
    return f"whatsapp:{value}"


def parse_whatsapp_recipients(raw: str) -> tuple[str, ...]:
    """Parse une liste de destinataires WhatsApp séparés par des virgules."""
    parts = [item.strip() for item in re.split(r"[,;]", raw) if item.strip()]
    seen: list[str] = []
    for part in parts:
        normalized = normalize_whatsapp_address(part, field_name="WHATSAPP_RECIPIENTS")
        if normalized not in seen:
            seen.append(normalized)
    return tuple(seen)


def _parse_protexiom_host_spec(raw: str) -> tuple[str, int | None, bool | None]:
    """Extrait ``(host, port, use_https)`` depuis une IP, un nom d'hôte ou une URL HTTP(S)."""
    value = raw.strip()
    if not value:
        raise ConfigError("Adresse Protexiom vide.")

    explicit_scheme: bool | None = None
    to_parse = value
    if "://" in value:
        parsed = urlsplit(value)
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"}:
            raise ConfigError(
                f"Schéma d'URL Protexiom non supporté ({scheme!r}) : utilisez http:// ou https://."
            )
        explicit_scheme = scheme == "https"
    else:
        to_parse = f"http://{value}"
        parsed = urlsplit(to_parse)

    host = (parsed.hostname or "").strip()
    if not host:
        raise ConfigError(
            f"Adresse ou lien Protexiom invalide (reçu : {raw!r}). "
            "Exemples valides : 192.168.1.42, protexiom.local, http://192.168.1.42:8080/."
        )
    if any(ch.isspace() for ch in host):
        raise ConfigError(f"Adresse ou lien Protexiom invalide (espaces interdits) : {raw!r}.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ConfigError(f"Port invalide dans l'adresse Protexiom : {raw!r}.") from exc

    if port is not None and not (1 <= port <= 65535):
        raise ConfigError(f"Port Protexiom hors plage (1..65535) : {port}.")

    return host, port, explicit_scheme


def parse_protexiom_endpoint(
    raw: str,
    *,
    default_port: int | None = None,
    default_use_https: bool = False,
) -> tuple[str, int, bool]:
    """Normalise une IP, un nom d'hôte ou une URL complète en ``(host, port, use_https)``."""
    host, parsed_port, parsed_https = _parse_protexiom_host_spec(raw)
    use_https = default_use_https if parsed_https is None else parsed_https
    if parsed_port is not None:
        port = parsed_port
    elif default_port is not None:
        port = default_port
    else:
        port = 443 if use_https else 80
    if not (1 <= port <= 65535):
        raise ConfigError(f"PROTEXIOM_PORT doit être <= 65535 (reçu : {port}).")
    return host, port, use_https


def _parse_connection_mode(raw: str | None) -> ConnectionMode:
    value = (raw or "").strip().lower()
    if not value:
        return "direct"
    if value in {"direct", "dhcp"}:
        return "direct"
    if value in {"network", "lan", "existing", "reseau"}:
        return "network"
    raise ConfigError(
        "PROTEXIOM_CONNECTION_MODE doit valoir 'direct' ou 'network' "
        f"(reçu : {raw!r})."
    )


def normalize_ngrok_domain(raw: str) -> str:
    """Normalise un domaine statique ou une URL permanente ngrok en nom d'hôte nu."""
    value = raw.strip()
    if not value:
        raise ConfigError("NGROK_DOMAIN ne peut pas être vide.")

    if "://" in value:
        parsed = urlsplit(value)
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"}:
            raise ConfigError(
                f"NGROK_DOMAIN utilise un schéma non supporté ({scheme!r}) : "
                "utilisez un domaine nu ou https://."
            )
    else:
        parsed = urlsplit(f"https://{value}")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ConfigError(f"NGROK_DOMAIN invalide (port incorrect) : {raw!r}.") from exc
    if port is not None:
        raise ConfigError(
            f"NGROK_DOMAIN ne doit pas contenir de port (reçu : {raw!r}). "
            "Exemple valide : mon-pi.ngrok-free.app."
        )

    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host or "." not in host or any(ch.isspace() for ch in host):
        raise ConfigError(
            f"NGROK_DOMAIN invalide (reçu : {raw!r}). "
            "Exemple valide : mon-pi.ngrok-free.app."
        )

    labels = host.split(".")
    if not all(_DOMAIN_LABEL_RE.match(label) for label in labels):
        raise ConfigError(
            f"NGROK_DOMAIN invalide (caractères ou format incorrects) : {raw!r}. "
            "Exemple valide : mon-pi.ngrok-free.app."
        )

    return host


def _normalize_webhook_path(raw: str) -> str:
    path = raw.strip() or "/webhooks/twilio/whatsapp"
    if not path.startswith("/"):
        path = f"/{path}"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return path


def _unescape_double_quoted(value: str) -> str:
    """Dé-échappe \\\\, \\", \\n, \\r dans une valeur entre guillemets doubles."""
    out: list[str] = []
    i = 0
    length = len(value)
    while i < length:
        ch = value[i]
        if ch == "\\" and i + 1 < length:
            nxt = value[i + 1]
            if nxt in {'"', "\\"}:
                out.append(nxt)
                i += 2
                continue
            if nxt == "n":
                out.append("\n")
                i += 2
                continue
            if nxt == "r":
                out.append("\r")
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def load_env_file(path: Path) -> None:
    """Charge un fichier KEY=VALUE simple dans os.environ sans écraser l'existant."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = _unescape_double_quoted(value[1:-1])
        elif len(value) >= 2 and value[0] == "'" and value[-1] == "'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def parse_card_json(raw: str) -> dict[str, str]:
    """Parse et normalise un objet JSON représentant la carte matricielle."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Carte d'authentification JSON invalide : {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError('La carte d\'authentification doit être un objet JSON {"A1": "1234"}.')
    return {str(k).strip().upper(): str(v).strip() for k, v in data.items()}


def validate_card(card: dict[str, str]) -> None:
    """Vérifie que la carte contient exactement les 30 codes A1–F5 à 4 chiffres."""
    expected = set(REQUIRED_CARD_COORDINATES)
    present = set(card)
    missing = [coord for coord in REQUIRED_CARD_COORDINATES if coord not in present]
    if missing:
        preview = ", ".join(missing[:8])
        suffix = "…" if len(missing) > 8 else ""
        raise ConfigError(
            f"La carte d'accès est incomplète ({len(present)}/30 codes). "
            f"Coordonnées manquantes : {preview}{suffix}."
        )
    extra = sorted(present - expected)
    if extra:
        raise ConfigError(
            f"Coordonnées de carte inconnues (attendues : A1 à F5) : {', '.join(extra)}."
        )
    invalid_codes = [
        coord for coord in REQUIRED_CARD_COORDINATES if not _CARD_CODE_RE.match(card[coord])
    ]
    if invalid_codes:
        raise ConfigError(
            "Chaque code de la carte d'accès doit contenir exactement 4 chiffres. "
            f"Coordonnées invalides : {', '.join(invalid_codes)}."
        )


def _load_card(card_json: str, card_file: str) -> dict[str, str]:
    raw = ""
    if card_json.strip():
        raw = card_json.strip()
    elif card_file.strip():
        path = Path(card_file.strip())
        if not path.is_file():
            raise ConfigError(f"PROTEXIOM_CARD_FILE introuvable : {path}")
        raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    return parse_card_json(raw)


@dataclass(frozen=True, slots=True)
class Config:
    discord_bot_token: str = ""
    discord_target_type: TargetType = "channel"
    discord_target_id: int = 0
    discord_enabled: bool = True

    whatsapp_enabled: bool = False
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_whatsapp_from: str = ""
    whatsapp_recipients: tuple[str, ...] = ()
    twilio_content_sid: str | None = None
    twilio_validate_signature: bool = True
    twilio_webhook_host: str = "127.0.0.1"
    twilio_webhook_port: int = 8080
    twilio_webhook_path: str = "/webhooks/twilio/whatsapp"

    ngrok_enabled: bool = False
    ngrok_api_url: str = "http://127.0.0.1:4040"
    ngrok_domain: str | None = None
    ngrok_check_interval: float = 15.0
    whatsapp_webhook_public_url: str | None = None
    whatsapp_webhook_state_file: Path = Path("/var/lib/protexcord/ngrok_state.json")

    protexiom_connection_mode: ConnectionMode = "direct"
    protexiom_host: str | None = None
    protexiom_port: int = 80
    protexiom_use_https: bool = False
    dhcp_leases_file: Path = Path("/var/lib/misc/dnsmasq.leases")

    poll_interval: float = 5.0
    request_timeout: float = 5.0
    offline_threshold: int = 3

    protexiom_password: str | None = None
    protexiom_card: dict[str, str] = field(default_factory=dict)
    protexiom_fetch_details: bool = True
    protexiom_details_interval: float = 60.0

    cyclic_test_interval_hours: float = 24.0
    notif_prefs_file: Path = Path("/var/lib/protexcord/notifications.json")

    log_level: str = "INFO"

    @property
    def enabled_channels(self) -> tuple[str, ...]:
        channels: list[str] = []
        if self.discord_enabled:
            channels.append("discord")
        if self.whatsapp_enabled:
            channels.append("whatsapp")
        return tuple(channels)

    @property
    def has_auth(self) -> bool:
        return bool(self.protexiom_password and self.protexiom_card)

    @property
    def scheme(self) -> str:
        return "https" if self.protexiom_use_https else "http"

    def base_url(self, host: str) -> str:
        default_port = 443 if self.protexiom_use_https else 80
        if self.protexiom_port == default_port:
            return f"{self.scheme}://{host}"
        return f"{self.scheme}://{host}:{self.protexiom_port}"

    @classmethod
    def from_env(
        cls,
        env_file: Path | None = None,
        *,
        require_notifiers: bool = True,
        require_auth: bool = True,
        require_host: bool | None = None,
    ) -> Config:
        if env_file is not None:
            load_env_file(env_file)

        enforce_notifiers = require_notifiers
        enforce_host = require_auth if require_host is None else require_host

        # --- WhatsApp / Twilio ---
        whatsapp_enabled = _parse_bool(os.environ.get("WHATSAPP_ENABLED"), default=False)
        twilio_account_sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
        twilio_auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
        twilio_from_raw = os.environ.get("TWILIO_WHATSAPP_FROM", "").strip()
        recipients_raw = os.environ.get("WHATSAPP_RECIPIENTS", "").strip()
        twilio_content_sid = os.environ.get("TWILIO_CONTENT_SID", "").strip() or None
        twilio_validate_signature = _parse_bool(
            os.environ.get("TWILIO_VALIDATE_SIGNATURE"), default=True
        )
        twilio_webhook_host = (
            os.environ.get("TWILIO_WEBHOOK_HOST", "127.0.0.1").strip() or "127.0.0.1"
        )
        twilio_webhook_port = _parse_int(
            "TWILIO_WEBHOOK_PORT", os.environ.get("TWILIO_WEBHOOK_PORT"), 8080, minimum=1
        )
        if twilio_webhook_port > 65535:
            raise ConfigError(
                f"TWILIO_WEBHOOK_PORT doit être <= 65535 (reçu : {twilio_webhook_port})."
            )
        twilio_webhook_path = _normalize_webhook_path(
            os.environ.get("TWILIO_WEBHOOK_PATH", "/webhooks/twilio/whatsapp")
        )

        twilio_whatsapp_from = ""
        whatsapp_recipients: tuple[str, ...] = ()

        if whatsapp_enabled and enforce_notifiers:
            if not twilio_account_sid:
                raise ConfigError("TWILIO_ACCOUNT_SID est obligatoire quand WhatsApp est activé.")
            if not twilio_auth_token:
                raise ConfigError("TWILIO_AUTH_TOKEN est obligatoire quand WhatsApp est activé.")
            if not twilio_from_raw:
                raise ConfigError("TWILIO_WHATSAPP_FROM est obligatoire quand WhatsApp est activé.")
            twilio_whatsapp_from = normalize_whatsapp_address(
                twilio_from_raw, field_name="TWILIO_WHATSAPP_FROM"
            )
            if not recipients_raw:
                raise ConfigError("WHATSAPP_RECIPIENTS est obligatoire quand WhatsApp est activé.")
            whatsapp_recipients = parse_whatsapp_recipients(recipients_raw)
            if not whatsapp_recipients:
                raise ConfigError("WHATSAPP_RECIPIENTS doit contenir au moins un numéro valide.")
        else:
            if twilio_from_raw:
                twilio_whatsapp_from = normalize_whatsapp_address(
                    twilio_from_raw, field_name="TWILIO_WHATSAPP_FROM"
                )
            if recipients_raw:
                whatsapp_recipients = parse_whatsapp_recipients(recipients_raw)

        # --- ngrok ---
        ngrok_api_url = (
            os.environ.get("NGROK_API_URL", "http://127.0.0.1:4040").strip().rstrip("/")
            or "http://127.0.0.1:4040"
        )
        raw_ngrok_domain = os.environ.get("NGROK_DOMAIN", "").strip()
        ngrok_domain = normalize_ngrok_domain(raw_ngrok_domain) if raw_ngrok_domain else None
        ngrok_check_interval = _parse_float(
            "NGROK_CHECK_INTERVAL", os.environ.get("NGROK_CHECK_INTERVAL"), 15.0, minimum=5.0
        )
        webhook_public_url = (
            os.environ.get("WHATSAPP_WEBHOOK_PUBLIC_URL", "").strip().rstrip("/") or None
        )
        ngrok_default = whatsapp_enabled and not webhook_public_url
        ngrok_enabled = _parse_bool(os.environ.get("NGROK_ENABLED"), default=ngrok_default)
        webhook_state_file = Path(
            os.environ.get(
                "WHATSAPP_WEBHOOK_STATE_FILE", "/var/lib/protexcord/ngrok_state.json"
            ).strip()
            or "/var/lib/protexcord/ngrok_state.json"
        )

        # --- Discord ---
        token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
        target_type_raw = os.environ.get("DISCORD_TARGET_TYPE", "channel").strip().lower()
        target_id_raw = os.environ.get("DISCORD_TARGET_ID", "").strip()

        discord_default = bool(token or target_id_raw or not whatsapp_enabled)
        discord_enabled = _parse_bool(os.environ.get("DISCORD_ENABLED"), default=discord_default)

        if discord_enabled and enforce_notifiers:
            if not token:
                raise ConfigError("DISCORD_BOT_TOKEN est obligatoire.")
            if target_type_raw not in {"channel", "user"}:
                raise ConfigError(
                    "DISCORD_TARGET_TYPE doit valoir 'channel' ou 'user' "
                    f"(reçu : {target_type_raw!r})."
                )
            if not target_id_raw.isdigit():
                raise ConfigError(
                    "DISCORD_TARGET_ID doit être un identifiant numérique "
                    f"(reçu : {target_id_raw!r})."
                )
            target_id = int(target_id_raw)
        else:
            if target_type_raw not in {"channel", "user"}:
                target_type_raw = "channel"
            target_id = int(target_id_raw) if target_id_raw.isdigit() else 0

        if enforce_notifiers and not discord_enabled and not whatsapp_enabled:
            raise ConfigError(
                "Au moins un canal de notification doit être activé (Discord ou WhatsApp)."
            )

        # --- Protexiom ---
        connection_mode = _parse_connection_mode(os.environ.get("PROTEXIOM_CONNECTION_MODE"))
        raw_host = os.environ.get("PROTEXIOM_HOST", "").strip()
        raw_port = os.environ.get("PROTEXIOM_PORT")
        raw_use_https = os.environ.get("PROTEXIOM_USE_HTTPS")

        use_https_env = _parse_bool(raw_use_https, default=False)
        port_env: int | None = None
        if raw_port is not None and raw_port.strip() != "":
            port_env = _parse_int("PROTEXIOM_PORT", raw_port, 80, minimum=1)
            if port_env > 65535:
                raise ConfigError(f"PROTEXIOM_PORT doit être <= 65535 (reçu : {port_env}).")

        if raw_host:
            host, port, use_https = parse_protexiom_endpoint(
                raw_host,
                default_port=port_env,
                default_use_https=use_https_env,
            )
        else:
            host = None
            use_https = use_https_env
            port = port_env if port_env is not None else (443 if use_https else 80)

        if enforce_host and connection_mode == "network" and not host:
            raise ConfigError(
                "PROTEXIOM_HOST est obligatoire en mode réseau existant "
                "(PROTEXIOM_CONNECTION_MODE=network)."
            )

        leases_file = Path(
            os.environ.get("DHCP_LEASES_FILE", "/var/lib/misc/dnsmasq.leases").strip()
            or "/var/lib/misc/dnsmasq.leases"
        )
        poll_interval = _parse_float(
            "POLL_INTERVAL", os.environ.get("POLL_INTERVAL"), 5.0, minimum=1.0
        )
        request_timeout = _parse_float(
            "REQUEST_TIMEOUT", os.environ.get("REQUEST_TIMEOUT"), 5.0, minimum=1.0
        )
        offline_threshold = _parse_int(
            "OFFLINE_THRESHOLD", os.environ.get("OFFLINE_THRESHOLD"), 3, minimum=1
        )

        password = os.environ.get("PROTEXIOM_PASSWORD", "").strip() or None
        card = _load_card(
            os.environ.get("PROTEXIOM_CARD_JSON", ""),
            os.environ.get("PROTEXIOM_CARD_FILE", ""),
        )
        if require_auth:
            if not password:
                raise ConfigError("PROTEXIOM_PASSWORD est obligatoire.")
            if not card:
                raise ConfigError(
                    "La carte d'accès Protexiom est obligatoire "
                    "(renseignez PROTEXIOM_CARD_FILE ou PROTEXIOM_CARD_JSON)."
                )
            validate_card(card)
        elif card:
            validate_card(card)

        fetch_details = _parse_bool(os.environ.get("PROTEXIOM_FETCH_DETAILS"), default=True)
        details_interval = _parse_float(
            "PROTEXIOM_DETAILS_INTERVAL",
            os.environ.get("PROTEXIOM_DETAILS_INTERVAL"),
            60.0,
            minimum=10.0,
        )
        cyclic_test_interval_hours = _parse_float(
            "CYCLIC_TEST_INTERVAL_HOURS",
            os.environ.get("CYCLIC_TEST_INTERVAL_HOURS"),
            24.0,
            minimum=0.0,
        )
        notif_prefs_file = Path(
            os.environ.get("NOTIF_PREFS_FILE", "/var/lib/protexcord/notifications.json").strip()
            or "/var/lib/protexcord/notifications.json"
        )
        log_level = os.environ.get("LOG_LEVEL", "INFO").strip().upper() or "INFO"

        return cls(
            discord_bot_token=token,
            discord_target_type=target_type_raw,  # type: ignore[arg-type]
            discord_target_id=target_id,
            discord_enabled=discord_enabled,
            whatsapp_enabled=whatsapp_enabled,
            twilio_account_sid=twilio_account_sid,
            twilio_auth_token=twilio_auth_token,
            twilio_whatsapp_from=twilio_whatsapp_from,
            whatsapp_recipients=whatsapp_recipients,
            twilio_content_sid=twilio_content_sid,
            twilio_validate_signature=twilio_validate_signature,
            twilio_webhook_host=twilio_webhook_host,
            twilio_webhook_port=twilio_webhook_port,
            twilio_webhook_path=twilio_webhook_path,
            ngrok_enabled=ngrok_enabled,
            ngrok_api_url=ngrok_api_url,
            ngrok_domain=ngrok_domain,
            ngrok_check_interval=ngrok_check_interval,
            whatsapp_webhook_public_url=webhook_public_url,
            whatsapp_webhook_state_file=webhook_state_file,
            protexiom_connection_mode=connection_mode,
            protexiom_host=host,
            protexiom_port=port,
            protexiom_use_https=use_https,
            dhcp_leases_file=leases_file,
            poll_interval=poll_interval,
            request_timeout=request_timeout,
            offline_threshold=offline_threshold,
            protexiom_password=password,
            protexiom_card=card,
            protexiom_fetch_details=fetch_details,
            protexiom_details_interval=details_interval,
            cyclic_test_interval_hours=cyclic_test_interval_hours,
            notif_prefs_file=notif_prefs_file,
            log_level=log_level,
        )