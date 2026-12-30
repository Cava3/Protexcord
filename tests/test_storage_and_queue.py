"""Tests pour storage.py et queue.py."""

from __future__ import annotations

from pathlib import Path

from protexcord.notifications import NotificationType
from protexcord.queue import NotificationQueue
from protexcord.state import AlarmEvent, Severity
from protexcord.storage import read_json_file, remove_file_quiet, write_json_atomic


def test_atomic_json_roundtrip_and_remove(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "state.json"
    assert read_json_file(target) is None
    assert write_json_atomic(target, {"ok": True, "count": 3}) is True
    assert read_json_file(target) == {"ok": True, "count": 3}
    remove_file_quiet(target)
    assert not target.exists()
    remove_file_quiet(target)


def test_read_json_invalid_returns_none(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not valid json", encoding="utf-8")
    assert read_json_file(broken) is None


async def test_notification_queue_persists_and_flushes(tmp_path: Path) -> None:
    queue_file = tmp_path / "retry_queue.json"
    q = NotificationQueue(queue_file, max_size=2)
    ev1 = AlarmEvent(
        code="defaut3_nok",
        title="Intrusion",
        description="Alerte 1",
        severity=Severity.CRITICAL,
        notif_type=NotificationType.ALARM,
    )
    ev2 = AlarmEvent(
        code="alarm_offline",
        title="Hors ligne",
        description="Alerte 2",
        severity=Severity.CRITICAL,
        notif_type=NotificationType.DISCONNECT,
    )
    ev3 = AlarmEvent(
        code="system_cpu_temp_high",
        title="CPU chaud",
        description="Alerte 3",
        severity=Severity.WARNING,
        notif_type=NotificationType.SYSTEM,
    )
    q.enqueue(ev1)
    q.enqueue(ev2)
    q.enqueue(ev3)  # Évicte ev1 car max_size=2

    reloaded = NotificationQueue(queue_file, max_size=2)
    assert len(reloaded) == 2

    sent: list[str] = []

    async def flaky_sender(ev: AlarmEvent) -> bool:
        if len(sent) == 1:
            return False
        sent.append(ev.code)
        return True

    count_first = await reloaded.flush(flaky_sender)
    assert count_first == 1
    assert sent == ["alarm_offline"]
    assert len(reloaded) == 1

    async def ok_sender(ev: AlarmEvent) -> bool:
        sent.append(ev.code)
        return True

    count_second = await reloaded.flush(ok_sender)
    assert count_second == 1
    assert reloaded.is_empty
    assert sent == ["alarm_offline", "system_cpu_temp_high"]
