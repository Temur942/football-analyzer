"""Пересчёт меток сезона у лиг с календарным сезоном (Аллсвенскан).

Зачем: `season_of()` считает сезоны с июля по июнь, а скандинавские лиги играют
внутри календарного года. Матчи 2026 года получали метку «2026-2027», и эта же
метка уходила в заголовки страниц и в ключ расписания.

По умолчанию — только отчёт. Запись — с `--apply`.

    python scripts/relabel_calendar_seasons.py --dsn "$DATABASE_URL"
    python scripts/relabel_calendar_seasons.py --dsn "$DATABASE_URL" --apply
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from football_analyzer.competitions import load_competitions
from football_analyzer.storage import db

STAMP = """to_char(kickoff_utc AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI')"""

UPDATE = f"""
    UPDATE matches
       SET season = to_char(kickoff_utc AT TIME ZONE 'UTC', 'YYYY'),
           dedupe_key = competition_id || '|' ||
                        to_char(kickoff_utc AT TIME ZONE 'UTC', 'YYYY') || '|' ||
                        {STAMP} || '|' || home_team || '|' || away_team
     WHERE competition_id = $1
       AND season <> to_char(kickoff_utc AT TIME ZONE 'UTC', 'YYYY')
"""

COUNT = """
    SELECT count(*) FROM matches
     WHERE competition_id = $1
       AND season <> to_char(kickoff_utc AT TIME ZONE 'UTC', 'YYYY')
"""


async def main() -> int:
    parser = argparse.ArgumentParser(description="Метки сезона для календарных лиг")
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--apply", action="store_true", help="записать, а не только показать")
    args = parser.parse_args()

    calendar = [c for c in load_competitions() if getattr(c, "season_style", "split") == "calendar"]
    if not calendar:
        print("лиг с календарным сезоном нет")
        return 0

    pool = await db.connect(args.dsn)
    try:
        for competition in calendar:
            async with pool.acquire() as conn:
                total = await conn.fetchval(
                    "SELECT count(*) FROM matches WHERE competition_id = $1", competition.id)
                stale = await conn.fetchval(COUNT, competition.id)
                print("%s: матчей %d, с неверной меткой %d" % (competition.id, total, stale))
                if args.apply and stale:
                    async with conn.transaction():
                        await conn.execute(UPDATE, competition.id)
                    left = await conn.fetchval(COUNT, competition.id)
                    print("  пересчитано, осталось %d" % left)
    finally:
        await pool.close()
    if not args.apply:
        print("\nрежим отчёта: ничего не изменено. Для записи — тот же запуск с --apply")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
