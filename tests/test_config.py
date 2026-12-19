"""Tests unitaires pour protexcord.config."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from protexcord.config import Config, ConfigError


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in [
        "DISCORD_BOT_TOKEN",
        "DISCORD_TARGET_TYPE",
        "DISCORD_TARGET_ID",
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
        "LOG_LEVEL",
    ]:
        monkeypatch.delenv(key, raising=False)


def test_from_env_valid_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "abc.def.ghi")
    monkeypatch.setenv("DISCORD_TARGET_TYPE", "channel")
    monkeypatch.setenv("DISCORD_TARGET_ID", "123456789012345678")

    cfg = Config.from_env()
    assert cfg.discord_bot_token == "abc.def.ghi"
    assert cfg.discord_target_type == "channel"
    assert cfg.discord_target_id == 123456789012345678
    assert cfg.protexiom_host is None
    assert cfg.poll_interval == 5.0
    assert cfg.has_auth is False


def test_from_env_valid_user_and_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    env_file = tmp_path / "protexcord.env"
    env_file.write_text(
        'DISCORD_BOT_TOKEN="tok123"\n'
        "DISCORD_TARGET_TYPE=user\n"
        "DISCORD_TARGET_ID=987654321\n"
        "PROTEXIOM_HOST=192.168.50.12\n"
        "POLL_INTERVAL=10\n",
        encoding="utf-8",
    )

    cfg = Config.from_env(env_file=env_file)
    assert cfg.discord_bot_token == "tok123"
    assert cfg.discord_target_type == "user"
    assert cfg.discord_target_id == 987654321
    assert cfg.protexiom_host == "192.168.50.12"
    assert cfg.poll_interval == 10.0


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


def test_from_env_probe_allows_missing_discord(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    cfg = Config.from_env(require_discord=False)
    assert cfg.discord_bot_token == ""
    assert cfg.discord_target_id == 0


def test_from_env_card_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    card_path = tmp_path / "card.json"
    card_path.write_text(json.dumps({"a1": "1234", "F5": "5678"}), encoding="utf-8")
    monkeypatch.setenv("PROTEXIOM_PASSWORD", "secret")
    monkeypatch.setenv("PROTEXIOM_CARD_FILE", str(card_path))

    cfg = Config.from_env(require_discord=False)
    assert cfg.has_auth is True
    assert cfg.protexiom_card == {"A1": "1234", "F5": "5678"}
