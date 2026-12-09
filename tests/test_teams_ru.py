"""Русские имена команд: словарь, а не транслитерация.

До 09.12.2026 на сайте были «Миллвалл», «Схеффиелд Унитед», «Панатхинаикос»:
для клубов вне словаря работал запасной транслит. Теперь имена заданы явно.
"""

from __future__ import annotations

import re

from football_analyzer.teams_ru import to_russian

CYRILLIC = re.compile(r"^[\u0400-\u04FF0-9 .()\-]+$")


def test_клубы_чемпионшипа_по_русски() -> None:
    assert to_russian("Millwall") == "Миллуолл"
    assert to_russian("Queens Park Rangers") == "Куинз Парк Рейнджерс"
    assert to_russian("Sheffield United") == "Шеффилд Юнайтед"


def test_новые_лиги_по_русски() -> None:
    assert to_russian("Panathinaikos") == "Панатинаикос"
    assert to_russian("AEK Athens") == "АЕК Афины"
    assert to_russian("OFI Crete") == "ОФИ Крит"
    assert to_russian("OH Leuven") == "Ауд-Хеверле Лёвен"
    assert to_russian("IFK Göteborg") == "Гётеборг"


def test_незнакомая_команда_не_ломает_страницу() -> None:
    result = to_russian("Some Unknown FC")
    assert result
    assert CYRILLIC.match(result), result
    assert not re.search(r"[A-Za-z]", result)
