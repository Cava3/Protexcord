"""Tests unitaires pour protexcord.discovery."""

from __future__ import annotations

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from protexcord.config import Config
from protexcord.discovery import (
    DiscoveredAlarm,
    candidate_ips_from_interfaces,
    discover_alarms,
    is_protexiom_status_payload,
    match_somfy_oui,
    parse_arp_table,
)
from protexcord.protexiom import ProtexiomClient, ProtexiomError

VALID_PROTEXIOM_XML = """<?xml version="1.0" encoding="iso-8859-15"?>
<response>
  <zone0>on</zone0>
  <zone1>off</zone1>
  <zone2>off</zone2>
  <defaut0>ok</defaut0>
  <defaut1>ok</defaut1>
  <defaut2>nok</defaut2>
</response>
""".encode("iso-8859-15")


def test_match_somfy_oui() -> None:
    assert match_somfy_oui("4C:C2:06:11:22:33") == "Somfy"
    assert match_somfy_oui("40-d8-55-14-dd-01") == "Somfy SAS"
    assert match_somfy_oui("00:76:b1:aa:bb:cc") == "Somfy-Protect / Myfox"
    assert match_somfy_oui("aa:bb:cc:dd:ee:ff") is None
    assert match_somfy_oui(None) is None
    assert match_somfy_oui("invalid") is None


def test_parse_arp_table_ip_neigh_and_proc_arp() -> None:
    neigh_output = (
        "192.168.1.1 dev wlan0 lladdr 11:22:33:44:55:66 REACHABLE\n"
        "192.168.1.42 dev wlan0 lladdr 4c:c2:06:aa:bb:cc STALE\n"
        "192.168.1.99 dev wlan0 FAILED\n"
        "192.168.1.100 dev wlan0 INCOMPLETE\n"
    )
    entries = parse_arp_table(neigh_output)
    assert entries == [
        ("192.168.1.1", "11:22:33:44:55:66"),
        ("192.168.1.42", "4c:c2:06:aa:bb:cc"),
    ]

    proc_arp = (
        "IP address       HW type     Flags       HW address            Mask     Device\n"
        "192.168.1.1      0x1         0x2         11:22:33:44:55:66     *        eth0\n"
        "192.168.1.50     0x1         0x0         00:00:00:00:00:00     *        eth0\n"
        "192.168.1.60     0x1         0x2         4C:C2:06:00:11:22     *        eth0\n"
    )
    proc_entries = parse_arp_table(proc_arp)
    assert proc_entries == [
        ("192.168.1.1", "11:22:33:44:55:66"),
        ("192.168.1.60", "4c:c2:06:00:11:22"),
    ]


def test_candidate_ips_from_interfaces() -> None:
    ips_24 = candidate_ips_from_interfaces([("wlan0", "192.168.1.25/24")])
    assert len(ips_24) == 253
    assert "192.168.1.25" not in ips_24
    assert "192.168.1.0" not in ips_24
    assert "192.168.1.255" not in ips_24
    assert "192.168.1.1" in ips_24
    assert "192.168.1.254" in ips_24

    # Un /16 est limité au /24 de l'interface
    ips_16 = candidate_ips_from_interfaces([("eth0", "10.20.30.5/16")])
    assert len(ips_16) == 253
    assert "10.20.30.1" in ips_16
    assert "10.20.30.5" not in ips_16
    assert "10.20.31.1" not in ips_16

    # Loopback et link-local ignorés
    assert candidate_ips_from_interfaces([("lo", "127.0.0.1/8"), ("eth0", "169.254.1.2/16")]) == []


def test_is_protexiom_status_payload() -> None:
    status = is_protexiom_status_payload(VALID_PROTEXIOM_XML)
    assert status is not None
    assert status.active_zones == ["Zone A"]
    assert status.faults["defaut2"] is True

    # XML valide mais sans balises zone/defaut Somfy
    assert is_protexiom_status_payload("<printer><status>ready</status></printer>") is None
    assert is_protexiom_status_payload("<html><body>Hello</body></html>") is None
    assert is_protexiom_status_payload(b"") is None


def test_discovered_alarm_url_and_dict() -> None:
    alarm = DiscoveredAlarm(
        host="192.168.1.42",
        port=80,
        use_https=False,
        source="mac",
        mac="4c:c2:06:aa:bb:cc",
        vendor="Somfy",
        active_zones=("Zone A",),
    )
    assert alarm.url == "http://192.168.1.42"
    assert alarm.to_dict()["url"] == "http://192.168.1.42"
    assert alarm.to_dict()["vendor"] == "Somfy"

    https_alarm = DiscoveredAlarm(host="protexiom.local", port=8443, use_https=True)
    assert https_alarm.url == "https://protexiom.local:8443"


async def test_discover_alarms_finds_protexiom_and_rejects_other_xml() -> None:
    async def status_ok(_request: web.Request) -> web.Response:
        return web.Response(body=VALID_PROTEXIOM_XML, content_type="text/xml")

    async def status_other(_request: web.Request) -> web.Response:
        return web.Response(text="<device><state>ok</state></device>", content_type="text/xml")

    protexiom_app = web.Application()
    protexiom_app.router.add_get("/status.xml", status_ok)

    other_app = web.Application()
    other_app.router.add_get("/status.xml", status_other)

    async with TestServer(protexiom_app) as alarm_srv, TestServer(other_app) as other_srv:
        # Test via ARP avec MAC Somfy (phase rapide)
        found_mac = await discover_alarms(
            port=alarm_srv.port,
            timeout=1.0,
            hostnames=(),
            interfaces=(),
            arp_neighbors=[(alarm_srv.host, "4c:c2:06:11:22:33")],
        )
        assert len(found_mac) == 1
        assert found_mac[0].host == alarm_srv.host
        assert found_mac[0].source == "mac"
        assert found_mac[0].vendor == "Somfy"
        assert found_mac[0].active_zones == ("Zone A",)

        # Test qu'un autre serveur XML est bien ignoré
        found_other = await discover_alarms(
            port=other_srv.port,
            timeout=1.0,
            hostnames=(),
            interfaces=(),
            arp_neighbors=[(other_srv.host, "aa:bb:cc:dd:ee:ff")],
        )
        assert found_other == []

        # Test phase 2 (ARP sans MAC Somfy)
        found_arp = await discover_alarms(
            port=alarm_srv.port,
            timeout=1.0,
            hostnames=(),
            interfaces=(),
            arp_neighbors=[(alarm_srv.host, "aa:bb:cc:dd:ee:ff")],
        )
        assert len(found_arp) == 1
        assert found_arp[0].source == "arp"
        assert found_arp[0].vendor is None


def test_resolve_host_network_mode_error_message() -> None:
    cfg = Config(protexiom_connection_mode="network", protexiom_host=None)
    client = ProtexiomClient(cfg)
    with pytest.raises(ProtexiomError, match="réseau existant"):
        client.resolve_host()
