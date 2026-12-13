"""Проверка токена бота MAX: кто мы и отвечает ли API.

Запуск после того, как токен добавлен в `.env.local`:

    .venv/bin/python scripts/check_max.py

Скрипт не печатает токен: только длину и первые символы, чтобы можно было
убедиться, что прочитался нужный ключ.
"""

from __future__ import annotations

import asyncio
import json
import sys

import aiohttp

from football_analyzer.config import get_settings


async def check(token: str, api_url: str) -> int:
    url = "%s/me" % api_url.rstrip("/")
    headers = {"Authorization": token}
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as r:
            body = await r.text()
            if r.status != 200:
                print("ОШИБКА %d: %s" % (r.status, body[:300]))
                if r.status == 401:
                    print("Токен не принят. Проверьте, что скопирован целиком "
                          "и что бот создан в business.max.ru.")
                return 1
            data = json.loads(body)
    print("бот найден:")
    print("  user_id:  %s" % data.get("user_id"))
    print("  имя:      %s" % data.get("name"))
    print("  username: @%s" % data.get("username"))
    print("  описание: %s" % (data.get("description") or "—"))
    return 0


def main() -> int:
    settings = get_settings()
    token = settings.max_bot_token.strip()
    if not token:
        print("MAX_BOT_TOKEN пуст. Добавьте в .env.local строку:")
        print("  MAX_BOT_TOKEN=<токен из business.max.ru>")
        return 2
    print("токен: %d символов, начинается на %s…" % (len(token), token[:6]))
    print("API:   %s" % settings.max_api_url)
    return asyncio.run(check(token, settings.max_api_url))


if __name__ == "__main__":
    sys.exit(main())
