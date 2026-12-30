"""Tests ciblés pour ServiceRunner (silence persisté, retry queue, santé Pi, confirmation)."""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

from protexcord.config import Config
from protexcord.protexiom import PartialZoneCommandError, ProtexiomError
from protexcord.service import ServiceRunner, _load_silence_state, _save_silence_state
from protexcord.state import AlarmEvent, AlarmStatus, Severity


def _make_config(tmp_path: Path) -> Config:
    return Config(
        discord_enabled=False,
        whatsapp_enabled=False,
        protexiom_connection_mode="network",
        protexiom_host="192.168.1.42",
        notif_prefs_file=tmp_path / "notifications.json",
    )


async def test_silence_refuses_when_status_uninitialized(tmp_path: Path) -> None:
    runner = ServiceRunner(_make_config(tmp_path))
    runner.client.fetch_status = AsyncMock(side_effect=ProtexiomError("timeout"))  # type: ignore[method-assign]

    reply = await runner.handle_silence(duration_seconds=300, stop=False)
    assert "non" in reply.lower() or "initialisé" in reply.lower()
    assert runner.silence_remaining_seconds is None


async def test_silence_persists_and_restores_expired(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    silence_file = tmp_path / "silence.json"
    _save_silence_state(silence_file, time.time() - 10, ("A", "C"))
    assert _load_silence_state(silence_file) is not None

    runner = ServiceRunner(cfg)
    runner.client.arm_zones = AsyncMock(return_value=("A", "C"))  # type: ignore[method-assign]
    runner.notifiers.send_event = AsyncMock(return_value=True)  # type: ignore[method-assign]

    await runner._restore_persisted_silence()
    runner.client.arm_zones.assert_awaited_once_with(("A", "C"))
    assert not silence_file.exists()
    assert runner.silence_remaining_seconds is None


async def test_control_alarm_fast_confirmation_and_partial_warning(tmp_path: Path) -> None:
    runner = ServiceRunner(_make_config(tmp_path))
    runner.client.arm_zones = AsyncMock(return_value=("A", "B"))  # type: ignore[method-assign]
    runner.client.fetch_status = AsyncMock(  # type: ignore[method-assign]
        return_value=AlarmStatus(zones={"zone0": True, "zone1": True, "zone2": False})
    )

    msg = await runner.control_alarm("arm", ("A", "B"))
    assert "Confirmation" in msg

    runner.client.disarm_zones = AsyncMock(  # type: ignore[method-assign]
        side_effect=PartialZoneCommandError(
            "Partiel",
            applied_zones=("A",),
            failed_zones=("B",),
        )
    )
    partial_msg = await runner.control_alarm("disarm", ("A", "B"))
    assert "partiellement" in partial_msg.lower()
    assert "Zone A" in partial_msg
    assert "Zone B" in partial_msg


async def test_queue_and_internet_recovery_notification(tmp_path: Path) -> None:
    runner = ServiceRunner(_make_config(tmp_path))
    ev = AlarmEvent(
        code="defaut3_nok",
        title="Intrusion",
        description="Test coupure",
        severity=Severity.CRITICAL,
    )
    runner.notifiers.send_event = AsyncMock(return_value=False)  # type: ignore[method-assign]
    ok = await runner._emit_event(ev)
    assert ok is False
    assert len(runner.queue) == 1

    sent_codes: list[str] = []

    async def restore_send(event: AlarmEvent) -> bool:
        sent_codes.append(event.code)
        return True

    runner.notifiers.send_event = restore_send  # type: ignore[assignment]
    flushed = await runner.flush_notification_queue()
    assert flushed == 1
    assert runner.queue.is_empty
    assert sent_codes == ["defaut3_nok", "internet_online"]


async def test_system_health_alerts_with_hysteresis(tmp_path: Path) -> None:
    runner = ServiceRunner(_make_config(tmp_path))
    runner.notifiers.send_event = AsyncMock(return_value=True)  # type: ignore[method-assign]

    with (
        patch("protexcord.service.read_cpu_temperature_c", return_value=87.5),
        patch("protexcord.service.read_disk_usage", return_value=(9.2, 10.0)),
    ):
        events = await runner.check_system_health()
    assert {e.code for e in events} == {"system_cpu_temp_high", "system_disk_high"}

    # Pas de spam tant qu'on reste au-dessus du seuil de reprise
    with (
        patch("protexcord.service.read_cpu_temperature_c", return_value=83.0),
        patch("protexcord.service.read_disk_usage", return_value=(8.8, 10.0)),
    ):
        events_repeat = await runner.check_system_health()
    assert events_repeat == []

    # Reprise une fois sous les seuils d'hystérésis
    with (
        patch("protexcord.service.read_cpu_temperature_c", return_value=75.0),
        patch("protexcord.service.read_disk_usage", return_value=(7.0, 10.0)),
    ):
        events_recover = await runner.check_system_health()
    assert {e.code for e in events_recover} == {"system_cpu_temp_ok", "system_disk_ok"}
