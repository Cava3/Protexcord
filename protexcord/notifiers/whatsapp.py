"""Canal de notification et commandes WhatsApp via l'API Twilio et webhook HTTP."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
from collections.abc import Mapping, Sequence
from xml.sax.saxutils import escape as xml_escape

import aiohttp
from aiohttp import web

from protexcord.commands import CommandContext, handle_command
from protexcord.config import Config, ConfigError, normalize_whatsapp_address
from protexcord.formatting import (
    format_event_text,
    format_status_text,
    to_whatsapp_markdown,
    truncate_message,
)
from protexcord.notifications import NotificationPreferences
from protexcord.notifiers.base import (
    CommandActionCallback,
    SnapshotProvider,
    WebhookUrlProvider,
)
from protexcord.state import AlarmEvent, AlarmStatus

logger = logging.getLogger(__name__)

TWILIO_OUTSIDE_WINDOW_CODE = 63016


def compute_twilio_signature(
    auth_token: str,
    url: str,
    params: Mapping[str, str],
) -> str:
    """Calcule la signature HMAC-SHA1 attendue par Twilio (en-tête X-Twilio-Signature)."""
    payload = url + "".join(f"{key}{params[key]}" for key in sorted(params))
    digest = hmac.new(
        auth_token.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha1,
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def verify_twilio_signature(
    auth_token: str,
    signature: str,
    candidate_urls: Sequence[str],
    params: Mapping[str, str],
) -> bool:
    """Vérifie la signature Twilio contre une ou plusieurs URL candidates."""
    if not auth_token or not signature:
        return False
    for url in candidate_urls:
        if not url:
            continue
        expected = compute_twilio_signature(auth_token, url, params)
        if hmac.compare_digest(expected, signature):
            return True
    return False


def build_twiml_response(message: str | None = None) -> web.Response:
    """Construit une réponse TwiML XML échappée."""
    if message:
        safe_body = xml_escape(truncate_message(message, limit=1500))
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f"<Response><Message>{safe_body}</Message></Response>"
        )
    else:
        xml = '<?xml version="1.0" encoding="UTF-8"?><Response/>'
    return web.Response(text=xml, content_type="text/xml", charset="utf-8")


class TwilioWhatsAppNotifier:
    """Client Twilio WhatsApp (API REST sortante + webhook aiohttp entrant)."""

    name = "whatsapp"

    def __init__(
        self,
        config: Config,
        get_snapshot: SnapshotProvider,
        get_webhook_url: WebhookUrlProvider | None = None,
        notif_prefs: NotificationPreferences | None = None,
        action_handler: CommandActionCallback | None = None,
        *,
        start_server: bool = True,
    ) -> None:
        self.config = config
        self._get_snapshot = get_snapshot
        self._get_webhook_url = get_webhook_url
        self._notif_prefs = notif_prefs
        self._action_handler = action_handler
        self._start_server = start_server
        self._authorized_recipients = {addr.lower() for addr in config.whatsapp_recipients}
        self._session: aiohttp.ClientSession | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    @property
    def api_url(self) -> str:
        return (
            f"https://api.twilio.com/2010-04-01/Accounts/"
            f"{self.config.twilio_account_sid}/Messages.json"
        )

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=max(self.config.request_timeout, 10.0))
            auth = aiohttp.BasicAuth(
                self.config.twilio_account_sid,
                self.config.twilio_auth_token,
            )
            self._session = aiohttp.ClientSession(timeout=timeout, auth=auth)

        if self._start_server and self._runner is None:
            app = self.create_app()
            self._runner = web.AppRunner(app, access_log=None)
            await self._runner.setup()
            self._site = web.TCPSite(
                self._runner,
                host=self.config.twilio_webhook_host,
                port=self.config.twilio_webhook_port,
            )
            await self._site.start()
            logger.info(
                "Serveur webhook Twilio WhatsApp actif sur http://%s:%d%s",
                self.config.twilio_webhook_host,
                self.config.twilio_webhook_port,
                self.config.twilio_webhook_path,
            )

    def create_app(self) -> web.Application:
        """Crée l'application aiohttp exposant le webhook Twilio et /healthz."""
        app = web.Application()
        app.router.add_post(self.config.twilio_webhook_path, self.handle_webhook)
        app.router.add_get("/healthz", self._handle_health)
        return app

    async def close(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "channel": self.name})

    def _candidate_urls(self, request: web.Request) -> list[str]:
        candidates: list[str] = []
        known_url = self._get_webhook_url() if self._get_webhook_url is not None else None
        if known_url:
            candidates.append(known_url)
        if self.config.whatsapp_webhook_public_url:
            candidates.append(
                f"{self.config.whatsapp_webhook_public_url.rstrip('/')}"
                f"{self.config.twilio_webhook_path}"
            )

        proto = request.headers.get("X-Forwarded-Proto", request.scheme).split(",")[0].strip()
        host = (
            request.headers.get("X-Forwarded-Host", request.host).split(",")[0].strip()
        )
        reconstructed = f"{proto}://{host}{request.rel_url.path_qs}"
        candidates.append(reconstructed)

        deduped: list[str] = []
        for url in candidates:
            if url and url not in deduped:
                deduped.append(url)
        return deduped

    async def handle_webhook(self, request: web.Request) -> web.Response:
        """Traite une requête POST entrante provenant de Twilio."""
        post_data = await request.post()
        params = {str(key): str(val) for key, val in post_data.items()}

        if self.config.twilio_validate_signature:
            signature = request.headers.get("X-Twilio-Signature", "")
            if not verify_twilio_signature(
                self.config.twilio_auth_token,
                signature,
                self._candidate_urls(request),
                params,
            ):
                logger.warning("Requête webhook Twilio rejetée (signature invalide).")
                return web.Response(status=403, text="Invalid Twilio signature")

        raw_sender = params.get("From", "")
        try:
            sender = normalize_whatsapp_address(raw_sender, field_name="From").lower()
        except ConfigError:
            sender = raw_sender.strip().lower()

        if sender not in self._authorized_recipients:
            logger.warning("Commande WhatsApp ignorée (expéditeur non autorisé : %r).", raw_sender)
            return build_twiml_response()

        body = params.get("Body", "")
        status, online, last_error = self._get_snapshot()
        webhook_url = self._get_webhook_url() if self._get_webhook_url is not None else None
        ctx = CommandContext(
            source="WhatsApp",
            webhook_url=webhook_url,
            online=online,
            notif_prefs=self._notif_prefs,
            prefix="",
        )
        result = handle_command(body, ctx, allow_without_prefix=True)
        if result is None:
            return build_twiml_response()
        if result.kind == "status":
            return build_twiml_response(format_status_text(status, online, last_error))
        if result.kind == "text":
            return build_twiml_response(
                to_whatsapp_markdown(result.text) if result.text else None
            )
        if self._action_handler is not None:
            reply = await self._action_handler(result, ctx)
            return build_twiml_response(to_whatsapp_markdown(reply))
        if result.text:
            return build_twiml_response(to_whatsapp_markdown(result.text))
        return build_twiml_response("⚠️ Cette commande n'est pas disponible actuellement.")

    async def _post_twilio(self, data: dict[str, str]) -> tuple[int, dict[str, object] | str]:
        if self._session is None or self._session.closed:
            await self.start()
        assert self._session is not None
        async with self._session.post(self.api_url, data=data) as resp:
            raw_text = await resp.text()
            try:
                payload: dict[str, object] | str = json.loads(raw_text)
            except json.JSONDecodeError:
                payload = raw_text
            return resp.status, payload

    async def _send_to_recipient(self, recipient: str, body: str) -> bool:
        safe_body = truncate_message(body, limit=1500)
        data = {
            "From": self.config.twilio_whatsapp_from,
            "To": recipient,
            "Body": safe_body,
        }
        try:
            status_code, payload = await self._post_twilio(data)
        except aiohttp.ClientError as exc:
            logger.error("Échec réseau Twilio vers %s : %s", recipient, exc)
            return False

        if 200 <= status_code < 300:
            return True

        error_code = payload.get("code") if isinstance(payload, dict) else None
        error_message = payload.get("message") if isinstance(payload, dict) else str(payload)

        if error_code == TWILIO_OUTSIDE_WINDOW_CODE:
            if self.config.twilio_content_sid:
                logger.info(
                    "Fenêtre WhatsApp 24h fermée pour %s, nouvel essai via ContentSid %s.",
                    recipient,
                    self.config.twilio_content_sid,
                )
                return await self._send_template_to_recipient(recipient, safe_body)
            logger.warning(
                "Échec Twilio (%s) vers %s : hors fenêtre de 24h et aucun "
                "TWILIO_CONTENT_SID configuré. Envoyez un message au numéro Twilio "
                "ou configurez un template approuvé.",
                error_code,
                recipient,
            )
            return False

        logger.error(
            "Échec API Twilio (HTTP %d, code=%s) vers %s : %s",
            status_code,
            error_code,
            recipient,
            error_message,
        )
        return False

    async def _send_template_to_recipient(self, recipient: str, body: str) -> bool:
        assert self.config.twilio_content_sid is not None
        data = {
            "From": self.config.twilio_whatsapp_from,
            "To": recipient,
            "ContentSid": self.config.twilio_content_sid,
            "ContentVariables": json.dumps({"1": truncate_message(body, limit=900)}),
        }
        try:
            status_code, payload = await self._post_twilio(data)
        except aiohttp.ClientError as exc:
            logger.error("Échec réseau Twilio (template) vers %s : %s", recipient, exc)
            return False

        if 200 <= status_code < 300:
            return True

        logger.error(
            "Échec API Twilio template (HTTP %d) vers %s : %s",
            status_code,
            recipient,
            payload,
        )
        return False

    async def send_text(self, text: str) -> bool:
        if not self.config.whatsapp_recipients:
            logger.error("Aucun destinataire WhatsApp configuré.")
            return False
        any_ok = False
        for recipient in self.config.whatsapp_recipients:
            if await self._send_to_recipient(recipient, text):
                any_ok = True
        return any_ok

    async def send_event(self, event: AlarmEvent) -> bool:
        return await self.send_text(format_event_text(event))

    async def send_status(
        self,
        status: AlarmStatus | None,
        online: bool,
        last_error: str | None,
    ) -> bool:
        return await self.send_text(format_status_text(status, online, last_error))
