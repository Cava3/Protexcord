"""Chargement et validation de la configuration Protexcord."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

TargetType = Literal["channel", "user"]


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
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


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
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Carte d'authentification JSON invalide : {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("La carte d'authentification doit être un objet JSON {\"A1\": \"1234\"}.")
    return {str(k).strip().upper(): str(v).strip() for k, v in data.items()}


@dataclass(frozen=True, slots=True)
class Config:
    discord_bot_token: str
    discord_target_type: TargetType
    discord_target_id: int

    protexiom_host: str | None = None
    protexiom_port: int = 80
    protexiom_use_https: bool = False
    dhcp_leases_file: Path = Path("/var/lib/misc/dnsmasq.leases")

    poll_interval: float = 5.0
    request_timeout: float = 5.0
    offline_threshold: int = 3

    protexiom_password: str | None = None
    protexiom_card: dict[str, str] = field(default_factory=dict)
    protexiom_fetch_details: bool = False

    log_level: str = "INFO"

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
    def from_env(cls, env_file: Path | None = None, *, require_discord: bool = True) -> Config:
        if env_file is not None:
            load_env_file(env_file)

        token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
        target_type_raw = os.environ.get("DISCORD_TARGET_TYPE", "channel").strip().lower()
        target_id_raw = os.environ.get("DISCORD_TARGET_ID", "").strip()

        if require_discord:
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

        host = os.environ.get("PROTEXIOM_HOST", "").strip() or None
        port = _parse_int("PROTEXIOM_PORT", os.environ.get("PROTEXIOM_PORT"), 80, minimum=1)
        if port > 65535:
            raise ConfigError(f"PROTEXIOM_PORT doit être <= 65535 (reçu : {port}).")

        use_https = _parse_bool(os.environ.get("PROTEXIOM_USE_HTTPS"), default=False)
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
        fetch_details = _parse_bool(os.environ.get("PROTEXIOM_FETCH_DETAILS"), default=False)
        log_level = os.environ.get("LOG_LEVEL", "INFO").strip().upper() or "INFO"

        return cls(
            discord_bot_token=token,
            discord_target_type=target_type_raw,  # type: ignore[arg-type]
            discord_target_id=target_id,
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
            log_level=log_level,
        )
