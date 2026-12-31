"""Client asynchrone pour l'interface web locale Somfy Protexiom."""

from __future__ import annotations

import asyncio
import html as html_lib
import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp

from protexcord.config import Config
from protexcord.state import AlarmStatus, ElementStatus

logger = logging.getLogger(__name__)

# Valeurs interprétées comme vraies/fausses dans status.xml
_ZONE_ON_VALUES = {"on", "1", "true", "active", "armed"}
_ZONE_OFF_VALUES = {"off", "0", "false", "inactive", "disarmed"}
_FAULT_OK_VALUES = {"ok", "0", "none", "false"}
_FAULT_NOK_VALUES = {
    "nok",
    "nok_int",  # intrusion
    "nok_dom",  # défaut domestique
    "ko",
    "1",
    "true",
    "fault",
    "alarm",
    "err",
    "error",
}

# Regex tolérantes pour repérer une coordonnée de carte (A1..F5) dans login.htm
_CARD_COORD_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Firmware Somfy 2013 (6 langues confirmées : fr, gb, nl, it, de, sp)
    re.compile(
        r"(?:code\s+d['’]authentification|authentication\s+code|"
        r"authenticiteitcode|codice\s+di\s+autenticazione|"
        r"authentifizierungscode|c[oó]digo\s+de\s+autenticaci[oó]n)"
        r"\s*(?:<[^>]+>\s*)*\b([A-F][1-5])\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:code|cl[eé]|key|carte|authentification)[^A-F0-9]{0,30}\b([A-F][1-5])\b",
        re.IGNORECASE,
    ),
    re.compile(
        r'id=["\']?key_txt["\']?[^>]*>[^A-F0-9]{0,30}\b([A-F][1-5])\b',
        re.IGNORECASE,
    ),
    re.compile(
        r"<(?:b|strong|span|label)[^>]*>\s*([A-F][1-5])\s*</(?:b|strong|span|label)>",
        re.IGNORECASE,
    ),
)

_LOGIN_ERROR_RE = re.compile(
    r"(?:erreur|incorrect|invalide|refus[eé]|mauvais\s+code|authentification\s+impossible|"
    r"session\s+en\s+cours|trop\s+de\s+sessions)",
    re.IGNORECASE,
)
_LOGIN_FORM_KEY_RE = re.compile(r'<input[^>]+name=["\']key["\']', re.IGNORECASE)
_BUTTON_NAME_RE = re.compile(r'name=["\'](btn_zone_(?:on|off)_[A-C]+)["\']', re.IGNORECASE)

_INPUT_TAG_RE = re.compile(r"<input\b([^>]*)>", re.IGNORECASE)
_ATTR_RE = re.compile(r"""([a-zA-Z0-9_:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>/]+))""")

# Extraction des tableaux JS de u_plistelmt.htm / u_listelmt.htm
_JS_ELEMENT_NAMES = (
    "elt_id|elt_code|elt_name|elt_pile|elt_onde|elt_porte|elt_maison|elt_as|elt_zone"
)
_JS_ARRAY_START_RE = re.compile(
    rf"(?:var\s+)?({_JS_ELEMENT_NAMES})\s*=\s*(?:new\s+Array\s*\(|(\[))",
    re.IGNORECASE,
)
_JS_INDEXED_RE = re.compile(
    rf"(?:var\s+)?({_JS_ELEMENT_NAMES})\s*\[\s*(\d+)\s*\]\s*=\s*(['\"])((?:\\.|(?!\3).)*)\3",
    re.IGNORECASE,
)
_JS_QUOTED_STRING_RE = re.compile(r"""(['"])((?:\\.|(?!\1).)*)\1""")
_TAG_STRIP_RE = re.compile(r"<[^>]+>")

_LOGIN_PATHS: tuple[str, ...] = ("/fr/login.htm", "/login.htm")
_LOGOUT_PATHS: tuple[str, ...] = ("/logout.htm", "/fr/logout.htm")
_ELEMENTS_PATHS: tuple[str, ...] = ("/fr/u_plistelmt.htm", "/fr/u_listelmt.htm")
_PILOTAGE_PATHS: tuple[str, ...] = ("/fr/u_pilotage.htm", "/fr/mu_pilotage.htm")


class ProtexiomError(RuntimeError):
    """Erreur de communication, d'authentification ou de parsing avec la centrale."""


class PartialZoneCommandError(ProtexiomError):
    """Levée lorsqu'une commande multi-zones n'a été appliquée que partiellement."""

    def __init__(
        self,
        message: str,
        *,
        applied_zones: tuple[str, ...],
        failed_zones: tuple[str, ...],
    ) -> None:
        super().__init__(message)
        self.applied_zones = applied_zones
        self.failed_zones = failed_zones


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
    cleaned = re.sub(r"<\?xml[^>]*\?>", "", text, count=1).strip()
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

    if not zones and not faults:
        raise ProtexiomError(
            "status.xml ne contient aucune valeur de zone ou de défaut exploitable "
            "(réponse vide ou session requise)."
        )

    return AlarmStatus(
        zones=zones,
        faults=faults,
        raw_fields=raw_fields,
        host=host,
        fetched_at=datetime.now(timezone.utc),
    )


def extract_card_coordinate(login_html: str) -> str | None:
    """Extrait la coordonnée demandée (ex: 'B3') depuis /fr/login.htm."""
    for pattern in _CARD_COORD_PATTERNS:
        match = pattern.search(login_html)
        if match:
            return match.group(1).upper()
    return None


def _is_login_failed(response_html: str) -> bool:
    """Détecte un échec probable de connexion après POST /fr/login.htm."""
    if _LOGIN_ERROR_RE.search(response_html):
        return True
    # Si la page retournée affiche toujours le formulaire avec un champ 'key',
    # la session n'a pas été ouverte.
    if _LOGIN_FORM_KEY_RE.search(response_html) and "logout" not in response_html.lower():
        return True
    return False


def _clean_text(raw: str) -> str:
    unescaped = html_lib.unescape(_TAG_STRIP_RE.sub(" ", raw))
    return re.sub(r"\s+", " ", unescaped).strip()


def _extract_input_values(html: str) -> dict[str, str]:
    """Extrait les attributs ``name -> value`` des balises ``<input>`` HTML."""
    values: dict[str, str] = {}
    for match in _INPUT_TAG_RE.finditer(html):
        attrs = {
            m.group(1).lower(): (
                m.group(2)
                if m.group(2) is not None
                else (m.group(3) if m.group(3) is not None else (m.group(4) or ""))
            )
            for m in _ATTR_RE.finditer(match.group(1))
        }
        name = attrs.get("name", "").strip()
        if name:
            values[name.lower()] = html_lib.unescape(attrs.get("value", ""))
    return values


def _read_js_delimited_body(text: str, start: int, closer: str) -> str:
    """Lit un tableau JS jusqu'au délimiteur fermant en ignorant les chaînes quotées."""
    quote: str | None = None
    escaped = False
    for pos in range(start, len(text)):
        ch = text[pos]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in {"'", '"'}:
            quote = ch
        elif ch == closer:
            return text[start:pos]
    return ""


def _parse_elements_js(html: str) -> list[ElementStatus]:
    """Parse les tableaux JS de u_plistelmt.htm / u_listelmt.htm (littéraux [...] ou Array)."""
    indexed: dict[int, dict[str, str]] = {}

    for match in _JS_INDEXED_RE.finditer(html):
        field_name = match.group(1).lower()
        idx = int(match.group(2))
        indexed.setdefault(idx, {})[field_name] = _clean_text(match.group(4))

    for match in _JS_ARRAY_START_RE.finditer(html):
        field_name = match.group(1).lower()
        closer = "]" if match.group(2) == "[" else ")"
        body = _read_js_delimited_body(html, match.end(), closer)
        if not body:
            continue
        for idx, qm in enumerate(_JS_QUOTED_STRING_RE.finditer(body)):
            indexed.setdefault(idx, {})[field_name] = _clean_text(qm.group(2))

    elements: list[ElementStatus] = []
    for idx in sorted(indexed):
        entry = indexed[idx]
        name = entry.get("elt_name", "").strip()
        zone = entry.get("elt_zone", "").strip()
        raw_code = entry.get("elt_code", "").strip() or entry.get("elt_id", "").strip()
        if not name:
            # Certains périphériques SYS en défaut n'ont pas de nom dans le firmware 2013.
            if zone and raw_code:
                name = f"Élément {zone} ({raw_code})"
            elif raw_code:
                name = f"Élément {raw_code}"
            else:
                continue

        pile = entry.get("elt_pile", "").lower()
        onde = entry.get("elt_onde", "").lower()
        porte = entry.get("elt_porte", "").lower()
        maison = entry.get("elt_maison", "").lower()
        box = entry.get("elt_as", "").lower()
        elements.append(
            ElementStatus(
                name=name,
                battery_low=("battnok" in pile or "ko" in pile or "faible" in pile),
                radio_fault=("comnok" in onde or "ondenok" in onde or "ko" in onde),
                door_open=("doornok" in porte or "portenok" in porte or "ouvert" in porte),
                tamper_or_alarm=(
                    "housenok" in maison
                    or "maisonnok" in maison
                    or "nok" in maison
                    or "alarme" in maison
                ),
                element_id=raw_code or f"elt_{idx}",
                box_fault=("boxnok" in box or "nok" in box),
            )
        )
    return elements


class _ElementTableParser(HTMLParser):
    """Fallback HTMLParser pour extraire les capteurs depuis des lignes <tr>."""

    def __init__(self) -> None:
        super().__init__()
        self._in_row = False
        self._in_cell = False
        self._current_cell_text: list[str] = []
        self._current_cell_classes: list[str] = []
        self._current_row_cells: list[str] = []
        self._current_row_classes: list[str] = []
        self._current_row_id: str | None = None
        self.rows: list[tuple[list[str], str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        tag_l = tag.lower()
        if tag_l == "tr":
            self._in_row = True
            self._current_row_cells = []
            self._current_row_classes = [attr_map.get("class", "")]
            self._current_row_id = (
                attr_map.get("id", "").strip() or attr_map.get("data-id", "").strip() or None
            )
        elif self._in_row and tag_l in {"td", "th"}:
            self._in_cell = True
            self._current_cell_text = []
            self._current_cell_classes = [attr_map.get("class", "")]
            if self._current_row_id is None:
                self._current_row_id = attr_map.get("data-id", "").strip() or None
        elif self._in_row:
            cls = attr_map.get("class", "")
            if cls:
                self._current_row_classes.append(cls)

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._current_cell_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in {"td", "th"} and self._in_cell:
            text = _clean_text(" ".join(self._current_cell_text))
            self._current_row_cells.append(text)
            self._current_row_classes.extend(self._current_cell_classes)
            self._in_cell = False
        elif tag_l == "tr" and self._in_row:
            if any(self._current_row_cells):
                self.rows.append(
                    (
                        self._current_row_cells,
                        " ".join(self._current_row_classes).lower(),
                        self._current_row_id,
                    )
                )
            self._in_row = False


def _parse_elements_table(html: str) -> list[ElementStatus]:
    parser = _ElementTableParser()
    parser.feed(html)
    elements: list[ElementStatus] = []
    status_tokens = (
        "itembatt",
        "itemcom",
        "itemdoor",
        "itemhouse",
        "battnok",
        "comnok",
        "doornok",
        "housenok",
    )
    for row_idx, (cells, classes, row_id) in enumerate(parser.rows):
        has_status_marker = any(token in classes for token in status_tokens)
        row_text = " ".join(cells).lower()
        if not has_status_marker and not any(
            kw in row_text for kw in ("pile faible", "autoprotection", "ouvert")
        ):
            continue
        name = next((c for c in cells if c), "")
        if not name or len(name) > 80:
            continue
        elements.append(
            ElementStatus(
                name=name,
                battery_low=("battnok" in classes or "pile faible" in row_text),
                radio_fault=("comnok" in classes or "défaut radio" in row_text),
                door_open=("doornok" in classes or "ouvert" in row_text),
                tamper_or_alarm=("housenok" in classes or "autoprotection" in row_text),
                element_id=row_id or f"row_{row_idx}",
            )
        )
    return elements


def parse_elements_html(html: str) -> list[ElementStatus]:
    """Parse la liste des capteurs retournée par u_plistelmt.htm / u_listelmt.htm."""
    js_elements = _parse_elements_js(html)
    if js_elements:
        return js_elements
    return _parse_elements_table(html)


def _normalize_zones(zones: Sequence[str]) -> tuple[str, ...]:
    cleaned: list[str] = []
    for raw in zones:
        letter = raw.strip().upper()
        if letter not in {"A", "B", "C"}:
            raise ProtexiomError(f"Zone invalide : {raw!r} (attendu : A, B ou C).")
        if letter not in cleaned:
            cleaned.append(letter)
    if not cleaned:
        raise ProtexiomError("Aucune zone spécifiée.")
    return tuple(sorted(cleaned))


def _resolve_zone_buttons(zones: tuple[str, ...], *, arm: bool, page_html: str) -> list[str]:
    """Détermine le ou les noms de boutons HTML à soumettre sur u_pilotage.htm."""
    action = "on" if arm else "off"
    combined = f"btn_zone_{action}_{''.join(zones)}"
    available = {m.group(1).lower() for m in _BUTTON_NAME_RE.finditer(page_html)}
    if not available:
        # Firmware non encore sondé : envoie le bouton combiné standard (ex. btn_zone_on_ABC)
        return [combined]
    if combined.lower() in available:
        return [combined]
    individual = [
        f"btn_zone_{action}_{z}"
        for z in zones
        if f"btn_zone_{action}_{z}".lower() in available
    ]
    if individual:
        return individual
    if not arm and zones != ("A", "B", "C"):
        raise ProtexiomError(
            f"Désarmement partiel ({', '.join(zones)}) non supporté par ce firmware "
            "(seul btn_zone_off_ABC est disponible)."
        )
    return [combined]


class ProtexiomClient:
    """Client HTTP asynchrone pour interroger et piloter la centrale Somfy Protexiom."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._session: aiohttp.ClientSession | None = None
        self._auth_lock = asyncio.Lock()

    async def __aenter__(self) -> ProtexiomClient:
        await self.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.config.request_timeout)
            # La centrale est sur le réseau local : les certificats auto-signés sont autorisés.
            connector = aiohttp.TCPConnector(ssl=False)
            self._session = aiohttp.ClientSession(timeout=timeout, connector=connector)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    def resolve_host(self) -> str:
        """Retourne l'IP/hôte configuré ou celui trouvé dans dnsmasq.leases (mode direct)."""
        if self.config.protexiom_host:
            return self.config.protexiom_host
        if self.config.protexiom_connection_mode == "network":
            raise ProtexiomError(
                "Aucune adresse Protexiom configurée en mode réseau existant "
                "(renseignez PROTEXIOM_HOST ou lancez protexcord --discover)."
            )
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

    async def _get_status_raw(
        self, session: aiohttp.ClientSession, base: str, host: str
    ) -> tuple[AlarmStatus | None, bool]:
        """Tente GET /status.xml ; retourne ``(status, auth_required)``."""
        url = f"{base}/status.xml"
        async with session.get(
            url, headers={"Cache-Control": "no-cache"}, allow_redirects=False
        ) as resp:
            if resp.status in (301, 302, 303):
                loc = resp.headers.get("Location", "").lower()
                if "default.htm" in loc or "login.htm" in loc:
                    return None, True
                raise ProtexiomError(
                    f"Redirection inattendue HTTP {resp.status} sur {url} -> {loc!r}"
                )
            if resp.status != 200:
                raise ProtexiomError(f"HTTP {resp.status} sur {url}")
            payload = await resp.read()
        return parse_status_xml(payload, host=host), False

    async def fetch_status(self) -> AlarmStatus:
        """Interroge /status.xml (direct si ouvert, sinon via session sid)."""
        session = self._require_session()
        host = self.resolve_host()
        base = self.config.base_url(host)
        try:
            status, auth_required = await self._get_status_raw(session, base, host)
        except aiohttp.ClientError as exc:
            raise ProtexiomError(f"Impossible de joindre {base}/status.xml : {exc}") from exc
        except TimeoutError as exc:
            raise ProtexiomError(f"Délai dépassé sur {base}/status.xml") from exc

        if not auth_required and status is not None:
            return status

        async with self._authenticated_session() as (auth_session, auth_base):
            status, still_auth = await self._get_status_raw(auth_session, auth_base, host)
            if still_auth or status is None:
                raise ProtexiomError("Accès à /status.xml refusé même après authentification.")
            return status

    async def fetch_status_and_elements(self) -> tuple[AlarmStatus, list[ElementStatus]]:
        """Lit ``/status.xml`` et la liste des capteurs en une seule session ``sid``."""
        host = self.resolve_host()
        async with self._authenticated_session() as (auth_session, auth_base):
            status, still_auth = await self._get_status_raw(auth_session, auth_base, host)
            if still_auth or status is None:
                raise ProtexiomError("Accès à /status.xml refusé même après authentification.")
            _, html_body = await self._first_ok_get(auth_session, auth_base, _ELEMENTS_PATHS)
        return status, parse_elements_html(html_body)

    async def probe(self) -> dict[str, object]:
        """Diagnostic non destructif : inspecte les principaux endpoints locaux."""
        session = self._require_session()
        host = self.resolve_host()
        base = self.config.base_url(host)
        endpoints = [
            "/status.xml",
            "/default.htm",
            "/fr/login.htm",
            "/login.htm",
            "/fr/u_plistelmt.htm",
            "/fr/u_listelmt.htm",
            "/fr/u_pilotage.htm",
        ]
        results: dict[str, object] = {"host": host, "base_url": base, "endpoints": {}}
        ep_map: dict[str, object] = {}

        for path in endpoints:
            url = f"{base}{path}"
            try:
                async with session.get(url, allow_redirects=False) as resp:
                    body = await resp.read()
                    text = decode_protexiom_bytes(body)
                    entry: dict[str, object] = {
                        "status": resp.status,
                        "location": resp.headers.get("Location"),
                        "content_type": resp.headers.get("Content-Type", ""),
                        "content_encoding": resp.headers.get("Content-Encoding", ""),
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

    async def _first_ok_get(
        self,
        session: aiohttp.ClientSession,
        base: str,
        paths: tuple[str, ...],
    ) -> tuple[str, str]:
        """Essaie plusieurs chemins et retourne (path, body_text) pour le premier HTTP 200."""
        last_error: str = ""
        for path in paths:
            url = f"{base}{path}"
            async with session.get(url) as resp:
                if resp.status == 200:
                    return path, decode_protexiom_bytes(await resp.read())
                last_error = f"HTTP {resp.status} sur {path}"
        raise ProtexiomError(f"Endpoint introuvable ({', '.join(paths)}) : {last_error}")

    @asynccontextmanager
    async def _authenticated_session(
        self,
    ) -> AsyncIterator[tuple[aiohttp.ClientSession, str]]:
        """Ouvre une session authentifiée via la carte matricielle et la ferme toujours.

        Les centrales Somfy Protexiom limitent fortement les sessions concurrentes :
        un verrou asyncio sérialise donc tous les accès authentifiés.
        """
        if not self.config.has_auth:
            raise ProtexiomError(
                "Authentification Protexiom non configurée (mot de passe et carte requis)."
            )

        host = self.resolve_host()
        base = self.config.base_url(host)
        cookie_jar = aiohttp.CookieJar(unsafe=True)
        timeout = aiohttp.ClientTimeout(total=self.config.request_timeout)
        connector = aiohttp.TCPConnector(ssl=False)

        async with (
            self._auth_lock,
            aiohttp.ClientSession(
                timeout=timeout, cookie_jar=cookie_jar, connector=connector
            ) as auth_session,
        ):
            try:
                login_path, login_html = await self._first_ok_get(
                    auth_session, base, _LOGIN_PATHS
                )
                coord = extract_card_coordinate(login_html)
                if not coord:
                    raise ProtexiomError(
                        f"Coordonnée de carte introuvable dans {login_path}."
                    )
                card_code = self.config.protexiom_card.get(coord)
                if not card_code:
                    raise ProtexiomError(
                        f"Code manquant dans la carte d'accès pour la coordonnée {coord}."
                    )

                login_inputs = _extract_input_values(login_html)
                form_data = {
                    "login": "u",
                    "password": self.config.protexiom_password or "",
                    "key": card_code,
                    "btn_login": login_inputs.get("btn_login") or "Connexion",
                }
                login_url = f"{base}{login_path}"
                post_headers = {"Referer": login_url, "Origin": base}
                async with auth_session.post(
                    login_url,
                    data=form_data,
                    headers=post_headers,
                    allow_redirects=False,
                ) as resp:
                    if resp.status in (301, 302, 303):
                        location = resp.headers.get("Location", "")
                        if "error.htm" in location.lower() or not location:
                            raise ProtexiomError(
                                "Authentification refusée par la centrale "
                                "(redirection vers error.htm)."
                            )
                        target = urljoin(login_url, location)
                        if urlsplit(target).netloc != urlsplit(base).netloc:
                            raise ProtexiomError(
                                f"Redirection hors hôte inattendue : {location!r}"
                            )
                        async with auth_session.get(
                            target,
                            headers={"Referer": login_url, "Cache-Control": "no-cache"},
                            allow_redirects=False,
                        ) as welcome_resp:
                            if welcome_resp.status != 200:
                                raise ProtexiomError(
                                    f"Échec ouverture session ({target}) : "
                                    f"HTTP {welcome_resp.status}."
                                )
                            welcome_html = decode_protexiom_bytes(await welcome_resp.read())
                        if _is_login_failed(welcome_html):
                            raise ProtexiomError(
                                "Authentification refusée par la centrale."
                            )
                        if sum(1 for _ in cookie_jar) == 0:
                            raise ProtexiomError(
                                "Aucun cookie de session (sid) reçu après redirection."
                            )
                    elif resp.status == 200:
                        post_html = decode_protexiom_bytes(await resp.read())
                        if _is_login_failed(post_html):
                            raise ProtexiomError(
                                "Authentification refusée par la centrale "
                                "(vérifiez le mot de passe et la carte d'accès)."
                            )
                    else:
                        raise ProtexiomError(
                            f"Échec de connexion ({login_path}) : HTTP {resp.status}."
                        )

                yield auth_session, base
            except aiohttp.ClientError as exc:
                raise ProtexiomError(f"Erreur réseau pendant la session Protexiom : {exc}") from exc
            except TimeoutError as exc:
                raise ProtexiomError("Délai dépassé pendant la session Protexiom.") from exc
            finally:
                for logout_path in _LOGOUT_PATHS:
                    try:
                        async with auth_session.get(
                            f"{base}{logout_path}", allow_redirects=False
                        ) as resp:
                            if resp.status in (200, 301, 302, 303):
                                break
                    except Exception:  # noqa: BLE001
                        continue

    async def login_and_fetch_elements(self) -> str | None:
        """Récupère le HTML brut de la liste des capteurs via session authentifiée."""
        try:
            async with self._authenticated_session() as (auth_session, base):
                _, html_body = await self._first_ok_get(auth_session, base, _ELEMENTS_PATHS)
                return html_body
        except ProtexiomError as exc:
            logger.warning("Échec récupération des éléments Protexiom : %s", exc)
            return None

    async def fetch_elements(self) -> list[ElementStatus]:
        """Récupère et parse la liste détaillée des capteurs (piles, radio, ouvertures)."""
        async with self._authenticated_session() as (auth_session, base):
            _, html_body = await self._first_ok_get(auth_session, base, _ELEMENTS_PATHS)
        return parse_elements_html(html_body)

    async def set_zones(self, zones: Sequence[str], *, arm: bool) -> tuple[str, ...]:
        """Arme ou désarme les zones indiquées via u_pilotage.htm."""
        normalized = _normalize_zones(zones)
        applied_zones: list[str] = []
        async with self._authenticated_session() as (auth_session, base):
            pilotage_path, page_html = await self._first_ok_get(
                auth_session, base, _PILOTAGE_PATHS
            )
            buttons = _resolve_zone_buttons(normalized, arm=arm, page_html=page_html)
            input_values = _extract_input_values(page_html)
            pilotage_url = f"{base}{pilotage_path}"
            post_headers = {"Referer": pilotage_url, "Origin": base}
            for button in buttons:
                btn_suffix = button.rsplit("_", 1)[-1].upper()
                btn_zones = tuple(ch for ch in btn_suffix if ch in {"A", "B", "C"}) or normalized
                payload = {
                    "hidden": input_values.get("hidden") or "hidden",
                    button: input_values.get(button.lower()) or "1",
                }
                try:
                    async with auth_session.post(
                        pilotage_url,
                        data=payload,
                        headers=post_headers,
                        allow_redirects=False,
                    ) as resp:
                        if resp.status in (301, 302, 303):
                            loc = resp.headers.get("Location", "").lower()
                            if any(tok in loc for tok in ("login.htm", "error.htm", "default.htm")):
                                raise ProtexiomError(
                                    "Session expirée ou refusée lors de l'envoi de la commande d'alarme."
                                )
                        elif resp.status == 200:
                            body = decode_protexiom_bytes(await resp.read())
                            if _is_login_failed(body):
                                raise ProtexiomError(
                                    "Session expirée ou refusée lors de l'envoi de la commande d'alarme."
                                )
                        else:
                            raise ProtexiomError(
                                f"Échec commande {button} sur {pilotage_path} : HTTP {resp.status}."
                            )
                except ProtexiomError as exc:
                    if applied_zones:
                        applied_tuple = tuple(sorted(set(applied_zones)))
                        failed_tuple = tuple(z for z in normalized if z not in applied_tuple)
                        raise PartialZoneCommandError(
                            f"Application partielle : zones {', '.join(applied_tuple)} traitées, "
                            f"échec sur {', '.join(failed_tuple)} ({exc}).",
                            applied_zones=applied_tuple,
                            failed_zones=failed_tuple,
                        ) from exc
                    raise
                applied_zones.extend(btn_zones)
        return normalized

    async def arm_zones(self, zones: Sequence[str] = ("A", "B", "C")) -> tuple[str, ...]:
        """Arme les zones demandées (par défaut : A, B et C)."""
        return await self.set_zones(zones, arm=True)

    async def disarm_zones(self, zones: Sequence[str] = ("A", "B", "C")) -> tuple[str, ...]:
        """Désarme les zones demandées (par défaut : A, B et C)."""
        return await self.set_zones(zones, arm=False)
