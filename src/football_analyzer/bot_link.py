"""Единственное место, где живёт ссылка на бота.

14.12.2026 бот переехал в MAX: Telegram работал только через туннель на
амстердамский сервер, а его заказчик выключает. Чтобы ссылка не разъехалась
по одиннадцати сборщикам страниц, она задаётся здесь.
"""

from __future__ import annotations

MAX_BOT_ID = "id021904477296_3_bot"
MAX_BOT_URL = "https://max.ru/%s" % MAX_BOT_ID


def bot_url(source: str | None = None) -> str:
    """Ссылка на бота. Метка source уходит в MAX как payload для аналитики."""
    if not source:
        return MAX_BOT_URL
    return "%s?start=%s" % (MAX_BOT_URL, source)
