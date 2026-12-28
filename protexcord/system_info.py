"""Collecte d'informations système légères (Raspberry Pi / Linux, stdlib uniquement)."""

from __future__ import annotations

import os
import platform
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path

from protexcord import __version__

_MEMINFO_KEY_RE = re.compile(r"^(\w+):\s+(\d+)\s+kB$")
_IP_ADDR_LINE_RE = re.compile(r"^\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+/\d+)")


def format_duration(seconds: float) -> str:
    """Formate une durée en secondes de manière lisible en français."""
    total = max(0, int(round(seconds)))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days} j")
    if hours:
        parts.append(f"{hours} h")
    if minutes:
        parts.append(f"{minutes} min")
    if secs and not days and not hours:
        parts.append(f"{secs} s")
    return " ".join(parts) or "0 s"


def read_cpu_temperature_c(
    thermal_file: Path = Path("/sys/class/thermal/thermal_zone0/temp"),
) -> float | None:
    """Lit la température CPU (°C) depuis sysfs sur Raspberry Pi."""
    try:
        raw = thermal_file.read_text(encoding="utf-8").strip()
        value = float(raw)
    except (OSError, ValueError):
        return None
    return value / 1000.0 if value > 200 else value


def read_memory_usage(meminfo_file: Path = Path("/proc/meminfo")) -> tuple[int, int] | None:
    """Retourne (utilisé_Mo, total_Mo) depuis /proc/meminfo."""
    try:
        lines = meminfo_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    values_kb: dict[str, int] = {}
    for line in lines:
        match = _MEMINFO_KEY_RE.match(line.strip())
        if match:
            values_kb[match.group(1)] = int(match.group(2))
    total_kb = values_kb.get("MemTotal")
    available_kb = values_kb.get("MemAvailable")
    if total_kb is None or available_kb is None or total_kb <= 0:
        return None
    used_mb = max(0, (total_kb - available_kb) // 1024)
    total_mb = total_kb // 1024
    return used_mb, total_mb


def read_disk_usage(path: str | Path = "/") -> tuple[float, float] | None:
    """Retourne (utilisé_Go, total_Go) pour la partition racine."""
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    gib = 1024**3
    return round(usage.used / gib, 1), round(usage.total / gib, 1)


def read_system_uptime(uptime_file: Path = Path("/proc/uptime")) -> float | None:
    """Retourne l'uptime système en secondes."""
    try:
        first = uptime_file.read_text(encoding="utf-8").split()[0]
        return float(first)
    except (OSError, IndexError, ValueError):
        return None


def parse_ip_addr_output(output: str) -> list[tuple[str, str]]:
    """Extrait les paires (interface, ip/masque) depuis `ip -4 -o addr show`."""
    interfaces: list[tuple[str, str]] = []
    for line in output.splitlines():
        match = _IP_ADDR_LINE_RE.match(line.strip())
        if not match:
            continue
        iface, addr = match.group(1), match.group(2)
        if iface == "lo":
            continue
        interfaces.append((iface, addr))
    return interfaces


def read_network_addresses() -> list[tuple[str, str]]:
    """Retourne les adresses IPv4 locales des interfaces réseau actives."""
    try:
        proc = subprocess.run(
            ["ip", "-4", "-o", "addr", "show"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            return parse_ip_addr_output(proc.stdout)
    except (OSError, subprocess.SubprocessError):
        pass
    return []


def collect_system_info(
    *,
    started_at_monotonic: float,
    channels: tuple[str, ...],
    alarm_host: str | None,
    alarm_online: bool,
    cyclic_hours: float,
    silence_remaining_seconds: float | None = None,
) -> str:
    """Construit un résumé texte lisible de l'état de Protexcord et du Raspberry Pi."""
    proc_uptime = format_duration(time.monotonic() - started_at_monotonic)
    sys_uptime = read_system_uptime()
    cpu_temp = read_cpu_temperature_c()
    mem = read_memory_usage()
    disk = read_disk_usage("/")
    nets = read_network_addresses()
    hostname = socket.gethostname()
    arch = platform.machine() or os.uname().machine
    py_ver = platform.python_version()

    lines = [
        "**Informations système — Protexcord**",
        f"• Version : `{__version__}` (Python `{py_ver}` • `{arch}`)",
        f"• Hôte : `{hostname}`",
        f"• Uptime Protexcord : `{proc_uptime}`",
    ]
    if sys_uptime is not None:
        lines.append(f"• Uptime système : `{format_duration(sys_uptime)}`")
    if cpu_temp is not None:
        lines.append(f"• Température CPU : `{cpu_temp:.1f} °C`")
    if mem is not None:
        used_mb, total_mb = mem
        pct = round((used_mb / total_mb) * 100) if total_mb else 0
        lines.append(f"• Mémoire RAM : `{used_mb} / {total_mb} Mo` ({pct}%)")
    if disk is not None:
        used_gb, total_gb = disk
        lines.append(f"• Disque `/` : `{used_gb:.1f} / {total_gb:.1f} Go`")
    if nets:
        net_str = ", ".join(f"`{iface}`: `{ip}`" for iface, ip in nets)
        lines.append(f"• Réseau : {net_str}")

    lines.append(f"• Canaux actifs : {', '.join(channels) or 'aucun'}")
    if alarm_online and alarm_host:
        lines.append(f"• Centrale : 🟢 en ligne (`{alarm_host}`)")
    else:
        lines.append("• Centrale : 🔴 hors ligne")

    cycle_label = f"toutes les `{cyclic_hours:g} h`" if cyclic_hours > 0 else "désactivé"
    lines.append(f"• Test cyclique : {cycle_label}")

    if silence_remaining_seconds is not None and silence_remaining_seconds > 0:
        lines.append(
            f"• Mode silence : 🔇 actif (reste `{format_duration(silence_remaining_seconds)}`)"
        )
    else:
        lines.append("• Mode silence : inactif")

    return "\n".join(lines)
