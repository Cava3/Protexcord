"""Tests unitaires pour les commandes slash Discord."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from protexcord.config import Config
from protexcord.notifications import NotificationPreferences
from protexcord.notifiers.discord import ProtexcordBot
from protexcord.state import AlarmStatus


def _make_config(tmp_path: Path, *, target_type: str = "channel", target_id: int = 123) -> Config:
    return Config(
        discord_enabled=True,
        discord_bot_token="fake-token",
        discord_target_type=target_type,
        discord_target_id=target_id,
        notif_prefs_file=tmp_path / "notifications.json",
    )


def _make_interaction(
    *,
    channel_id: int = 123,
    user_id: int = 999,
    guild_id: int | None = 1,
    is_bot: bool = False,
):
    response = SimpleNamespace(
        send_message=AsyncMock(),
        defer=AsyncMock(),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        channel_id=channel_id,
        guild_id=guild_id,
        user=SimpleNamespace(id=user_id, bot=is_bot),
        response=response,
        followup=followup,
    )


def test_slash_commands_are_registered(tmp_path: Path) -> None:
    bot = ProtexcordBot(
        config=_make_config(tmp_path),
        get_snapshot=lambda: (None, False, None),
    )
    names = {cmd.name for cmd in bot.tree.get_commands()}
    assert {
        "status",
        "capteurs",
        "piles",
        "armer",
        "desarmer",
        "silence",
        "notif",
        "cycle",
        "ping",
        "infos",
        "webhook",
        "aide",
    }.issubset(names)


def test_slash_command_unauthorized_channel_rejected(tmp_path: Path) -> None:
    bot = ProtexcordBot(
        config=_make_config(tmp_path, target_type="channel", target_id=123),
        get_snapshot=lambda: (None, False, None),
    )
    interaction = _make_interaction(channel_id=456)
    asyncio.run(bot._execute_slash_command(interaction, "aide"))
    interaction.response.send_message.assert_awaited_once()
    kwargs = interaction.response.send_message.call_args.kwargs
    assert kwargs.get("ephemeral") is True


def test_slash_command_status_sends_embed(tmp_path: Path) -> None:
    status = AlarmStatus(
        fetched_at=datetime.now(timezone.utc),
        zones={"zone0": True},
        faults={"defaut0": False},
        host="192.168.1.42",
    )
    bot = ProtexcordBot(
        config=_make_config(tmp_path),
        get_snapshot=lambda: (status, True, None),
    )
    interaction = _make_interaction(channel_id=123)
    asyncio.run(bot._execute_slash_command(interaction, "status"))
    interaction.response.send_message.assert_awaited_once()
    assert "embed" in interaction.response.send_message.call_args.kwargs


def test_slash_command_notif_uses_slash_prefix_and_updates_prefs(tmp_path: Path) -> None:
    prefs = NotificationPreferences(tmp_path / "notifications.json")
    bot = ProtexcordBot(
        config=_make_config(tmp_path),
        get_snapshot=lambda: (None, True, None),
        notif_prefs=prefs,
    )
    interaction = _make_interaction(channel_id=123)
    asyncio.run(bot._execute_slash_command(interaction, "notif"))
    interaction.response.send_message.assert_awaited_once()
    msg = interaction.response.send_message.call_args.args[0]
    assert "/notif" in msg

    interaction2 = _make_interaction(channel_id=123)
    asyncio.run(bot._execute_slash_command(interaction2, "notif batterie off"))
    interaction2.response.send_message.assert_awaited_once()
    assert "désactivées" in interaction2.response.send_message.call_args.args[0]


def test_slash_command_action_defers_and_follows_up(tmp_path: Path) -> None:
    action_handler = AsyncMock(return_value="✅ Zones armées.")
    bot = ProtexcordBot(
        config=_make_config(tmp_path),
        get_snapshot=lambda: (None, True, None),
        action_handler=action_handler,
    )
    interaction = _make_interaction(channel_id=123)
    asyncio.run(bot._execute_slash_command(interaction, "armer A"))
    interaction.response.defer.assert_awaited_once()
    action_handler.assert_awaited_once()
    interaction.followup.send.assert_awaited_once_with("✅ Zones armées.")
    result_arg = action_handler.call_args.args[0]
    assert result_arg.kind == "arm"
    assert result_arg.zones == ("A",)
