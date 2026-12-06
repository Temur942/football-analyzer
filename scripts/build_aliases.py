"""Построить соответствие названий команд между рынком и нашей базой.

Логика сопоставления — в football_analyzer.analysis.aliases (там же ручные
правила и расшифровка сокращений). Скрипт добавляет главное: проверку
покрытия по парам «дата + обе команды» и отказ писать в базу, если оно
ниже 95%.

Прошлая версия сравнивала строки и ошибалась: «Man United» → «Manchester City»,
покрытие 88,8%. Сейчас 10 830 из 10 830.
"""

from __future__ import annotations

import asyncio
import os

from football_analyzer.analysis.aliases import MIN_COVERAGE, coverage_ok, match_all
from football_analyzer.storage import db


async def main() -> None:
    pool = await db.connect(os.environ["DATABASE_URL"])
    await db.apply_schema(pool)
    async with pool.acquire() as conn:
        ours_rows = await conn.fetch(
            "SELECT DISTINCT competition_id, home_team AS name FROM matches"
            " UNION SELECT DISTINCT competition_id, away_team FROM matches"
        )
        theirs_rows = await conn.fetch(
            "SELECT DISTINCT competition, home_team AS name FROM market_odds"
            " UNION SELECT DISTINCT competition, away_team FROM market_odds"
        )
        odds_pairs = await conn.fetch(
            "SELECT competition AS comp, match_date AS day, home_team AS home,"
            " away_team AS away FROM market_odds"
        )
        our_pairs = await conn.fetch(
            "SELECT competition_id AS comp, kickoff_utc::date AS day, home_team AS home,"
            " away_team AS away FROM matches WHERE status = 'finished'"
        )

    ours: dict[str, set[str]] = {}
    for row in ours_rows:
        ours.setdefault(row["competition_id"], set()).add(row["name"])
    theirs: dict[str, set[str]] = {}
    for row in theirs_rows:
        theirs.setdefault(row["competition"], set()).add(row["name"])

    rows, unmatched = match_all(ours, theirs)
    print("сопоставлено: %d из %d" % (len(rows), sum(len(v) for v in theirs.values())))
    if unmatched:
        print("не сопоставлено:", len(unmatched), unmatched[:10])

    mapping = {(competition, name): our for competition, name, our, _ in rows}
    index: dict[tuple[str, str, str], set] = {}
    for row in our_pairs:
        index.setdefault((row["comp"], row["home"], row["away"]), set()).add(row["day"])

    total = matched = 0
    for row in odds_pairs:
        total += 1
        home = mapping.get((row["comp"], row["home"]))
        away = mapping.get((row["comp"], row["away"]))
        if not home or not away:
            continue
        day = row["day"]
        if any(abs((day - other).days) <= 1 for other in index.get((row["comp"], home, away), ())):
            matched += 1
    coverage = matched / total if total else 0.0
    print("покрытие по парам: %d/%d = %.1f%%" % (matched, total, coverage * 100))

    if not coverage_ok(coverage):
        print("ОТКАЗ: покрытие ниже %.0f%%, база не изменена" % (MIN_COVERAGE * 100))
        await pool.close()
        return

    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM team_aliases")
            await conn.executemany(
                "INSERT INTO team_aliases (competition_id, source_name, our_name, score)"
                " VALUES ($1, $2, $3, $4)",
                rows,
            )
    print("алиасы записаны:", len(rows))
    await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
