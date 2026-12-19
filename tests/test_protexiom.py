"""Tests unitaires pour protexcord.protexiom."""

from __future__ import annotations

from pathlib import Path

import pytest

from protexcord.protexiom import (
    ProtexiomError,
    discover_host_from_leases,
    extract_card_coordinate,
    parse_status_xml,
)

SAMPLE_STATUS_XML = """<?xml version="1.0" encoding="iso-8859-15"?>
<response>
    <zone0>on</zone0>
    <zone1>off</zone1>
    <zone2>off</zone2>
    <defaut0>ok</defaut0>
    <defaut1>ok</defaut1>
    <defaut2>nok</defaut2>
    <defaut3>ok</defaut3>
    <defaut4>nok</defaut4>
    <gsm>-</gsm>
    <recgsm>k0</recgsm>
    <opegsm>-</opegsm>
    <camera>disabled</camera>
</response>
""".encode("iso-8859-15")


def test_parse_status_xml_iso_8859_15() -> None:
    status = parse_status_xml(SAMPLE_STATUS_XML, host="192.168.50.10")
    assert status.host == "192.168.50.10"
    assert status.zones == {"zone0": True, "zone1": False, "zone2": False}
    assert status.faults == {
        "defaut0": False,
        "defaut1": False,
        "defaut2": True,
        "defaut3": False,
        "defaut4": True,
    }
    assert status.gsm_signal == "k0"
    assert status.has_critical_fault is True
    assert status.active_zones == ["Zone A"]
    assert "Ouverture (porte / fenêtre)" in status.active_faults


def test_parse_status_xml_empty_raises() -> None:
    with pytest.raises(ProtexiomError, match="vide"):
        parse_status_xml(b"   ")


def test_parse_status_xml_invalid_raises() -> None:
    with pytest.raises(ProtexiomError, match="invalide"):
        parse_status_xml("<response><zone0>on")


def test_discover_host_from_leases_picks_latest(tmp_path: Path) -> None:
    leases = tmp_path / "dnsmasq.leases"
    leases.write_text(
        "1700000100 aa:bb:cc:dd:ee:01 192.168.50.10 old-host *\n"
        "1700000900 aa:bb:cc:dd:ee:02 192.168.50.15 somfy-protexiom *\n",
        encoding="utf-8",
    )
    assert discover_host_from_leases(leases) == "192.168.50.15"


def test_discover_host_from_leases_missing_file(tmp_path: Path) -> None:
    assert discover_host_from_leases(tmp_path / "missing.leases") is None


def test_extract_card_coordinate() -> None:
    html = "<label>Code de la carte d'authentification B3 :</label><input name='key' />"
    assert extract_card_coordinate(html) == "B3"
    assert extract_card_coordinate("<html>sans challenge</html>") is None
