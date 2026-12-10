"""Платежи: понятный текст ошибки ЮKassa и статус неудачи.

Повод: 01.12.2026 платёж не создался, строка в payments осталась без
yookassa_id, текст ошибки ушёл только в лог — разобраться было нечем.
"""

from __future__ import annotations

from football_analyzer.payments.yookassa import describe_error


def test_ошибка_с_описанием_читается_целиком() -> None:
    text = describe_error(400, {"code": "invalid_request",
                                "description": "Receipt is missing or illegal"})
    assert text == "HTTP 400, invalid_request, Receipt is missing or illegal"


def test_ошибка_без_тела_не_ломается() -> None:
    assert describe_error(502, None) == "HTTP 502"


def test_пустые_поля_не_дают_лишних_запятых() -> None:
    assert describe_error(401, {"code": "", "description": ""}) == "HTTP 401"
