"""Tests unitaires pour protexcord.protexiom."""

from __future__ import annotations

from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from protexcord.config import REQUIRED_CARD_COORDINATES, Config
from protexcord.protexiom import (
    ProtexiomClient,
    ProtexiomError,
    discover_host_from_leases,
    extract_card_coordinate,
    parse_elements_html,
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


def _sample_card() -> dict[str, str]:
    return {coord: f"{idx:04d}" for idx, coord in enumerate(REQUIRED_CARD_COORDINATES, start=1001)}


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
    assert extract_card_coordinate('<span id="key_txt">D4</span>') == "D4"
    assert extract_card_coordinate("<div><b>F5</b></div>") == "F5"
    assert extract_card_coordinate("<html>sans challenge</html>") is None


def test_parse_elements_html_js_arrays() -> None:
    html = """
    <script>
    var elt_name = new Array("Porte entrée", "Détecteur salon");
    var elt_pile = new Array("itembattnok", "itembattok");
    var elt_onde = new Array("itemcomok", "itemcomnok");
    var elt_porte = new Array("itemdoornok", "itemhidden");
    var elt_maison = new Array("itemhouseok", "itemhousenok");
    </script>
    """
    elements = parse_elements_html(html)
    assert len(elements) == 2
    assert elements[0].name == "Porte entrée"
    assert elements[0].battery_low is True
    assert elements[0].door_open is True
    assert elements[0].radio_fault is False
    assert elements[0].tamper_or_alarm is False

    assert elements[1].name == "Détecteur salon"
    assert elements[1].battery_low is False
    assert elements[1].radio_fault is True
    assert elements[1].tamper_or_alarm is True


def test_parse_elements_html_table_fallback() -> None:
    html = """
    <table>
      <tr class="itembattnok itemdoornok"><td>Fenêtre cuisine</td><td>OK</td></tr>
    </table>
    """
    elements = parse_elements_html(html)
    assert len(elements) == 1
    assert elements[0].name == "Fenêtre cuisine"
    assert elements[0].battery_low is True
    assert elements[0].door_open is True


async def test_authenticated_fetch_elements_and_arm_disarm_always_logs_out() -> None:
    card = _sample_card()
    expected_code = card["B3"]
    events: list[str] = []
    posted_pilotage: list[dict[str, str]] = []

    async def login_get(_request: web.Request) -> web.Response:
        events.append("login_get")
        return web.Response(
            text=(
                "<form><label>Code B3 :</label>"
                "<input name='password'/><input name='key'/></form>"
            ),
            content_type="text/html",
        )

    async def login_post(request: web.Request) -> web.Response:
        data = await request.post()
        events.append("login_post")
        if data.get("password") == "secret" and data.get("key") == expected_code:
            resp = web.Response(
                text="<html><a href='/fr/logout.htm'>Déconnexion</a></html>",
                content_type="text/html",
            )
            resp.set_cookie("SESSION", "ok")
            return resp
        return web.Response(
            text="<html>Erreur : code incorrect <input name='key'/></html>",
            content_type="text/html",
        )

    async def elements_get(request: web.Request) -> web.Response:
        assert request.cookies.get("SESSION") == "ok"
        events.append("elements_get")
        return web.Response(
            text=(
                '<script>var elt_name = new Array("Garage");'
                'var elt_pile = new Array("itembattnok");'
                'var elt_onde = new Array("itemcomok");'
                'var elt_porte = new Array("itemdoorok");'
                'var elt_maison = new Array("itemhouseok");</script>'
            ),
            content_type="text/html",
        )

    async def pilotage_get(_request: web.Request) -> web.Response:
        events.append("pilotage_get")
        return web.Response(
            text=(
                "<form>"
                "<input type='submit' name='btn_zone_on_ABC'/>"
                "<input type='submit' name='btn_zone_off_ABC'/>"
                "<input type='submit' name='btn_zone_on_A'/>"
                "</form>"
            ),
            content_type="text/html",
        )

    async def pilotage_post(request: web.Request) -> web.Response:
        data = await request.post()
        events.append("pilotage_post")
        posted_pilotage.append({str(k): str(v) for k, v in data.items()})
        return web.Response(
            text="<html>OK <a href='/fr/logout.htm'>Déconnexion</a></html>",
            content_type="text/html",
        )

    async def logout_get(_request: web.Request) -> web.Response:
        events.append("logout_get")
        return web.Response(text="bye", content_type="text/html")

    app = web.Application()
    app.router.add_get("/fr/login.htm", login_get)
    app.router.add_post("/fr/login.htm", login_post)
    app.router.add_get("/fr/u_plistelmt.htm", elements_get)
    app.router.add_get("/fr/u_pilotage.htm", pilotage_get)
    app.router.add_post("/fr/u_pilotage.htm", pilotage_post)
    app.router.add_get("/fr/logout.htm", logout_get)

    async with TestServer(app) as server:
        cfg = Config(
            protexiom_host=server.host,
            protexiom_port=server.port,
            protexiom_password="secret",
            protexiom_card=card,
        )
        async with ProtexiomClient(cfg) as client:
            elements = await client.fetch_elements()
            assert len(elements) == 1
            assert elements[0].name == "Garage"
            assert elements[0].battery_low is True
            assert events[-1] == "logout_get"

            events.clear()
            await client.arm_zones(("A", "B", "C"))
            assert posted_pilotage[-1]["btn_zone_on_ABC"] == "1"
            assert events[-1] == "logout_get"

            events.clear()
            await client.disarm_zones(("A", "B", "C"))
            assert posted_pilotage[-1]["btn_zone_off_ABC"] == "1"
            assert events[-1] == "logout_get"

        # Mauvais mot de passe -> ProtexiomError + logout appelé malgré l'échec
        bad_cfg = Config(
            protexiom_host=server.host,
            protexiom_port=server.port,
            protexiom_password="wrong",
            protexiom_card=card,
        )
        events.clear()
        async with ProtexiomClient(bad_cfg) as bad_client:
            with pytest.raises(ProtexiomError, match="refusée"):
                await bad_client.arm_zones()
        assert events[-1] == "logout_get"
