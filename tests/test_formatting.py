"""Tests unitaires pour formatting.py."""

from __future__ import annotations

from protexcord.formatting import (
    format_batteries_list,
    format_elements_list,
    to_whatsapp_markdown,
    truncate_message,
)
from protexcord.state import AlarmStatus, ElementStatus


def test_to_whatsapp_markdown_and_truncate() -> None:
    assert to_whatsapp_markdown("**Zone A** armée") == "*Zone A* armée"
    assert truncate_message("bonjour", limit=10) == "bonjour"
    truncated = truncate_message("abcdefghij", limit=6)
    assert truncated.endswith("…")
    assert len(truncated) == 6


def test_format_elements_and_batteries_list() -> None:
    elements = (
        ElementStatus(name="Salon", element_id="elt_0", battery_low=True),
        ElementStatus(name="Salon", element_id="elt_1", door_open=True),
        ElementStatus(name="Entrée", element_id="elt_2"),
    )
    el_report = format_elements_list(elements)
    assert "Capteurs connus (3)" in el_report
    assert "pile faible" in el_report
    assert "ouvert/déclenché" in el_report

    bat_report = format_batteries_list(elements, AlarmStatus())
    assert "Batteries faibles (1)" in bat_report
    assert "Salon" in bat_report
