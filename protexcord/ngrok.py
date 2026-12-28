"""Découverte et surveillance du tunnel ngrok pour le webhook Twilio WhatsApp."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp

from protexcord.config import Config

logger = logging.getLogger(__name__)


def build_webhook_url(public_url: str, webhook_path: str) -> str:
    """Assemble l'URL publique HTTPS complète du webhook Twilio."""
    base = public_url.strip().rstrip("/")
    path = webhook_path.strip() or "/webhooks/twilio/whatsapp"
    if not path.startswith("/"):
        path = f"/{path}"
    return f"{base}{path}"


def select_https_tunnel_url(tunnels: list[dict[str, Any]], target_port: int) -> str | None:
    """Sélectionne l'URL publique HTTPS du tunnel ngrok correspondant au port cible."""
    port_str = str(target_port)
    fallback_url: str | None = None

    for tunnel in tunnels:
        if not isinstance(tunnel, dict):
            continue
        public_url = str(tunnel.get("public_url", "")).strip()
        if not public_url.startswith("https://"):
            continue
        proto = str(tunnel.get("proto", "")).lower()
        if proto and proto != "https":
            continue

        cfg = tunnel.get("config")
        addr = str(cfg.get("addr", "")) if isinstance(cfg, dict) else ""
        if addr.endswith(f":{port_str}") or addr.strip() == port_str:
            return public_url.rstrip("/")

        if fallback_url is None:
            fallback_url = public_url.rstrip("/")

    return fallback_url


@dataclass(frozen=True, slots=True)
class WebhookChange:
    """Changement ou évènement nécessitant de communiquer l'URL webhook."""

    webhook_url: str
    reason: str
    previous_url: str | None = None


class NgrokStateStore:
    """Persiste la dernière URL webhook annoncée sur disque."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> str | None:
        try:
            if not self.path.is_file():
                return None
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                value = str(data.get("webhook_url", "")).strip()
                return value or None
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Impossible de lire l'état ngrok (%s) : %s", self.path, exc)
        return None

    def save(self, webhook_url: str) -> None:
        payload = {
            "webhook_url": webhook_url,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning("Impossible d'enregistrer l'état ngrok (%s) : %s", self.path, exc)


WebhookChangeCallback = Callable[[WebhookChange], Awaitable[bool]]


class NgrokMonitor:
    """Surveille le tunnel ngrok local et déclenche les alertes en cas de changement."""

    def __init__(
        self,
        config: Config,
        *,
        on_change: WebhookChangeCallback | None = None,
        retry_cooldown: float = 300.0,
    ) -> None:
        self.config = config
        self._on_change = on_change
        self._retry_cooldown = retry_cooldown
        self._store = NgrokStateStore(config.whatsapp_webhook_state_file)
        self._announced_url: str | None = self._store.load()
        self._current_url: str | None = None
        self._consecutive_failures = 0
        self._was_unavailable = False
        self._last_failed_notify_at: float | None = None
        self._pending_recovery_notice = False
        self._session: aiohttp.ClientSession | None = None

    @property
    def current_webhook_url(self) -> str | None:
        return self._current_url

    @property
    def announced_webhook_url(self) -> str | None:
        return self._announced_url

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=max(self.config.request_timeout, 5.0))
            self._session = aiohttp.ClientSession(timeout=timeout)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def fetch_webhook_url(self) -> str | None:
        """Retourne l'URL publique complète du webhook (statique ou via API ngrok)."""
        if self.config.whatsapp_webhook_public_url:
            return build_webhook_url(
                self.config.whatsapp_webhook_public_url,
                self.config.twilio_webhook_path,
            )

        if not self.config.ngrok_enabled:
            return None

        if self._session is None or self._session.closed:
            await self.start()
        assert self._session is not None

        url = f"{self.config.ngrok_api_url}/api/tunnels"
        async with self._session.get(url) as resp:
            if resp.status != 200:
                raise RuntimeError(f"API ngrok HTTP {resp.status}")
            payload = await resp.json()

        tunnels = payload.get("tunnels", []) if isinstance(payload, dict) else []
        if not isinstance(tunnels, list):
            return None
        public_url = select_https_tunnel_url(tunnels, self.config.twilio_webhook_port)
        if not public_url:
            return None
        return build_webhook_url(public_url, self.config.twilio_webhook_path)

    async def wait_for_url(self, timeout: float = 20.0, interval: float = 2.0) -> str | None:
        """Attend que l'URL ngrok soit disponible (utile juste après installation)."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                webhook_url = await self.fetch_webhook_url()
                if webhook_url:
                    self._current_url = webhook_url
                    return webhook_url
            except Exception as exc:
                logger.debug("En attente du tunnel ngrok : %s", exc)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            await asyncio.sleep(min(interval, remaining))

    def mark_announced(self, webhook_url: str) -> None:
        """Enregistre une URL webhook comme effectivement transmise à l'utilisateur."""
        self._announced_url = webhook_url
        self._current_url = webhook_url
        self._pending_recovery_notice = False
        self._last_failed_notify_at = None
        self._store.save(webhook_url)

    def _can_retry_notify(self) -> bool:
        if self._last_failed_notify_at is None:
            return True
        return (time.monotonic() - self._last_failed_notify_at) >= self._retry_cooldown

    async def check_once(self) -> WebhookChange | None:
        """Vérifie l'état du tunnel ngrok et notifie si l'URL est nouvelle ou rétablie."""
        try:
            webhook_url = await self.fetch_webhook_url()
        except Exception as exc:
            self._consecutive_failures += 1
            logger.warning(
                "Tunnel ngrok inaccessible (%d/%d) : %s",
                self._consecutive_failures,
                self.config.offline_threshold,
                exc,
            )
            if self._consecutive_failures >= self.config.offline_threshold:
                self._was_unavailable = True
            return None

        if not webhook_url:
            self._consecutive_failures += 1
            logger.warning(
                "Aucun tunnel HTTPS ngrok actif pour le port %d (%d/%d).",
                self.config.twilio_webhook_port,
                self._consecutive_failures,
                self.config.offline_threshold,
            )
            if self._consecutive_failures >= self.config.offline_threshold:
                self._was_unavailable = True
            return None

        self._current_url = webhook_url
        recovered = self._was_unavailable
        self._consecutive_failures = 0
        self._was_unavailable = False
        if recovered:
            self._pending_recovery_notice = True

        change: WebhookChange | None = None
        if self._announced_url is None:
            change = WebhookChange(
                webhook_url=webhook_url,
                reason="Configuration initiale du webhook",
            )
        elif webhook_url != self._announced_url:
            change = WebhookChange(
                webhook_url=webhook_url,
                reason="Changement d'URL ngrok détecté (redémarrage / reconnexion)",
                previous_url=self._announced_url,
            )
        elif self._pending_recovery_notice:
            change = WebhookChange(
                webhook_url=webhook_url,
                reason="Tunnel ngrok rétabli après indisponibilité",
                previous_url=self._announced_url,
            )

        if change is None:
            return None

        if self._on_change is not None and self._can_retry_notify():
            try:
                sent = await self._on_change(change)
            except Exception:
                logger.exception("Erreur lors de la notification de l'URL webhook.")
                sent = False
            if sent:
                self.mark_announced(webhook_url)
            else:
                self._last_failed_notify_at = time.monotonic()

        return change

    async def run(self, stop_event: asyncio.Event) -> None:
        """Boucle périodique de surveillance ngrok."""
        logger.info(
            "Démarrage de la surveillance ngrok (intervalle : %.0fs).",
            self.config.ngrok_check_interval,
        )
        while not stop_event.is_set():
            await self.check_once()
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=self.config.ngrok_check_interval,
                )
            except TimeoutError:
                pass
