"""Идентичность матча: перенос времени и переименование не делают дубль.

Проверка 08.12.2026 на football_prod: 71 группа строк с одинаковым
source_game_id — ключ расписания включал время начала, поэтому перенесённый
матч получал новую строку вместо обновления.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from football_analyzer.models import Fixture
from football_analyzer.storage.db import match_identity


def fixture(**overrides: object) -> Fixture:
    base = dict(
        competition_id="uefa-europa-league",
        season="2026-2027",
        kickoff_utc=datetime(2026, 12, 10, 17, 45, tzinfo=UTC),
        home_team="NK Celje",
        away_team="Olympiacos",
        source="ESPN",
        source_game_id="401915487",
    )
    base.update(overrides)
    return Fixture(**base)


def test_id_источника_важнее_ключа_расписания() -> None:
    before = fixture()
    after = fixture(kickoff_utc=datetime(2026, 12, 10, 20, 0, tzinfo=UTC))
    assert before.dedupe_key != after.dedupe_key
    assert match_identity(before) == match_identity(after)


def test_переименование_команды_не_делает_дубль() -> None:
    first = fixture()
    renamed = fixture(away_team="Universitatea Craiova", home_team="Kairat Almaty",
                      source_game_id="401915737")
    same = fixture(home_team="Kairat Almaty", away_team="CSU Craiova",
                   source_game_id="401915737")
    assert first.source_game_id != renamed.source_game_id
    assert match_identity(renamed) == match_identity(same)


def test_сдвиг_на_час_и_на_день() -> None:
    base = fixture()
    hour = fixture(kickoff_utc=base.kickoff_utc + timedelta(hours=2, minutes=15))
    day = fixture(kickoff_utc=base.kickoff_utc + timedelta(days=1))
    assert match_identity(base) == match_identity(hour) == match_identity(day)


def test_без_id_игры_остаётся_ключ_расписания() -> None:
    no_id = fixture(source_game_id=None)
    assert match_identity(no_id) == ("dedupe_key", no_id.dedupe_key)
    moved = fixture(source_game_id=None, kickoff_utc=datetime(2026, 12, 11, 17, 45, tzinfo=UTC))
    # запасной вариант по-прежнему различает матчи по времени: иначе слиплись бы
    # все матчи источника, который не отдаёт id
    assert match_identity(no_id) != match_identity(moved)


def test_разные_игры_источника_не_слипаются() -> None:
    a = fixture()
    b = fixture(source_game_id="401915488")
    assert match_identity(a) != match_identity(b)
