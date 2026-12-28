"""Tests unitaires pour notifications, filtrage et commandes interactives."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from protexcord.commands import (
    CommandContext,
    CommandResult,
    handle_command,
    parse_cycle_hours,
    parse_duration_seconds,
    parse_zones_argument,
)
from protexcord.config import Config
from protexcord.main import ServiceRunner
from protexcord.notifications import NotificationPreferences, NotificationType
from protexcord.notifiers.whatsapp import TwilioWhatsAppNotifier, compute_twilio_signature
from protexcord.protexiom import ProtexiomError
from protexcord.state import AlarmEvent, AlarmStatus, ElementStatus, Severity
from protexcord.system_info import (
    format_duration,
    parse_ip_addr_output,
    read_cpu_temperature_c,
    read_memory_usage,
)


def test_notification_preferences_persistence_and_filtering(tmp_path: Path) -> None:
    prefs_path = tmp_path / "notifications.json"
    prefs = NotificationPreferences.load(prefs_path)
    assert prefs.is_enabled(NotificationType.BATTERY) is True

    prefs.set_enabled(NotificationType.BATTERY, False)
    assert prefs_path.is_file()
    assert prefs.is_event_allowed("defaut0_nok") is False
    assert prefs.is_event_allowed("battery_low") is False
    assert prefs.is_event_allowed("defaut3_nok") is True

    reloaded = NotificationPreferences.load(prefs_path)
    assert reloaded.is_enabled(NotificationType.BATTERY) is False
    assert reloaded.is_enabled(NotificationType.ALARM) is True

    reloaded.set_all(False)
    assert reloaded.is_enabled(NotificationType.CYCLIC_TEST) is False
    reloaded.set_all(True)
    assert reloaded.is_enabled(NotificationType.CYCLIC_TEST) is True


def test_parse_zones_duration_and_cycle_helpers() -> None:
    assert parse_zones_argument([]) == ("A", "B", "C")
    assert parse_zones_argument(["tout"]) == ("A", "B", "C")
    assert parse_zones_argument(["a"]) == ("A",)
    assert parse_zones_argument(["zone", "b"]) == ("B",)
    assert parse_zones_argument(["c", "a"]) == ("A", "C")
    assert parse_zones_argument(["AB"]) == ("A", "B")
    assert parse_zones_argument(["Z"]) is None

    assert parse_duration_seconds("30m") == 1800.0
    assert parse_duration_seconds("1h") == 3600.0
    assert parse_duration_seconds("1h30") == 5400.0
    assert parse_duration_seconds("1h30m") == 5400.0
    assert parse_duration_seconds("90s") == 90.0
    assert parse_duration_seconds("15") == 900.0
    assert parse_duration_seconds("abc") is None

    assert parse_cycle_hours("0") == 0.0
    assert parse_cycle_hours("12") == 12.0
    assert parse_cycle_hours("1,5h") == 1.5
    assert parse_cycle_hours("9999") is None
    assert parse_cycle_hours("-2") is None


def test_system_info_helpers(tmp_path: Path) -> None:
    assert format_duration(45) == "45 s"
    assert format_duration(3665) == "1 h 1 min"
    assert format_duration(90000) == "1 j 1 h"

    thermal = tmp_path / "temp"
    thermal.write_text("47523\n", encoding="utf-8")
    assert read_cpu_temperature_c(thermal) == 47.523

    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:        1024000 kB\nMemAvailable:     768000 kB\n",
        encoding="utf-8",
    )
    assert read_memory_usage(meminfo) == (250, 1000)

    ip_out = (
        "1: lo    inet 127.0.0.1/8 scope host lo\n"
        "2: eth0  inet 192.168.50.1/24 brd 192.168.50.255 scope global eth0\n"
        "3: wlan0 inet 192.168.1.42/24 brd 192.168.1.255 scope global wlan0\n"
    )
    assert parse_ip_addr_output(ip_out) == [
        ("eth0", "192.168.50.1/24"),
        ("wlan0", "192.168.1.42/24"),
    ]


def test_command_parsing_all_commands(tmp_path: Path) -> None:
    prefs = NotificationPreferences.load(tmp_path / "notifs.json")
    ctx = CommandContext(source="Discord", online=True, notif_prefs=prefs, prefix="!")

    aide = handle_command("!aide", ctx)
    help_res = handle_command("!help", ctx)
    assert aide is not None and help_res is not None
    assert aide.text == help_res.text
    assert aide.text is not None
    for name in ("!capteurs", "!piles", "!armer", "!desarmer", "!silence", "!notif", "!cycle"):
        assert name in aide.text
    assert "!ping" in aide.text and "!test" in aide.text and "!infos" in aide.text

    # ping / test alias
    ping_res = handle_command("!ping", ctx)
    test_res = handle_command("!test", ctx)
    assert ping_res is not None and ping_res.kind == "ping"
    assert test_res is not None and test_res.kind == "ping"

    assert handle_command("!capteurs", ctx).kind == "sensors"  # type: ignore[union-attr]
    assert handle_command("!piles", ctx).kind == "batteries"  # type: ignore[union-attr]
    assert handle_command("!infos", ctx).kind == "infos"  # type: ignore[union-attr]

    # armer / desarmer
    arm_all = handle_command("!armer", ctx)
    assert arm_all is not None and arm_all.kind == "arm" and arm_all.zones == ("A", "B", "C")
    arm_a = handle_command("!armer a", ctx)
    assert arm_a is not None and arm_a.kind == "arm" and arm_a.zones == ("A",)
    disarm = handle_command("!désarmer B", ctx)
    assert disarm is not None and disarm.kind == "disarm" and disarm.zones == ("B",)
    bad_zone = handle_command("!armer X", ctx)
    assert bad_zone is not None and bad_zone.kind == "text" and bad_zone.text

    # silence
    sil_status = handle_command("!silence", ctx)
    assert sil_status is not None
    assert sil_status.kind == "silence" and sil_status.duration_seconds is None
    sil_start = handle_command("!silence 30m", ctx)
    assert sil_start is not None
    assert sil_start.kind == "silence" and sil_start.duration_seconds == 1800.0
    sil_stop = handle_command("!silence stop", ctx)
    assert sil_stop is not None and sil_stop.kind == "silence" and sil_stop.stop_silence is True
    sil_short = handle_command("!silence 2s", ctx)
    assert sil_short is not None and sil_short.kind == "text"

    # cycle
    cyc_show = handle_command("!cycle", ctx)
    assert cyc_show is not None and cyc_show.kind == "cycle" and cyc_show.cycle_hours is None
    cyc_set = handle_command("!cycle 6", ctx)
    assert cyc_set is not None and cyc_set.kind == "cycle" and cyc_set.cycle_hours == 6.0
    cyc_off = handle_command("!cycle off", ctx)
    assert cyc_off is not None and cyc_off.kind == "cycle" and cyc_off.cycle_hours == 0.0

    # notif
    show = handle_command("!notif", ctx)
    assert show is not None and show.text
    assert "Syntaxe : `!notif <type> <on/off>`" in show.text
    assert handle_command("!notif batterie off", ctx) is not None
    assert prefs.is_enabled(NotificationType.BATTERY) is False
    assert handle_command("!notif piles on", ctx) is not None
    assert prefs.is_enabled(NotificationType.BATTERY) is True


async def test_whatsapp_webhook_handles_actions_without_prefix(tmp_path: Path) -> None:
    cfg = Config(
        discord_enabled=False,
        whatsapp_enabled=True,
        twilio_account_sid="ACtest",
        twilio_auth_token="secret",
        twilio_whatsapp_from="whatsapp:+14155238886",
        whatsapp_recipients=("whatsapp:+33612345678",),
        twilio_validate_signature=True,
        twilio_webhook_path="/webhooks/twilio/whatsapp",
    )
    prefs = NotificationPreferences.load(tmp_path / "notifs.json")
    action_handler = AsyncMock(return_value="🛡️ Demande d'armement envoyée.")
    webhook_url = "https://demo.ngrok-free.app/webhooks/twilio/whatsapp"
    notifier = TwilioWhatsAppNotifier(
        config=cfg,
        get_snapshot=lambda: (AlarmStatus(host="192.168.50.10"), True, None),
        get_webhook_url=lambda: webhook_url,
        notif_prefs=prefs,
        action_handler=action_handler,
        start_server=False,
    )

    async with TestClient(TestServer(notifier.create_app())) as client:
        params = {"From": "whatsapp:+33612345678", "Body": "armer A"}
        sig = compute_twilio_signature(cfg.twilio_auth_token, webhook_url, params)
        resp = await client.post(
            cfg.twilio_webhook_path,
            data=params,
            headers={"X-Twilio-Signature": sig},
        )
        assert resp.status == 200
        assert "armement" in await resp.text()
        assert action_handler.await_args.args[0].kind == "arm"  # type: ignore[union-attr]
        assert action_handler.await_args.args[0].zones == ("A",)  # type: ignore[union-attr]

        params_test = {"From": "whatsapp:+33612345678", "Body": "test"}
        sig_test = compute_twilio_signature(cfg.twilio_auth_token, webhook_url, params_test)
        resp = await client.post(
            cfg.twilio_webhook_path,
            data=params_test,
            headers={"X-Twilio-Signature": sig_test},
        )
        assert resp.status == 200
        assert action_handler.await_args.args[0].kind == "ping"  # type: ignore[union-attr]


async def test_service_runner_sensors_batteries_ping_infos_and_cycle(tmp_path: Path) -> None:
    cfg = Config(
        discord_enabled=False,
        whatsapp_enabled=False,
        protexiom_password="secret",
        protexiom_card={"A1": "1234"},
        notif_prefs_file=tmp_path / "notifs.json",
        cyclic_test_interval_hours=24.0,
    )
    runner = ServiceRunner(cfg)
    elements = [
        ElementStatus(name="Porte entrée", battery_low=True, door_open=True),
        ElementStatus(name="Salon"),
    ]
    runner.client.fetch_elements = AsyncMock(return_value=elements)  # type: ignore[method-assign]
    runner.client.fetch_status = AsyncMock(  # type: ignore[method-assign]
        return_value=AlarmStatus(
            zones={"zone0": True, "zone1": False, "zone2": False},
            faults={"defaut0": True},
            host="192.168.50.10",
        )
    )

    sensors_txt = await runner.get_sensors_report()
    assert "Porte entrée" in sensors_txt
    assert "pile faible" in sensors_txt
    assert "Salon" in sensors_txt

    batteries_txt = await runner.get_batteries_report()
    assert "Porte entrée" in batteries_txt
    assert "Salon" not in batteries_txt

    # End-to-end ping/test
    ctx = CommandContext(source="Discord", latency_ms=42)
    ping_txt = await runner.run_end_to_end_test(ctx)
    assert "42 ms" in ping_txt
    assert "192.168.50.10" in ping_txt
    assert "2 capteur(s)" in ping_txt
    assert "1 pile(s) faible(s)" in ping_txt

    # infos
    infos_txt = await runner.handle_command_action(CommandResult(kind="infos"), ctx)
    assert "Informations système" in infos_txt
    assert "Test cyclique" in infos_txt

    # cycle persistence
    runner.notif_prefs.set_enabled(NotificationType.CYCLIC_TEST, False)
    msg = runner.handle_cycle(6.0, prefix="!")
    assert "6 h" in msg
    assert "désactivées" in msg
    reloaded = ServiceRunner(cfg)
    assert reloaded._cyclic_hours == 6.0


async def test_service_runner_silence_disarms_and_restores_only_if_armed(tmp_path: Path) -> None:
    cfg = Config(
        discord_enabled=False,
        whatsapp_enabled=False,
        notif_prefs_file=tmp_path / "notifs.json",
    )
    runner = ServiceRunner(cfg)
    runner.notifiers.send_event = AsyncMock(return_value=True)  # type: ignore[method-assign]
    runner.client.disarm_zones = AsyncMock(return_value=("A", "B"))  # type: ignore[method-assign]
    runner.client.arm_zones = AsyncMock(return_value=("A", "B"))  # type: ignore[method-assign]

    # Case 1: armed (A, B) -> silence disarms, mutes non-critical, preserves restore on extend,
    # and re-arms A, B when stopped.
    runner.client.fetch_status = AsyncMock(  # type: ignore[method-assign]
        return_value=AlarmStatus(zones={"zone0": True, "zone1": True, "zone2": False})
    )
    reply = await runner.handle_silence(duration_seconds=60.0, stop=False)
    assert "Zone A, Zone B" in reply
    runner.client.disarm_zones.assert_awaited_once_with(("A", "B"))

    # Battery alert muted during silence, critical intrusion alert STILL delivered
    assert (
        await runner._emit_event(
            AlarmEvent(
                code="battery_low",
                title="Piles",
                description="desc",
                severity=Severity.WARNING,
                notif_type=NotificationType.BATTERY,
            )
        )
        is False
    )
    assert (
        await runner._emit_event(
            AlarmEvent(
                code="defaut3_nok",
                title="Intrusion",
                description="desc",
                severity=Severity.CRITICAL,
                notif_type=NotificationType.ALARM,
            )
        )
        is True
    )
    runner.notifiers.send_event.assert_awaited_once()

    # Extending silence keeps original ("A", "B") restore zones
    await runner.handle_silence(duration_seconds=120.0, stop=False)
    assert runner._silence_restore_zones == ("A", "B")

    stop_reply = await runner.handle_silence(duration_seconds=None, stop=True)
    assert "Réactivation" in stop_reply
    runner.client.arm_zones.assert_awaited_once_with(("A", "B"))

    # Case 2: already disarmed -> silence does NOT arm when finished
    runner.client.disarm_zones.reset_mock()
    runner.client.arm_zones.reset_mock()
    runner.client.fetch_status = AsyncMock(  # type: ignore[method-assign]
        return_value=AlarmStatus(zones={"zone0": False, "zone1": False, "zone2": False})
    )
    await runner.handle_silence(duration_seconds=0.05, stop=False)
    runner.client.disarm_zones.assert_not_awaited()
    await asyncio.sleep(0.12)
    runner.client.arm_zones.assert_not_awaited()
    assert runner.silence_remaining_seconds is None

    # Case 3: disarm failure aborts silence cleanly
    runner.client.fetch_status = AsyncMock(  # type: ignore[method-assign]
        return_value=AlarmStatus(zones={"zone0": True})
    )
    runner.client.disarm_zones = AsyncMock(side_effect=ProtexiomError("auth ko"))  # type: ignore[method-assign]
    err_reply = await runner.handle_silence(duration_seconds=60.0, stop=False)
    assert "annulé" in err_reply
    assert runner.silence_remaining_seconds is None
