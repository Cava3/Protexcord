"""Tests unitaires pour WhatsApp (Twilio), commandes partagées, MultiNotifier et ngrok."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from protexcord.commands import CommandContext, handle_command
from protexcord.config import Config
from protexcord.formatting import (
    format_event_text,
    format_status_text,
    format_webhook_notification,
    to_whatsapp_markdown,
)
from protexcord.ngrok import NgrokMonitor, NgrokStateStore, select_https_tunnel_url
from protexcord.notifiers.manager import MultiNotifier
from protexcord.notifiers.whatsapp import (
    TwilioWhatsAppNotifier,
    compute_twilio_signature,
    verify_twilio_signature,
)
from protexcord.state import AlarmEvent, AlarmStatus, Severity


def _make_whatsapp_config(tmp_path: Path, **overrides: object) -> Config:
    base: dict[str, object] = {
        "discord_enabled": False,
        "whatsapp_enabled": True,
        "twilio_account_sid": "ACtest123",
        "twilio_auth_token": "auth-secret",
        "twilio_whatsapp_from": "whatsapp:+14155238886",
        "whatsapp_recipients": ("whatsapp:+33612345678",),
        "twilio_validate_signature": True,
        "twilio_webhook_path": "/webhooks/twilio/whatsapp",
        "twilio_webhook_port": 8080,
        "ngrok_enabled": True,
        "offline_threshold": 2,
        "whatsapp_webhook_state_file": tmp_path / "ngrok_state.json",
    }
    base.update(overrides)
    return Config(**base)  # type: ignore[arg-type]


def test_formatting_helpers() -> None:
    assert to_whatsapp_markdown("La **Zone A** est **armée**.") == "La *Zone A* est *armée*."

    event = AlarmEvent(
        code="defaut3_nok",
        title="Alerte : Intrusion",
        description="Défaut sur **Intrusion**.",
        severity=Severity.CRITICAL,
        details="Capteur salon",
    )
    rendered = format_event_text(event)
    assert "🚨 *Alerte : Intrusion*" in rendered
    assert "*Intrusion*" in rendered
    assert "Capteur salon" in rendered

    status = AlarmStatus(
        zones={"zone0": True, "zone1": False},
        faults={"defaut0": False},
        host="192.168.50.10",
    )
    status_text = format_status_text(status, online=True, last_error=None)
    assert "Zone A : Armée" in status_text
    assert "192.168.50.10" in status_text

    webhook_text = format_webhook_notification(
        "https://abc.ngrok-free.app/webhooks/twilio/whatsapp",
        "Changement d'URL",
        previous_url="https://old.ngrok-free.app/webhooks/twilio/whatsapp",
    )
    assert "https://abc.ngrok-free.app/webhooks/twilio/whatsapp" in webhook_text
    assert "https://old.ngrok-free.app/webhooks/twilio/whatsapp" in webhook_text


def test_handle_command_shared() -> None:
    ctx = CommandContext(
        source="WhatsApp",
        webhook_url="https://abc.ngrok-free.app/webhooks/twilio/whatsapp",
        online=True,
    )
    assert handle_command("status", ctx, allow_without_prefix=True) is not None
    assert handle_command("!status", ctx, allow_without_prefix=False).kind == "status"  # type: ignore[union-attr]
    assert handle_command("status", ctx, allow_without_prefix=False) is None

    ping = handle_command("ping", ctx, allow_without_prefix=True)
    assert ping is not None and ping.text and "en ligne" in ping.text

    webhook = handle_command("!webhook", ctx, allow_without_prefix=True)
    assert webhook is not None and webhook.text and "ngrok-free.app" in webhook.text

    help_res = handle_command("help", ctx, allow_without_prefix=True)
    assert help_res is not None and help_res.text and "!webhook" in help_res.text

    assert handle_command("bonjour", ctx, allow_without_prefix=True) is None


def test_twilio_signature_verification() -> None:
    url = "https://demo.ngrok-free.app/webhooks/twilio/whatsapp"
    params = {"From": "whatsapp:+33612345678", "Body": "status"}
    sig = compute_twilio_signature("secret", url, params)
    assert verify_twilio_signature("secret", sig, [url], params) is True
    assert verify_twilio_signature("secret", "bad-sig", [url], params) is False
    assert verify_twilio_signature("wrong", sig, [url], params) is False


async def test_whatsapp_webhook_authorized_unauthorized_and_signature(tmp_path: Path) -> None:
    cfg = _make_whatsapp_config(tmp_path)
    status = AlarmStatus(zones={"zone0": True}, faults={"defaut0": False}, host="192.168.50.12")
    webhook_url = "https://demo.ngrok-free.app/webhooks/twilio/whatsapp"
    notifier = TwilioWhatsAppNotifier(
        config=cfg,
        get_snapshot=lambda: (status, True, None),
        get_webhook_url=lambda: webhook_url,
        start_server=False,
    )

    async with TestClient(TestServer(notifier.create_app())) as client:
        # 1. Invalid signature -> 403
        resp = await client.post(
            cfg.twilio_webhook_path,
            data={"From": "whatsapp:+33612345678", "Body": "status"},
            headers={"X-Twilio-Signature": "invalid"},
        )
        assert resp.status == 403

        # 2. Authorized sender + valid signature -> status in TwiML
        params = {"From": "whatsapp:+33612345678", "Body": "status"}
        sig = compute_twilio_signature(cfg.twilio_auth_token, webhook_url, params)
        resp = await client.post(
            cfg.twilio_webhook_path,
            data=params,
            headers={"X-Twilio-Signature": sig},
        )
        assert resp.status == 200
        body = await resp.text()
        assert "Zone A : Armée" in body
        assert "192.168.50.12" in body

        # 3. Unauthorized sender + valid signature -> empty TwiML (no leak)
        params_unauth = {"From": "whatsapp:+33600000000", "Body": "status"}
        sig_unauth = compute_twilio_signature(cfg.twilio_auth_token, webhook_url, params_unauth)
        resp = await client.post(
            cfg.twilio_webhook_path,
            data=params_unauth,
            headers={"X-Twilio-Signature": sig_unauth},
        )
        assert resp.status == 200
        body_unauth = await resp.text()
        assert "<Message>" not in body_unauth
        assert "<Response/>" in body_unauth

        # 4. Health check
        health = await client.get("/healthz")
        assert health.status == 200


async def test_whatsapp_send_falls_back_to_content_sid_on_63016(tmp_path: Path) -> None:
    cfg = _make_whatsapp_config(tmp_path, twilio_content_sid="HXtemplate123")
    notifier = TwilioWhatsAppNotifier(
        config=cfg,
        get_snapshot=lambda: (None, False, None),
        start_server=False,
    )

    mock_post = AsyncMock(
        side_effect=[
            (400, {"code": 63016, "message": "Outside allowed window"}),
            (201, {"sid": "SM123"}),
        ]
    )
    notifier._post_twilio = mock_post  # type: ignore[method-assign]

    ok = await notifier.send_text("Alerte test")
    assert ok is True
    assert mock_post.await_count == 2
    first_payload = mock_post.await_args_list[0].args[0]
    second_payload = mock_post.await_args_list[1].args[0]
    assert "Body" in first_payload
    assert second_payload["ContentSid"] == "HXtemplate123"
    assert "ContentVariables" in second_payload


async def test_multi_notifier_isolates_failures() -> None:
    failing = AsyncMock()
    failing.name = "discord"
    failing.send_event.side_effect = RuntimeError("Discord down")

    healthy = AsyncMock()
    healthy.name = "whatsapp"
    healthy.send_event.return_value = True

    manager = MultiNotifier([failing, healthy])
    event = AlarmEvent(
        code="test",
        title="Test",
        description="Desc",
        severity=Severity.INFO,
    )
    result = await manager.send_event(event)
    assert result is True
    healthy.send_event.assert_awaited_once_with(event)


def test_select_https_tunnel_url_prefers_matching_port() -> None:
    tunnels = [
        {
            "proto": "http",
            "public_url": "http://wrong.ngrok-free.app",
            "config": {"addr": "http://localhost:8080"},
        },
        {
            "proto": "https",
            "public_url": "https://other.ngrok-free.app",
            "config": {"addr": "http://localhost:9000"},
        },
        {
            "proto": "https",
            "public_url": "https://right.ngrok-free.app/",
            "config": {"addr": "http://127.0.0.1:8080"},
        },
    ]
    assert select_https_tunnel_url(tunnels, 8080) == "https://right.ngrok-free.app"


async def test_ngrok_monitor_announces_initial_change_and_recovery(tmp_path: Path) -> None:
    cfg = _make_whatsapp_config(tmp_path)
    events: list[tuple[str, str, str | None]] = []

    async def on_change(change) -> bool:  # type: ignore[no-untyped-def]
        events.append((change.webhook_url, change.reason, change.previous_url))
        return True

    monitor = NgrokMonitor(cfg, on_change=on_change)

    # 1. Initial URL
    url1 = "https://one.ngrok-free.app/webhooks/twilio/whatsapp"
    monitor.fetch_webhook_url = AsyncMock(return_value=url1)  # type: ignore[method-assign]
    await monitor.check_once()
    assert len(events) == 1
    assert events[0][0] == url1
    assert "initiale" in events[0][1].lower()
    assert NgrokStateStore(cfg.whatsapp_webhook_state_file).load() == url1

    # 2. Same URL -> no duplicate alert
    await monitor.check_once()
    assert len(events) == 1

    # 3. URL changed after reboot/restart -> new alert
    url2 = "https://two.ngrok-free.app/webhooks/twilio/whatsapp"
    monitor.fetch_webhook_url = AsyncMock(return_value=url2)  # type: ignore[method-assign]
    await monitor.check_once()
    assert len(events) == 2
    assert events[1][0] == url2
    assert events[1][2] == url1

    # 4. Tunnel goes down (>= offline_threshold) then recovers with same URL -> recovery notice
    monitor.fetch_webhook_url = AsyncMock(side_effect=RuntimeError("down"))  # type: ignore[method-assign]
    await monitor.check_once()
    await monitor.check_once()
    monitor.fetch_webhook_url = AsyncMock(return_value=url2)  # type: ignore[method-assign]
    await monitor.check_once()
    assert len(events) == 3
    assert "rétabli" in events[2][1].lower()


async def test_ngrok_monitor_does_not_persist_when_callback_fails(tmp_path: Path) -> None:
    cfg = _make_whatsapp_config(tmp_path)
    on_change = AsyncMock(return_value=False)
    monitor = NgrokMonitor(cfg, on_change=on_change, retry_cooldown=0.0)
    url = "https://retry.ngrok-free.app/webhooks/twilio/whatsapp"
    monitor.fetch_webhook_url = AsyncMock(return_value=url)  # type: ignore[method-assign]

    await monitor.check_once()
    assert monitor.announced_webhook_url is None
    assert NgrokStateStore(cfg.whatsapp_webhook_state_file).load() is None

    on_change.return_value = True
    await monitor.check_once()
    assert monitor.announced_webhook_url == url
    assert NgrokStateStore(cfg.whatsapp_webhook_state_file).load() == url
