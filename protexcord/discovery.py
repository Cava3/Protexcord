"""Auto-découverte d'une centrale Somfy Protexiom sur un réseau local existant."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp

from protexcord.protexiom import ProtexiomError, parse_status_xml
from protexcord.state import AlarmStatus
from protexcord.system_info import read_network_addresses

logger = logging.getLogger(__name__)

# Noms locaux / mDNS essayés de façon opportuniste (certains firmwares ou routeurs
# exposent un alias DHCP/DNS local).
KNOWN_LOCAL_HOSTNAMES: tuple[str, ...] = (
    "protexiom",
    "protexiom.local",
    "protexiom.home",
    "protexiom.lan",
    "protexial",
    "protexial.local",
    "somfy",
    "somfy.local",
    "alarme",
    "alarme.local",
    "alarm",
    "alarm.local",
)

# Préfixes MAC OUI connus attribués à Somfy / Myfox.
SOMFY_MAC_OUIS: dict[str, str] = {
    "4c:c2:06": "Somfy",
    "40:d8:55": "Somfy SAS",
    "00:76:b1": "Somfy-Protect / Myfox",
}

_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_MAC_RE = re.compile(r"^(?:[0-9a-f]{2}:){5}[0-9a-f]{2}$", re.IGNORECASE)
_NEIGH_LINE_RE = re.compile(
    r"^(\d{1,3}(?:\.\d{1,3}){3})\s+dev\s+\S+(?:\s+lladdr\s+([0-9a-fA-F:]{17}))?",
)


@dataclass(frozen=True, slots=True)
class DiscoveredAlarm:
    """Résultat de détection d'une centrale Somfy Protexiom sur le réseau."""

    host: str
    port: int = 80
    use_https: bool = False
    source: str = "scan"
    mac: str | None = None
    vendor: str | None = None
    hostname: str | None = None
    active_zones: tuple[str, ...] = ()
    active_faults: tuple[str, ...] = ()
    auth_required: bool = False

    @property
    def url(self) -> str:
        scheme = "https" if self.use_https else "http"
        default_port = 443 if self.use_https else 80
        if self.port == default_port:
            return f"{scheme}://{self.host}"
        return f"{scheme}://{self.host}:{self.port}"

    def to_dict(self) -> dict[str, object]:
        return {
            "host": self.host,
            "port": self.port,
            "use_https": self.use_https,
            "url": self.url,
            "source": self.source,
            "mac": self.mac,
            "vendor": self.vendor,
            "hostname": self.hostname,
            "active_zones": list(self.active_zones),
            "active_faults": list(self.active_faults),
            "auth_required": self.auth_required,
        }


def match_somfy_oui(mac: str | None) -> str | None:
    """Retourne le nom du fabricant Somfy si le préfixe MAC correspond."""
    if not mac:
        return None
    normalized = mac.strip().lower().replace("-", ":")
    if not _MAC_RE.match(normalized):
        return None
    prefix = normalized[:8]
    return SOMFY_MAC_OUIS.get(prefix)


def parse_arp_table(text: str) -> list[tuple[str, str | None]]:
    """Parse ``ip neigh show`` ou ``/proc/net/arp`` en couples ``(ip, mac)``."""
    entries: list[tuple[str, str | None]] = []
    seen: dict[str, str | None] = {}

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("ip address"):
            continue

        ip: str | None = None
        mac: str | None = None

        # Format `ip neigh show`: "192.168.1.42 dev wlan0 lladdr 4c:c2:06:aa:bb:cc REACHABLE"
        neigh_match = _NEIGH_LINE_RE.match(line)
        if neigh_match:
            ip = neigh_match.group(1)
            mac_raw = neigh_match.group(2)
            if mac_raw and _MAC_RE.match(mac_raw):
                mac = mac_raw.lower()
            if "FAILED" in line or "INCOMPLETE" in line:
                continue
        else:
            # Format `/proc/net/arp`: IP HW_type Flags HW_address Mask Device
            parts = line.split()
            if len(parts) >= 4 and _IPV4_RE.match(parts[0]):
                ip = parts[0]
                if parts[2] == "0x0":
                    continue
                if _MAC_RE.match(parts[3]) and parts[3] != "00:00:00:00:00:00":
                    mac = parts[3].lower()

        if ip is None:
            continue
        if ip not in seen or (seen[ip] is None and mac is not None):
            seen[ip] = mac

    for ip, mac in seen.items():
        entries.append((ip, mac))
    return entries


def read_arp_neighbors(proc_arp_file: Path = Path("/proc/net/arp")) -> list[tuple[str, str | None]]:
    """Lit les voisins IPv4 connus (cache ARP local)."""
    try:
        proc = subprocess.run(
            ["ip", "-4", "neigh", "show"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return parse_arp_table(proc.stdout)
    except (OSError, subprocess.SubprocessError):
        pass

    try:
        if proc_arp_file.is_file():
            return parse_arp_table(proc_arp_file.read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        pass
    return []


def candidate_ips_from_interfaces(
    interfaces: Sequence[tuple[str, str]],
) -> list[str]:
    """Calcule les IPs locales à scanner (limitées à un /24 par interface)."""
    candidates: list[str] = []
    seen: set[str] = set()

    for _iface, cidr in interfaces:
        try:
            iface_ip = ipaddress.IPv4Interface(cidr)
        except ValueError:
            continue
        own_ip = iface_ip.ip
        if own_ip.is_loopback or own_ip.is_link_local or not own_ip.is_private:
            continue

        # Si le masque est plus large que /24 (ex: /16), on reste sur le /24 local
        # pour éviter de balayer des milliers d'adresses sur un Raspberry Pi 2 B.
        if iface_ip.network.prefixlen < 24:
            network = ipaddress.IPv4Network(f"{own_ip}/24", strict=False)
        else:
            network = iface_ip.network

        for host_ip in network.hosts():
            if host_ip == own_ip:
                continue
            ip_str = str(host_ip)
            if ip_str not in seen:
                seen.add(ip_str)
                candidates.append(ip_str)

    return candidates


def is_protexiom_status_payload(payload: bytes | str) -> AlarmStatus | None:
    """Vérifie qu'une réponse ``/status.xml`` correspond bien à une Somfy Protexiom."""
    try:
        status = parse_status_xml(payload)
    except ProtexiomError:
        return None
    if not status.zones and not status.faults:
        return None
    return status


def is_protexiom_empty_skeleton(payload: bytes | str) -> bool:
    """Reconnaît le squelette XML vide retourné par ``/default.htm`` sans cookie ``sid``."""
    text = payload.decode("utf-8", errors="ignore") if isinstance(payload, bytes) else payload
    text = re.sub(r"<\?xml[^>]*\?>", "", text.strip(), count=1).strip()
    if not text:
        return False
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return False
    if root.tag.strip().lower() != "response":
        return False
    tags = {child.tag.strip().lower(): (child.text or "").strip() for child in root}
    return "zone0" in tags and "defaut0" in tags and all(v == "" for v in tags.values())


def _resolve_hostname_sync(hostname: str) -> str | None:
    try:
        infos = socket.getaddrinfo(hostname, None, family=socket.AF_INET, type=socket.SOCK_STREAM)
    except OSError:
        return None
    for info in infos:
        addr = info[4][0]
        if isinstance(addr, str) and _IPV4_RE.match(addr):
            return addr
    return None


async def resolve_known_hostnames(
    hostnames: Iterable[str] = KNOWN_LOCAL_HOSTNAMES,
    *,
    timeout: float = 1.0,
) -> list[tuple[str, str]]:
    """Résout en parallèle les noms d'hôtes locaux / mDNS candidats."""

    async def _resolve_one(name: str) -> tuple[str, str] | None:
        try:
            ip = await asyncio.wait_for(
                asyncio.to_thread(_resolve_hostname_sync, name),
                timeout=timeout,
            )
        except (TimeoutError, OSError):
            return None
        if ip:
            return (name, ip)
        return None

    results = await asyncio.gather(*(_resolve_one(h) for h in hostnames))
    return [item for item in results if item is not None]


def _build_base_url(host: str, port: int, use_https: bool) -> str:
    scheme = "https" if use_https else "http"
    default_port = 443 if use_https else 80
    if port == default_port:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


async def probe_candidate(
    session: aiohttp.ClientSession,
    host: str,
    *,
    port: int = 80,
    use_https: bool = False,
    source: str = "scan",
    mac: str | None = None,
    vendor: str | None = None,
    hostname: str | None = None,
) -> DiscoveredAlarm | None:
    """Interroge ``GET /status.xml`` sur un hôte candidat et vérifie la signature Protexiom."""
    url = f"{_build_base_url(host, port, use_https)}/status.xml"
    auth_required = False
    try:
        async with session.get(url, allow_redirects=False) as resp:
            if resp.status == 200:
                payload = await resp.read()
                status = is_protexiom_status_payload(payload)
                if status is None:
                    return None
                active_zones = tuple(status.active_zones)
                active_faults = tuple(status.active_faults)
            elif resp.status in (301, 302, 303):
                location = resp.headers.get("Location", "")
                if "default.htm" not in location.lower():
                    return None
                fallback_url = urljoin(url, location)
                if urlsplit(fallback_url).netloc != urlsplit(url).netloc:
                    return None
                async with session.get(fallback_url, allow_redirects=False) as fb_resp:
                    if fb_resp.status != 200:
                        return None
                    fb_payload = await fb_resp.read()
                if not is_protexiom_empty_skeleton(fb_payload):
                    return None
                auth_required = True
                active_zones = ()
                active_faults = ()
            else:
                return None
    except (aiohttp.ClientError, TimeoutError, OSError):
        return None

    return DiscoveredAlarm(
        host=host,
        port=port,
        use_https=use_https,
        source=source,
        mac=mac,
        vendor=vendor,
        hostname=hostname,
        active_zones=active_zones,
        active_faults=active_faults,
        auth_required=auth_required,
    )


def _sort_key(alarm: DiscoveredAlarm) -> tuple[int, int, tuple[int, ...], str]:
    vendor_rank = 0 if alarm.vendor else 1
    source_rank = {"hostname": 0, "mac": 1, "arp": 2, "extra": 3, "scan": 4}.get(alarm.source, 5)
    try:
        ip_tuple = tuple(int(part) for part in str(ipaddress.IPv4Address(alarm.host)).split("."))
    except ValueError:
        ip_tuple = (999, 999, 999, 999)
    return (vendor_rank, source_rank, ip_tuple, alarm.host)


async def discover_alarms(
    *,
    port: int = 80,
    use_https: bool = False,
    timeout: float = 1.5,
    concurrency: int = 48,
    full_scan: bool = False,
    hostnames: Sequence[str] = KNOWN_LOCAL_HOSTNAMES,
    extra_hosts: Sequence[str] = (),
    interfaces: Sequence[tuple[str, str]] | None = None,
    arp_neighbors: Sequence[tuple[str, str | None]] | None = None,
) -> list[DiscoveredAlarm]:
    """Tente de détecter automatiquement une ou plusieurs centrales Somfy Protexiom.

    Phase 1 (rapide) :
      - Hôtes explicitement fournis (``extra_hosts``)
      - Noms locaux / mDNS connus (``protexiom.local``, ``somfy.local``, etc.)
      - Entrées du cache ARP dont le préfixe MAC correspond à Somfy / Myfox

    Phase 2 (si rien trouvé en phase 1 ou si ``full_scan=True``) :
      - Autres voisins du cache ARP local
      - Scan HTTP ``/status.xml`` du sous-réseau local ``/24`` de chaque interface active
    """
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    connector = aiohttp.TCPConnector(limit=max(1, concurrency), ssl=False)
    semaphore = asyncio.Semaphore(max(1, concurrency))
    found: dict[tuple[str, int, bool], DiscoveredAlarm] = {}
    probed_ips: set[str] = set()

    neighbors = list(arp_neighbors) if arp_neighbors is not None else read_arp_neighbors()
    ip_to_mac: dict[str, str | None] = {ip: mac for ip, mac in neighbors}

    async def _run_probe(
        session: aiohttp.ClientSession,
        host: str,
        *,
        source: str,
        mac: str | None = None,
        vendor: str | None = None,
        hostname: str | None = None,
    ) -> DiscoveredAlarm | None:
        async with semaphore:
            return await probe_candidate(
                session,
                host,
                port=port,
                use_https=use_https,
                source=source,
                mac=mac,
                vendor=vendor,
                hostname=hostname,
            )

    def _record(alarm: DiscoveredAlarm | None) -> None:
        if alarm is None:
            return
        key = (alarm.host, alarm.port, alarm.use_https)
        existing = found.get(key)
        if existing is None or _sort_key(alarm) < _sort_key(existing):
            found[key] = alarm

    async with aiohttp.ClientSession(timeout=client_timeout, connector=connector) as session:
        # --- Phase 1 : détection rapide ---
        phase1_tasks: list[asyncio.Task[DiscoveredAlarm | None]] = []

        for host in extra_hosts:
            clean = host.strip()
            if not clean:
                continue
            probed_ips.add(clean)
            mac = ip_to_mac.get(clean)
            phase1_tasks.append(
                asyncio.create_task(
                    _run_probe(
                        session,
                        clean,
                        source="extra",
                        mac=mac,
                        vendor=match_somfy_oui(mac),
                    )
                )
            )

        resolved_names = await resolve_known_hostnames(hostnames, timeout=min(timeout, 1.0))
        ip_to_hostname: dict[str, str] = {}
        for name, ip in resolved_names:
            ip_to_hostname.setdefault(ip, name)
            if ip not in probed_ips:
                probed_ips.add(ip)
                mac = ip_to_mac.get(ip)
                phase1_tasks.append(
                    asyncio.create_task(
                        _run_probe(
                            session,
                            ip,
                            source="hostname",
                            mac=mac,
                            vendor=match_somfy_oui(mac),
                            hostname=name,
                        )
                    )
                )

        for ip, mac in neighbors:
            vendor = match_somfy_oui(mac)
            if vendor and ip not in probed_ips:
                probed_ips.add(ip)
                phase1_tasks.append(
                    asyncio.create_task(
                        _run_probe(
                            session,
                            ip,
                            source="mac",
                            mac=mac,
                            vendor=vendor,
                            hostname=ip_to_hostname.get(ip),
                        )
                    )
                )

        if phase1_tasks:
            for result in await asyncio.gather(*phase1_tasks):
                _record(result)

        # --- Phase 2 : ARP complet + scan /24 du réseau local ---
        if not found or full_scan:
            phase2_tasks: list[asyncio.Task[DiscoveredAlarm | None]] = []

            for ip, mac in neighbors:
                if ip not in probed_ips:
                    probed_ips.add(ip)
                    phase2_tasks.append(
                        asyncio.create_task(
                            _run_probe(
                                session,
                                ip,
                                source="arp",
                                mac=mac,
                                vendor=match_somfy_oui(mac),
                                hostname=ip_to_hostname.get(ip),
                            )
                        )
                    )

            active_ifaces = (
                list(interfaces) if interfaces is not None else read_network_addresses()
            )
            for ip in candidate_ips_from_interfaces(active_ifaces):
                if ip not in probed_ips:
                    probed_ips.add(ip)
                    mac = ip_to_mac.get(ip)
                    phase2_tasks.append(
                        asyncio.create_task(
                            _run_probe(
                                session,
                                ip,
                                source="scan",
                                mac=mac,
                                vendor=match_somfy_oui(mac),
                                hostname=ip_to_hostname.get(ip),
                            )
                        )
                    )

            if phase2_tasks:
                for result in await asyncio.gather(*phase2_tasks):
                    _record(result)

    return sorted(found.values(), key=_sort_key)
