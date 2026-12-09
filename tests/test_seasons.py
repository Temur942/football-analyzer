"""Метка сезона: календарные лиги не должны получать «2026-2027»."""

from __future__ import annotations

from datetime import UTC, datetime

from football_analyzer.models import Competition, season_for


def test_календарный_сезон() -> None:
    comp = Competition(id="swe-allsvenskan", name_ru="Аллсвенскан", country="Sweden",
                       season_style="calendar")
    assert season_for(comp, datetime(2026, 4, 15, tzinfo=UTC)) == "2026"
    assert season_for(comp, datetime(2026, 10, 5, tzinfo=UTC)) == "2026"


def test_европейский_сезон_остаётся_с_июля() -> None:
    comp = Competition(id="gre-super-league", name_ru="Греция", country="Greece")
    assert season_for(comp, datetime(2026, 10, 5, tzinfo=UTC)) == "2026-2027"
    assert season_for(comp, datetime(2026, 4, 15, tzinfo=UTC)) == "2025-2026"
