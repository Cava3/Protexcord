"""Tests unitaires pour system_info.py."""

from __future__ import annotations

from pathlib import Path

from protexcord.system_info import (
    format_duration,
    parse_ip_addr_output,
    read_cpu_temperature_c,
    read_memory_usage,
    read_system_uptime,
)


def test_format_duration() -> None:
    assert format_duration(0) == "0 s"
    assert format_duration(45) == "45 s"
    assert format_duration(125) == "2 min 5 s"
    assert format_duration(3661) == "1 h 1 min"
    assert format_duration(90000) == "1 j 1 h"


def test_read_cpu_temperature_c(tmp_path: Path) -> None:
    thermal = tmp_path / "temp"
    thermal.write_text("54321\n", encoding="utf-8")
    assert read_cpu_temperature_c(thermal) == 54.321
    thermal.write_text("62.5\n", encoding="utf-8")
    assert read_cpu_temperature_c(thermal) == 62.5
    assert read_cpu_temperature_c(tmp_path / "missing") is None


def test_read_memory_usage(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:        1024000 kB\nMemAvailable:     512000 kB\n",
        encoding="utf-8",
    )
    assert read_memory_usage(meminfo) == (500, 1000)
    assert read_memory_usage(tmp_path / "missing") is None


def test_read_system_uptime(tmp_path: Path) -> None:
    uptime = tmp_path / "uptime"
    uptime.write_text("12345.67 45678.90\n", encoding="utf-8")
    assert read_system_uptime(uptime) == 12345.67


def test_parse_ip_addr_output() -> None:
    sample = """
1: lo    inet 127.0.0.1/8 scope host lo
2: eth0    inet 192.168.50.1/24 brd 192.168.50.255 scope global eth0
3: wlan0    inet 192.168.1.42/24 brd 192.168.1.255 scope global wlan0
"""
    assert parse_ip_addr_output(sample) == [
        ("eth0", "192.168.50.1/24"),
        ("wlan0", "192.168.1.42/24"),
    ]
