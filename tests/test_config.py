"""Tests unitaires pour protexcord.config."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from protexcord.config import (
    REQUIRED_CARD_COORDINATES,
    Config,
    ConfigError,
    normalize_ngrok_domain,
    parse_protexiom_endpoint,
)


def _valid_card() -> dict[str, str]:
    return {coord: f"{idx:04d}" for idx, coord in enumerate(REQUIRED_CARD_COORDINATES, start=1001)}


def _set_valid_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROTEXIOM_PASSWORD", "secret")
    monkeypatch.setenv("PROTEXIOM_CARD_JSON", json.dumps(_valid_card()))


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in [
        "DISCORD_ENABLED",
        "DISCORD_BOT_TOKEN",
        "DISCORD_TARGET_TYPE",
        "DISCORD_TARGET_ID",
        "WHATSAPP_ENABLED",
        "TWILIO_ACCOUNT_SID",
        "TWILIO_AUTH_TOKEN",
        "TWILIO_WHATSAPP_FROM",
        "WHATSAPP_RECIPIENTS",
        "TWILIO_CONTENT_SID",
        "TWILIO_VALIDATE_SIGNATURE",
        "TWILIO_WEBHOOK_HOST",
        "TWILIO_WEBHOOK_PORT",
        "TWILIO_WEBHOOK_PATH",
        "NGROK_ENABLED",
        "NGROK_API_URL",
        "NGROK_DOMAIN",
        "NGROK_CHECK_INTERVAL",
        "WHATSAPP_WEBHOOK_PUBLIC_URL",
        "WHATSAPP_WEBHOOK_STATE_FILE",
        "PROTEXIOM_CONNECTION_MODE",
        "PROTEXIOM_HOST",
        "PROTEXIOM_PORT",
        "PROTEXIOM_USE_HTTPS",
        "DHCP_LEASES_FILE",
        "POLL_INTERVAL",
        "REQUEST_TIMEOUT",
        "OFFLINE_THRESHOLD",
        "PROTEXIOM_PASSWORD",
        "PROTEXIOM_CARD_FILE",
        "PROTEXIOM_CARD_JSON",
        "PROTEXIOM_FETCH_DETAILS",
        "PROTEXIOM_DETAILS_INTERVAL",
        "CYCLIC_TEST_INTERVAL_HOURS",
        "NOTIF_PREFS_FILE",
        "LOG_LEVEL",
    ]:
        monkeypatch.delenv(key, raising=False)


def test_from_env_valid_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "abc.def.ghi")
    monkeypatch.setenv("DISCORD_TARGET_TYPE", "channel")
    monkeypatch.setenv("DISCORD_TARGET_ID", "123456789012345678")
    _set_valid_auth(monkeypatch)

    cfg = Config.from_env()
    assert cfg.discord_bot_token == "abc.def.ghi"
    assert cfg.discord_target_type == "channel"
    assert cfg.discord_target_id == 123456789012345678
    assert cfg.protexiom_host is None
    assert cfg.poll_interval == 5.0
    assert cfg.has_auth is True
    assert len(cfg.protexiom_card) == 30
    assert cfg.protexiom_fetch_details is True
    assert cfg.cyclic_test_interval_hours == 24.0


def test_from_env_valid_user_and_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    card_path = tmp_path / "card.json"
    card_path.write_text(json.dumps(_valid_card()), encoding="utf-8")
    env_file = tmp_path / "protexcord.env"
    env_file.write_text(
        'DISCORD_BOT_TOKEN="tok123"\n'
        "DISCORD_TARGET_TYPE=user\n"
        "DISCORD_TARGET_ID=987654321\n"
        "PROTEXIOM_HOST=192.168.50.12\n"
        "POLL_INTERVAL=10\n"
        "PROTEXIOM_PASSWORD=secret\n"
        f"PROTEXIOM_CARD_FILE={card_path}\n",
        encoding="utf-8",
    )

    cfg = Config.from_env(env_file=env_file)
    assert cfg.discord_bot_token == "tok123"
    assert cfg.discord_target_type == "user"
    assert cfg.discord_target_id == 987654321
    assert cfg.protexiom_host == "192.168.50.12"
    assert cfg.poll_interval == 10.0
    assert cfg.has_auth is True


def test_from_env_missing_token_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("DISCORD_TARGET_ID", "12345")
    with pytest.raises(ConfigError, match="DISCORD_BOT_TOKEN"):
        Config.from_env()


def test_from_env_invalid_target_type_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")
    monkeypatch.setenv("DISCORD_TARGET_TYPE", "webhook")
    monkeypatch.setenv("DISCORD_TARGET_ID", "12345")
    with pytest.raises(ConfigError, match="DISCORD_TARGET_TYPE"):
        Config.from_env()


def test_from_env_invalid_target_id_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")
    monkeypatch.setenv("DISCORD_TARGET_TYPE", "channel")
    monkeypatch.setenv("DISCORD_TARGET_ID", "not-a-number")
    with pytest.raises(ConfigError, match="DISCORD_TARGET_ID"):
        Config.from_env()


def test_from_env_probe_allows_missing_discord_and_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    cfg = Config.from_env(require_notifiers=False, require_auth=False)
    assert cfg.discord_bot_token == ""
    assert cfg.discord_target_id == 0
    assert cfg.has_auth is False


def test_from_env_requires_password_and_card(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")
    monkeypatch.setenv("DISCORD_TARGET_ID", "12345")

    with pytest.raises(ConfigError, match="PROTEXIOM_PASSWORD"):
        Config.from_env()

    monkeypatch.setenv("PROTEXIOM_PASSWORD", "secret")
    with pytest.raises(ConfigError, match="carte d'accès"):
        Config.from_env()


def test_from_env_rejects_incomplete_or_invalid_card(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("PROTEXIOM_PASSWORD", "secret")

    # Incomplete card
    monkeypatch.setenv("PROTEXIOM_CARD_JSON", json.dumps({"A1": "1234", "F5": "5678"}))
    with pytest.raises(ConfigError, match="incomplète"):
        Config.from_env(require_notifiers=False)

    # Invalid code format
    bad_card = _valid_card()
    bad_card["B3"] = "12ab"
    monkeypatch.setenv("PROTEXIOM_CARD_JSON", json.dumps(bad_card))
    with pytest.raises(ConfigError, match="4 chiffres"):
        Config.from_env(require_notifiers=False)

    # Extra unknown coordinate
    extra_card = _valid_card()
    extra_card["Z9"] = "9999"
    monkeypatch.setenv("PROTEXIOM_CARD_JSON", json.dumps(extra_card))
    with pytest.raises(ConfigError, match="inconnues"):
        Config.from_env(require_notifiers=False)


def test_from_env_card_file_normalizes_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_env(monkeypatch)
    card_data = {k.lower() if k == "A1" else k: v for k, v in _valid_card().items()}
    card_path = tmp_path / "card.json"
    card_path.write_text(json.dumps(card_data), encoding="utf-8")
    monkeypatch.setenv("PROTEXIOM_PASSWORD", "secret")
    monkeypatch.setenv("PROTEXIOM_CARD_FILE", str(card_path))

    cfg = Config.from_env(require_notifiers=False)
    assert cfg.has_auth is True
    assert cfg.protexiom_card["A1"] == "1001"
    assert cfg.protexiom_card["F5"] == "1030"


def test_from_env_whatsapp_only_normalizes_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("WHATSAPP_ENABLED", "true")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC123456")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "secret-token")
    monkeypatch.setenv("TWILIO_WHATSAPP_FROM", "+1 415 523 8886")
    monkeypatch.setenv(
        "WHATSAPP_RECIPIENTS",
        "+33 6 12 34 56 78, whatsapp:+33698765432, +33612345678",
    )
    _set_valid_auth(monkeypatch)

    cfg = Config.from_env()
    assert cfg.discord_enabled is False
    assert cfg.whatsapp_enabled is True
    assert cfg.enabled_channels == ("whatsapp",)
    assert cfg.twilio_whatsapp_from == "whatsapp:+14155238886"
    assert cfg.whatsapp_recipients == ("whatsapp:+33612345678", "whatsapp:+33698765432")
    assert cfg.ngrok_enabled is True


def test_from_env_both_channels(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("DISCORD_ENABLED", "true")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")
    monkeypatch.setenv("DISCORD_TARGET_TYPE", "channel")
    monkeypatch.setenv("DISCORD_TARGET_ID", "12345")
    monkeypatch.setenv("WHATSAPP_ENABLED", "true")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC123")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "auth")
    monkeypatch.setenv("TWILIO_WHATSAPP_FROM", "whatsapp:+14155238886")
    monkeypatch.setenv("WHATSAPP_RECIPIENTS", "+33612345678")
    monkeypatch.setenv("WHATSAPP_WEBHOOK_PUBLIC_URL", "https://demo.example.com/")
    _set_valid_auth(monkeypatch)

    cfg = Config.from_env()
    assert cfg.enabled_channels == ("discord", "whatsapp")
    assert cfg.ngrok_enabled is False
    assert cfg.whatsapp_webhook_public_url == "https://demo.example.com"


def test_from_env_whatsapp_missing_fields_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("WHATSAPP_ENABLED", "true")
    with pytest.raises(ConfigError, match="TWILIO_ACCOUNT_SID"):
        Config.from_env()


def test_from_env_invalid_whatsapp_number_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("WHATSAPP_ENABLED", "true")
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC123")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "auth")
    monkeypatch.setenv("TWILIO_WHATSAPP_FROM", "whatsapp:+14155238886")
    monkeypatch.setenv("WHATSAPP_RECIPIENTS", "0612345678")
    with pytest.raises(ConfigError, match="WHATSAPP_RECIPIENTS"):
        Config.from_env()


def test_from_env_no_channel_enabled_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("DISCORD_ENABLED", "false")
    monkeypatch.setenv("WHATSAPP_ENABLED", "false")
    with pytest.raises(ConfigError, match="Au moins un canal"):
        Config.from_env()


def test_parse_protexiom_endpoint_variants() -> None:
    assert parse_protexiom_endpoint("192.168.1.42") == ("192.168.1.42", 80, False)
    assert parse_protexiom_endpoint("protexiom.local") == ("protexiom.local", 80, False)
    assert parse_protexiom_endpoint("192.168.1.42:8080") == ("192.168.1.42", 8080, False)
    assert parse_protexiom_endpoint("http://192.168.1.42/fr/login.htm") == (
        "192.168.1.42",
        80,
        False,
    )
    assert parse_protexiom_endpoint("http://192.168.1.42:8088/status.xml") == (
        "192.168.1.42",
        8088,
        False,
    )
    assert parse_protexiom_endpoint("https://alarme.local/") == ("alarme.local", 443, True)
    assert parse_protexiom_endpoint("https://alarme.local:8443/m") == ("alarme.local", 8443, True)
    assert parse_protexiom_endpoint("192.168.1.42/m", default_port=8080) == (
        "192.168.1.42",
        8080,
        False,
    )
    assert parse_protexiom_endpoint("[::1]:8080") == ("::1", 8080, False)


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "ftp://192.168.1.42",
        "http://",
        "192.168.1.42:99999",
        "192.168.1.42:abc",
        "http://192.168.1.42 foo",
    ],
)
def test_parse_protexiom_endpoint_invalid(raw: str) -> None:
    with pytest.raises(ConfigError):
        parse_protexiom_endpoint(raw)


def test_from_env_network_mode_requires_host(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("PROTEXIOM_CONNECTION_MODE", "network")
    _set_valid_auth(monkeypatch)

    with pytest.raises(ConfigError, match="PROTEXIOM_HOST est obligatoire"):
        Config.from_env(require_notifiers=False)

    # `--discover` peut charger la config sans PROTEXIOM_HOST
    cfg = Config.from_env(require_notifiers=False, require_auth=False, require_host=False)
    assert cfg.protexiom_connection_mode == "network"
    assert cfg.protexiom_host is None


def test_from_env_network_mode_accepts_full_url(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("PROTEXIOM_CONNECTION_MODE", "network")
    monkeypatch.setenv("PROTEXIOM_HOST", "https://protexiom.local:8443/fr/login.htm")
    _set_valid_auth(monkeypatch)

    cfg = Config.from_env(require_notifiers=False)
    assert cfg.protexiom_connection_mode == "network"
    assert cfg.protexiom_host == "protexiom.local"
    assert cfg.protexiom_port == 8443
    assert cfg.protexiom_use_https is True
    assert cfg.base_url(cfg.protexiom_host) == "https://protexiom.local:8443"


def test_from_env_invalid_connection_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("PROTEXIOM_CONNECTION_MODE", "wifi-magic")
    with pytest.raises(ConfigError, match="PROTEXIOM_CONNECTION_MODE"):
        Config.from_env(require_notifiers=False, require_auth=False)


def test_load_env_file_unescapes_double_quoted_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from protexcord.config import load_env_file

    env_file = tmp_path / "protexcord.env"
    env_file.write_text('PROTEXIOM_PASSWORD="p@ss\\"w\\\\rd #1 $x"\n', encoding="utf-8")
    monkeypatch.delenv("PROTEXIOM_PASSWORD", raising=False)
    load_env_file(env_file)
    assert os.environ["PROTEXIOM_PASSWORD"] == 'p@ss"w\\rd #1 $x'


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("mon-pi.ngrok-free.app", "mon-pi.ngrok-free.app"),
        ("  Mon-Pi.Ngrok-Free.Dev.  ", "mon-pi.ngrok-free.dev"),
        ("https://mon-pi.ngrok-free.app", "mon-pi.ngrok-free.app"),
        ("https://mon-pi.ngrok-free.app/", "mon-pi.ngrok-free.app"),
        (
            "https://mon-pi.ngrok-free.app/webhooks/twilio/whatsapp",
            "mon-pi.ngrok-free.app",
        ),
        ("http://alarm.example.com/path", "alarm.example.com"),
    ],
)
def test_normalize_ngrok_domain_valid(raw: str, expected: str) -> None:
    assert normalize_ngrok_domain(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "localhost",
        "ftp://mon-pi.ngrok-free.app",
        "https://",
        "mon-pi.ngrok-free.app:8080",
        "mon pi.ngrok-free.app",
        "-bad.ngrok-free.app",
        "bad-.ngrok-free.app",
        "bad_host.ngrok-free.app",
    ],
)
def test_normalize_ngrok_domain_invalid(raw: str) -> None:
    with pytest.raises(ConfigError, match="NGROK_DOMAIN"):
        normalize_ngrok_domain(raw)


def test_from_env_normalizes_ngrok_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("NGROK_DOMAIN", "https://Mon-Pi.ngrok-free.app/webhooks/twilio/whatsapp")
    cfg = Config.from_env(require_notifiers=False, require_auth=False)
    assert cfg.ngrok_domain == "mon-pi.ngrok-free.app"


def test_from_env_rejects_invalid_ngrok_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("NGROK_DOMAIN", "https://mon-pi.ngrok-free.app:8080")
    with pytest.raises(ConfigError, match="NGROK_DOMAIN"):
        Config.from_env(require_notifiers=False, require_auth=False)

