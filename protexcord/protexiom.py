"""Client asynchrone pour l'interface web locale Somfy Protexiom."""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

import aiohttp

from protexcord.config import Config
from protexcord.state import AlarmStatus

logger = logging.getLogger(__name__)

# Valeurs interprétées comme vraies/fausses dans status.xml
_ZONE_ON_VALUES = {"on", "1", "true", "active", "armed"}
_ZONE_OFF_VALUES = {"off", "0", "false", "inactive", "disarmed"}
_FAULT_OK_VALUES = {"ok", "0", "none", "false"}
_FAULT_NOK_VALUES = {"nok", "ko", "1", "true", "fault", "alarm", "err", "error"}

# Regex tolérante pour repérer une coordonnée de carte (ex: A1..F5) dans login.htm
_CARD_COORD_RE = re.compile(
    r"(?:code|cl[eé]|key|carte|authentification)[^A-F0-9]{0,25}\b([A-F][1-5])\b",
    re.IGNORECASE,
)


class ProtexiomError(RuntimeError):
    """Erreur de communication ou de parsing avec la centrale."""


def discover_host_from_leases(leases_file: Path) -> str | None:
    """Retourne l'IP du bail DHCP le plus récent dans dnsmasq.leases."""
    if not leases_file.is_file():
        return None
    best_expiry = -1
    best_ip: str | None = None
    for raw_line in leases_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = raw_line.split()
        if len(parts) < 3:
            continue
        expiry_str, _mac, ip = parts[0], parts[1], parts[2]
        if not re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", ip):
            continue
        try:
            expiry = int(expiry_str)
        except ValueError:
            expiry = 0
        if expiry >= best_expiry:
            best_expiry = expiry
            best_ip = ip
    return best_ip


def decode_protexiom_bytes(payload: bytes) -> str:
    """Décode les octets retournés par la centrale (souvent iso-8859-15)."""
    declared = re.search(rb'encoding=["\']([^"\']+)["\']', payload[:200], re.IGNORECASE)
    candidates: list[str] = []
    if declared:
        candidates.append(declared.group(1).decode("ascii", errors="ignore"))
    candidates.extend(["utf-8", "iso-8859-15", "latin-1"])
    for enc in candidates:
        try:
            return payload.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return payload.decode("latin-1", errors="replace")


def parse_status_xml(payload: bytes | str, host: str = "") -> AlarmStatus:
    """Parse status.xml de la centrale Somfy Protexiom."""
    text = decode_protexiom_bytes(payload) if isinstance(payload, bytes) else payload
    text = text.strip()
    if not text:
        raise ProtexiomError("Réponse status.xml vide.")

    # Nettoie une éventuelle déclaration encoding incompatible après décodage en str
    cleaned = re.sub(r'<\?xml[^>]*\?>', "", text, count=1).strip()
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError as exc:
        raise ProtexiomError(f"XML status.xml invalide : {exc}") from exc

    zones: dict[str, bool] = {}
    faults: dict[str, bool] = {}
    raw_fields: dict[str, str] = {}

    for child in root:
        tag = child.tag.strip().lower()
        value = (child.text or "").strip()
        val_lower = value.lower()
        raw_fields[tag] = value

        if tag.startswith("zone"):
            if val_lower in _ZONE_ON_VALUES:
                zones[tag] = True
            elif val_lower in _ZONE_OFF_VALUES:
                zones[tag] = False
            else:
                logger.debug("Valeur de zone inconnue : %s=%r", tag, value)
        elif tag.startswith("defaut") or tag.startswith("default"):
            if val_lower in _FAULT_NOK_VALUES:
                faults[tag] = True
            elif val_lower in _FAULT_OK_VALUES:
                faults[tag] = False
            else:
                logger.debug("Valeur de défaut inconnue : %s=%r", tag, value)

    if not zones and not faults and not raw_fields:
        raise ProtexiomError("status.xml ne contient aucun champ exploitable.")

    return AlarmStatus(
        zones=zones,
        faults=faults,
        raw_fields=raw_fields,
        host=host,
        fetched_at=datetime.now(timezone.utc),
    )


def extract_card_coordinate(login_html: str) -> str | None:
    """Extrait la coordonnée demandée (ex: 'B3') depuis /fr/login.htm."""
    match = _CARD_COORD_RE.search(login_html)
    if match:
        return match.group(1).upper()
    return None


class ProtexiomClient:
    """Client HTTP asynchrone pour interroger la centrale Somfy Protexiom."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> ProtexiomClient:
        await self.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.config.request_timeout)
            self._session = aiohttp.ClientSession(timeout=timeout)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    def resolve_host(self) -> str:
        """Retourne l'IP configurée ou celle trouvée dans dnsmasq.leases."""
        if self.config.protexiom_host:
            return self.config.protexiom_host
        discovered = discover_host_from_leases(self.config.dhcp_leases_file)
        if discovered:
            return discovered
        raise ProtexiomError(
            "Aucune IP Protexiom configurée et aucun bail DHCP trouvé dans "
            f"{self.config.dhcp_leases_file}."
        )

    def _require_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            raise ProtexiomError("La session HTTP n'est pas initialisée.")
        return self._session

    async def fetch_status(self) -> AlarmStatus:
        """Interroge GET /status.xml et retourne un AlarmStatus."""
        session = self._require_session()
        host = self.resolve_host()
        url = f"{self.config.base_url(host)}/status.xml"
        try:
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise ProtexiomError(f"HTTP {resp.status} sur {url}")
                payload = await resp.read()
        except aiohttp.ClientError as exc:
            raise ProtexiomError(f"Impossible de joindre {url} : {exc}") from exc
        except TimeoutError as exc:
            raise ProtexiomError(f"Délai dépassé sur {url}") from exc
        return parse_status_xml(payload, host=host)

    async def probe(self) -> dict[str, object]:
        """Diagnostic non destructif : inspecte les principaux endpoints locaux."""
        session = self._require_session()
        host = self.resolve_host()
        base = self.config.base_url(host)
        endpoints = ["/status.xml", "/fr/login.htm", "/login.htm"]
        results: dict[str, object] = {"host": host, "base_url": base, "endpoints": {}}
        ep_map: dict[str, object] = {}

        for path in endpoints:
            url = f"{base}{path}"
            try:
                async with session.get(url) as resp:
                    body = await resp.read()
                    text = decode_protexiom_bytes(body)
                    entry: dict[str, object] = {
                        "status": resp.status,
                        "content_type": resp.headers.get("Content-Type", ""),
                        "length": len(body),
                        "preview": text[:400],
                    }
                    if path.endswith("login.htm") and resp.status == 200:
                        entry["card_coordinate_detected"] = extract_card_coordinate(text)
                    ep_map[path] = entry
            except Exception as exc:  # noqa: BLE001
                ep_map[path] = {"error": str(exc)}

        results["endpoints"] = ep_map
        return results

    async def login_and_fetch_elements(self) -> str | None:
        """Tente une session authentifiée pour récupérer /fr/u_listelmt.htm.

        Ferme systématiquement la session ensuite pour ne pas bloquer l'interface web
        de la centrale (sessions concurrentes très limitées sur Protexiom).
        """
        if not self.config.has_auth:
            return None

        session = self._require_session()
        host = self.resolve_host()
        base = self.config.base_url(host)
        cookie_jar = aiohttp.CookieJar(unsafe=True)
        timeout = aiohttp.ClientTimeout(total=self.config.request_timeout)

        async with aiohttp.ClientSession(timeout=timeout, cookie_jar=cookie_jar) as auth_session:
            try:
                async with auth_session.get(f"{base}/fr/login.htm") as resp:
                    if resp.status != 200:
                        logger.warning("login.htm HTTP %s", resp.status)
                        return None
                    login_html = decode_protexiom_bytes(await resp.read())

                coord = extract_card_coordinate(login_html)
                if not coord:
                    logger.warning("Coordonnée de carte introuvable dans /fr/login.htm")
                    return None
                card_code = self.config.protexiom_card.get(coord)
                if not card_code:
                    logger.warning("Code absent de la carte pour la coordonnée %s", coord)
                    return None

                form_data = {
                    "login": "u",
                    "password": self.config.protexiom_password or "",
                    "key": card_code,
                    "btn_login": "OK",
                }
                async with auth_session.post(f"{base}/fr/login.htm", data=form_data) as resp:
                    if resp.status != 200:
                        logger.warning("Échec POST login.htm : HTTP %s", resp.status)
                        return None

                async with auth_session.get(f"{base}/fr/u_listelmt.htm") as resp:
                    if resp.status != 200:
                        logger.warning("u_listelmt.htm HTTP %s", resp.status)
                        return None
                    return decode_protexiom_bytes(await resp.read())
            except Exception as exc:  # noqa: BLE001
                logger.warning("Erreur session authentifiée Protexiom : %s", exc)
                return None
            finally:
                try:
                    await auth_session.get(f"{base}/fr/logout.htm")
                except Exception:  # noqa: BLE001
                    pass
        # session unused here but kept for consistency if needed later
        _ = session
