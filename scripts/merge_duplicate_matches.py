"""Слияние дублей матчей: одна игра источника — одна строка.

Зачем: `dedupe_key` включал время начала, поэтому перенос матча или
переименование команды создавали вторую строку. Проверка 08.12.2026 на
football_prod: 71 группа строк с одинаковым `source_game_id`, 14 из них —
предстоящие матчи (риск двух прогнозов на один матч).

По умолчанию — только отчёт, ничего не меняет. Запись — с `--apply`.

    python scripts/merge_duplicate_matches.py --dsn "$DATABASE_URL"
    python scripts/merge_duplicate_matches.py --dsn "$DATABASE_URL" --apply

Правила слияния:
- остаётся строка с самым свежим `updated_at` (при равенстве — с меньшим id);
- прогнозы и журнал отправки переносятся на неё, конфликты уникальных ключей
  (match_id, model_version) и (match_id, chat_id) разрешаются пропуском дубля;
- остальные строки группы удаляются.

Всё выполняется одной транзакцией на группу: либо группа схлопнулась целиком,
либо осталась как была.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from football_analyzer.storage import db

GROUPS_SQL = """
SELECT source_game_id, array_agg(id ORDER BY updated_at DESC, id) AS ids
  FROM matches
 WHERE source_game_id IS NOT NULL
 GROUP BY source_game_id
HAVING count(*) > 1
ORDER BY min(kickoff_utc)
"""

KEEPER_SQL = """
SELECT id, kickoff_utc, home_team, away_team, status
  FROM matches
 WHERE id = ANY($1::bigint[])
 ORDER BY updated_at DESC, id
 LIMIT 1
"""


async def report(pool, apply: bool) -> dict[str, int]:
    stats = {"groups": 0, "removed": 0, "pred_moved": 0, "del_moved": 0,
             "pred_dropped": 0, "del_dropped": 0, "upcoming": 0}
    async with pool.acquire() as conn:
        groups = await conn.fetch(GROUPS_SQL)
        for row in groups:
            ids = list(row["ids"])
            keeper = await conn.fetchrow(KEEPER_SQL, ids)
            losers = [i for i in ids if i != keeper["id"]]
            stats["groups"] += 1
            if keeper["status"] == "scheduled":
                stats["upcoming"] += 1
            print("группа %s: оставляю матч %d (%s — %s, %s), удаляю %s"
                  % (row["source_game_id"], keeper["id"], keeper["home_team"],
                     keeper["away_team"], keeper["status"], losers))
            if not apply:
                continue

            async with conn.transaction():
                for loser in losers:
                    moved = await conn.execute(
                        """
                        UPDATE predictions p
                           SET match_id = $1
                         WHERE p.match_id = $2
                           AND NOT EXISTS (
                               SELECT 1 FROM predictions e
                                WHERE e.match_id = $1
                                  AND e.model_version = p.model_version)
                        """, keeper["id"], loser)
                    stats["pred_moved"] += int(moved.split()[-1])
                    dropped = await conn.execute(
                        "DELETE FROM predictions WHERE match_id = $1", loser)
                    stats["pred_dropped"] += int(dropped.split()[-1])

                    moved = await conn.execute(
                        """
                        UPDATE deliveries d
                           SET match_id = $1
                         WHERE d.match_id = $2
                           AND NOT EXISTS (
                               SELECT 1 FROM deliveries e
                                WHERE e.match_id = $1 AND e.chat_id = d.chat_id)
                        """, keeper["id"], loser)
                    stats["del_moved"] += int(moved.split()[-1])
                    dropped = await conn.execute(
                        "DELETE FROM deliveries WHERE match_id = $1", loser)
                    stats["del_dropped"] += int(dropped.split()[-1])

                    await conn.execute("DELETE FROM matches WHERE id = $1", loser)
                    stats["removed"] += 1
    return stats


async def main() -> int:
    parser = argparse.ArgumentParser(description="Слить дубли матчей по source_game_id")
    parser.add_argument("--dsn", required=True, help="строка подключения к базе")
    parser.add_argument("--apply", action="store_true", help="выполнить слияние, а не только отчёт")
    args = parser.parse_args()

    pool = await db.connect(args.dsn)
    try:
        stats = await report(pool, args.apply)
    finally:
        await pool.close()

    print()
    print("групп дублей: %d (предстоящих матчей: %d)" % (stats["groups"], stats["upcoming"]))
    if args.apply:
        print("удалено строк: %d, перенесено прогнозов: %d, отправок: %d, "
              "отброшено прогнозов: %d, отправок: %d"
              % (stats["removed"], stats["pred_moved"], stats["del_moved"],
                 stats["pred_dropped"], stats["del_dropped"]))
    else:
        print("режим отчёта: ничего не изменено. Для слияния — тот же запуск с --apply")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
