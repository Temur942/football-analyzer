"""Список URL для «Переобхода страниц» в Яндекс.Вебмастере.

Дневной лимит Яндекса — 150 адресов на сайт. Смысл не в том, чтобы загрузить
весь сайт (847 страниц — это 6 дней), а в том, чтобы каждый день отдавать те
страницы, которые меняются: расписания, таблицы и ближайшие матчи.

Порядок приоритета:
1. хабы (сегодня, расписание, таблицы, результаты, матч-центр);
2. таблицы всех лиг;
3. расписания всех лиг;
4. страницы матчей на ближайшие 4 дня (только те, что реально собраны).

Запуск (на сервере, из каталога с .env):
    python scripts/seo_resubmit_list.py > /tmp/resubmit.txt
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from football_analyzer.config import get_settings
from football_analyzer.storage import db

ROOT = Path(__file__).resolve().parent.parent
LANDING = ROOT / "docs" / "landing"
BASE = "https://footballinho.ru"
LIMIT = 150


def pages_with_dir(prefix: str) -> list[str]:
    base = LANDING / prefix
    if not base.is_dir():
        return []
    return sorted(
        "%s/%s/%s/" % (BASE, prefix, p.name)
        for p in base.iterdir()
        if p.is_dir() and (p / "index.html").exists()
    )


async def main() -> None:
    pool = await db.connect(get_settings().require_database_url())
    try:
        rows = await pool.fetch(
            """
            SELECT id FROM matches
             WHERE status = 'scheduled'
               AND kickoff_utc BETWEEN now() AND now() + interval '4 days'
             ORDER BY kickoff_utc
            """
        )
    finally:
        await pool.close()

    hubs = [u for u in (
        "%s/schedule/today/" % BASE,
        "%s/" % BASE,
        "%s/table/" % BASE,
        "%s/schedule/" % BASE,
        "%s/results/" % BASE,
        "%s/match-center/" % BASE,
    ) if (LANDING / u.replace(BASE + "/", "") / "index.html").exists()]

    matches = [
        "%s/match/%d/" % (BASE, row["id"])
        for row in rows
        if (LANDING / "match" / str(row["id"]) / "index.html").exists()
    ]

    ordered: list[str] = []
    for group in (hubs, pages_with_dir("table"), pages_with_dir("schedule"), matches,
                  pages_with_dir("team")):
        for url in group:
            if url not in ordered:
                ordered.append(url)

    print("\n".join(ordered[:LIMIT]))


if __name__ == "__main__":
    asyncio.run(main())
