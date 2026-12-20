"""Слой БД: PostgreSQL через asyncpg.

Правила (AGENTS.md §6):
- миграции только аддитивные;
- запись подтверждается запросом к базе, а не строкой в логе;
- долгие операции берут аренду в базе, а не блокировку в памяти процесса.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from pathlib import Path

import asyncpg

from football_analyzer.models import Competition, Fixture

log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SCHEMA_DIR = PROJECT_ROOT / "sql"

# После стольких неудач матч перестаём дёргать: повтор даст тот же ответ.
MAX_STATS_ATTEMPTS = 3


async def connect(dsn: str) -> asyncpg.Pool:
    """Пул соединений. На 2 ГБ RAM хватает 1–5 соединений.

    min_size=0: пул не держит «пол» открытых соединений и не пытается
    переподключаться в фоне, если база временно недоступна (например, рвётся
    SSH-туннель при переключении сети). Ошибки в лог не сыплются, а функции,
    которым нужна база, просто получат исключение.
    """
    return await asyncpg.create_pool(dsn=dsn, min_size=0, max_size=5, command_timeout=30)


async def apply_schema(pool: asyncpg.Pool, directory: Path = SCHEMA_DIR) -> list[Path]:
    """Применить все миграции из каталога по порядку имён.

    Повторный запуск безопасен: каждая миграция аддитивная
    (IF NOT EXISTS / ADD COLUMN IF NOT EXISTS).
    """
    # Файлы, начинающиеся с точки, — не миграции: macOS при упаковке через tar
    # кладёт рядом служебные ._имя.sql с бинарным содержимым, и чтение падало
    # на UnicodeDecodeError (08.12.2026, копия на сервер не с Mac).
    files = await asyncio.to_thread(
        lambda: sorted(p for p in directory.glob("*.sql") if not p.name.startswith("."))
    )
    if not files:
        raise RuntimeError("не найдено ни одного файла схемы в %s" % directory)
    # Чтение файлов — блокирующая операция, уводим в поток, чтобы не вешать цикл.
    texts = await asyncio.to_thread(
        lambda: [(path, path.read_text(encoding="utf-8")) for path in files]
    )
    async with pool.acquire() as conn:
        for _path, sql in texts:
            await conn.execute(sql)
    log.info("схема применена: %s", ", ".join(path.name for path, _ in texts))
    return [path for path, _ in texts]


async def upsert_competitions(pool: asyncpg.Pool, competitions: list[Competition]) -> int:
    """Записать/обновить справочник соревнований. Возвращает число записей."""
    async with pool.acquire() as conn, conn.transaction():
        for competition in competitions:
            await conn.execute(
                """
                INSERT INTO competitions
                    (id, name_ru, country, tier, source, source_key, is_active, updated_at)
                VALUES ($1, $2, $3, $4, 'ESPN', $5, $6, now())
                ON CONFLICT (id) DO UPDATE SET
                    name_ru = EXCLUDED.name_ru,
                    country = EXCLUDED.country,
                    tier = EXCLUDED.tier,
                    source = EXCLUDED.source,
                    source_key = EXCLUDED.source_key,
                    is_active = EXCLUDED.is_active,
                    updated_at = now()
                """,
                competition.id,
                competition.name_ru,
                competition.country,
                competition.tier,
                competition.espn,
                competition.is_active,
            )
    return len(competitions)


def match_identity(fixture: Fixture) -> tuple[str, str]:
    """Чем матч опознаётся в базе.

    Если источник дал свой id игры — только он. Время начала и написание
    названий в ключ не входят: при переносе матча или переименовании команды
    они меняются, и матч превращался в дубль (проверено 08.12.2026: 71 пара
    строк с одинаковым source_game_id, 14 из них — предстоящие матчи).

    Ключ расписания остаётся запасным вариантом для источников без id игры.
    """
    if fixture.source_game_id:
        return ("source_game_id", fixture.source_game_id)
    return ("dedupe_key", fixture.dedupe_key)


async def upsert_fixtures(pool: asyncpg.Pool, fixtures: list[Fixture]) -> tuple[int, int]:
    """Записать матчи. Возвращает (новых, обновлённых).

    Матч с id игры из источника обновляется по этому id, а не по ключу
    расписания: перенос времени больше не создаёт вторую строку.
    """
    new_count = 0
    updated_count = 0
    async with pool.acquire() as conn, conn.transaction():
        for fixture in fixtures:
            kind, value = match_identity(fixture)
            existing_id: int | None = None
            if kind == "source_game_id":
                existing_id = await conn.fetchval(
                    "SELECT id FROM matches WHERE source_game_id = $1 ORDER BY id LIMIT 1", value
                )
            if existing_id is None and kind == "dedupe_key":
                existing_id = await conn.fetchval(
                    "SELECT id FROM matches WHERE dedupe_key = $1", value
                )

            if existing_id is not None:
                await conn.execute(
                    """
                    UPDATE matches
                       SET competition_id = $2,
                           season = $3,
                           kickoff_utc = $4,
                           home_team = $5,
                           away_team = $6,
                           status = $7,
                           source = $8,
                           source_game_id = $9,
                           dedupe_key = CASE
                               WHEN NOT EXISTS (
                                   SELECT 1 FROM matches m
                                    WHERE m.dedupe_key = $10 AND m.id <> $1
                               ) THEN $10
                               ELSE dedupe_key
                           END,
                           home_goals = COALESCE($11, home_goals),
                           away_goals = COALESCE($12, away_goals),
                           updated_at = now()
                     WHERE id = $1
                    """,
                    existing_id,
                    fixture.competition_id,
                    fixture.season,
                    fixture.kickoff_utc,
                    fixture.home_team,
                    fixture.away_team,
                    fixture.status,
                    fixture.source,
                    fixture.source_game_id,
                    fixture.dedupe_key,
                    fixture.home_goals,
                    fixture.away_goals,
                )
                updated_count += 1
                continue

            await conn.execute(
                """
                INSERT INTO matches (
                    competition_id, season, kickoff_utc, home_team, away_team,
                    status, source, source_game_id, dedupe_key, home_goals, away_goals
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                ON CONFLICT (dedupe_key) DO UPDATE SET
                    kickoff_utc = EXCLUDED.kickoff_utc,
                    status = EXCLUDED.status,
                    source_game_id = EXCLUDED.source_game_id,
                    home_goals = COALESCE(EXCLUDED.home_goals, matches.home_goals),
                    away_goals = COALESCE(EXCLUDED.away_goals, matches.away_goals),
                    updated_at = now()
                """,
                fixture.competition_id,
                fixture.season,
                fixture.kickoff_utc,
                fixture.home_team,
                fixture.away_team,
                fixture.status,
                fixture.source,
                fixture.source_game_id,
                fixture.dedupe_key,
                fixture.home_goals,
                fixture.away_goals,
            )
            new_count += 1
    return new_count, updated_count


async def count_matches(pool: asyncpg.Pool, days_ahead: int = 3) -> int:
    """Сколько матчей в базе на окно вперёд — для проверки, что запись живая.

    Интервал передаётся как timedelta: asyncpg сам приведёт его к interval.
    Число в SQL здесь опасно — asyncpg отдаёт bigint, а make_interval ждёт int.
    """
    async with pool.acquire() as conn:
        value = await conn.fetchval(
            """
            SELECT count(*) FROM matches
            WHERE kickoff_utc >= now()
              AND kickoff_utc <= now() + $1
            """,
            timedelta(days=days_ahead),
        )
    return int(value or 0)


async def start_ingest_run(pool: asyncpg.Pool, source: str, season: str | None) -> int:
    async with pool.acquire() as conn:
        run_id = await conn.fetchval(
            "INSERT INTO ingest_runs (source, season) VALUES ($1, $2) RETURNING id",
            source,
            season,
        )
    return int(run_id)


async def finish_ingest_run(
    pool: asyncpg.Pool,
    run_id: int,
    *,
    status: str,
    seen: int,
    new_count: int,
    updated_count: int,
    error: str | None = None,
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE ingest_runs
               SET finished_at = now(), status = $2, rows_seen = $3,
                   rows_new = $4, rows_updated = $5, error = $6
             WHERE id = $1
            """,
            run_id,
            status,
            seen,
            new_count,
            updated_count,
            error,
        )


async def pending_stats(
    pool: asyncpg.Pool, limit: int, max_attempts: int = MAX_STATS_ATTEMPTS
) -> list[asyncpg.Record]:
    """Матчи, у которых ещё нет статистики (возобновляемая выгрузка).

    Выбираются только завершённые матчи с известным id в источнике.
    Матчи, у которых уже было max_attempts неудач, пропускаются: иначе
    один «мёртвый» матч будет пытаться скачаться вечно.
    """
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT m.id, m.source_game_id, c.source_key AS espn_slug
              FROM matches m
              JOIN competitions c ON c.id = m.competition_id
             WHERE m.stats_fetched_at IS NULL
               AND m.stats_attempts < $2
               AND m.source_game_id IS NOT NULL
               AND m.status = 'finished'
             ORDER BY m.kickoff_utc DESC
             LIMIT $1
            """,
            limit,
            max_attempts,
        )


async def save_stats(pool: asyncpg.Pool, match_id: int, stats: object) -> None:
    """Записать статистику матча и отметить его обработанным."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE matches SET
                home_goals = COALESCE($2, home_goals),
                away_goals = COALESCE($3, away_goals),
                home_goals_ht = $4,
                away_goals_ht = $5,
                home_corners = $6,
                away_corners = $7,
                home_yellow = $8,
                away_yellow = $9,
                home_red = $10,
                away_red = $11,
                stats_fetched_at = now(),
                stats_error = NULL,
                updated_at = now()
             WHERE id = $1
            """,
            match_id,
            stats.home_goals,  # type: ignore[attr-defined]
            stats.away_goals,  # type: ignore[attr-defined]
            stats.home_goals_ht,  # type: ignore[attr-defined]
            stats.away_goals_ht,  # type: ignore[attr-defined]
            stats.home_corners,  # type: ignore[attr-defined]
            stats.away_corners,  # type: ignore[attr-defined]
            stats.home_yellow,  # type: ignore[attr-defined]
            stats.away_yellow,  # type: ignore[attr-defined]
            stats.home_red,  # type: ignore[attr-defined]
            stats.away_red,  # type: ignore[attr-defined]
        )


async def mark_stats_error(pool: asyncpg.Pool, match_id: int, error: str) -> None:
    """Отметить неудачную попытку, не помечая матч обработанным."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE matches
               SET stats_attempts = stats_attempts + 1,
                   stats_error = $2,
                   updated_at = now()
             WHERE id = $1
            """,
            match_id,
            error[:500],
        )


async def mark_stats_unavailable(pool: asyncpg.Pool, match_id: int, reason: str) -> None:
    """Источник не хранит статистику по этому матчу — больше не пытаемся.

    Это не сбой сети: ESPN отдаёт boxscore с нулём статистик. Повтор запроса
    вернёт то же самое, поэтому попытки сразу исчерпываются.
    """
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE matches
               SET stats_attempts = $3,
                   stats_error = $2,
                   updated_at = now()
             WHERE id = $1
            """,
            match_id,
            reason[:500],
            MAX_STATS_ATTEMPTS,
        )


async def stats_progress(pool: asyncpg.Pool) -> dict[str, int]:
    """Сколько всего матчей, сколько с статистикой и сколько ждёт."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT count(*) AS total,
                   count(stats_fetched_at) AS done,
                   count(*) FILTER (
                       WHERE stats_fetched_at IS NULL
                         AND stats_attempts < 3
                         AND source_game_id IS NOT NULL
                         AND status = 'finished'
                   ) AS pending,
                   count(*) FILTER (
                       WHERE stats_error IS NOT NULL AND stats_attempts >= 3
                   ) AS failed
              FROM matches
            """
        )
    return {key: int(row[key] or 0) for key in ("total", "done", "pending", "failed")}


async def finished_matches(
    pool: asyncpg.Pool, competition_id: str | None = None
) -> list[asyncpg.Record]:
    """Завершённые матчи со счётом — материал для модели."""
    async with pool.acquire() as conn:
        if competition_id:
            return await conn.fetch(
                """
                SELECT kickoff_utc, home_team, away_team, home_goals, away_goals,
                       home_goals_ht, away_goals_ht, home_corners, away_corners,
                       home_yellow, away_yellow, competition_id, home_xg, away_xg
                  FROM matches
                 WHERE status = 'finished'
                   AND home_goals IS NOT NULL
                   AND away_goals IS NOT NULL
                   AND competition_id = $1
                 ORDER BY kickoff_utc
                """,
                competition_id,
            )
        return await conn.fetch(
            """
            SELECT kickoff_utc, home_team, away_team, home_goals, away_goals,
                   home_goals_ht, away_goals_ht, home_corners, away_corners,
                   home_yellow, away_yellow, competition_id
              FROM matches
             WHERE status = 'finished'
               AND home_goals IS NOT NULL
               AND away_goals IS NOT NULL
             ORDER BY kickoff_utc
            """
        )


async def upcoming_matches(pool: asyncpg.Pool, days: int) -> list[asyncpg.Record]:
    """Запланированные матчи на ближайшие дни (с названием соревнования)."""
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT m.id, m.competition_id, c.name_ru, m.home_team, m.away_team, m.kickoff_utc
              FROM matches m
              JOIN competitions c ON c.id = m.competition_id
             WHERE m.status = 'scheduled'
               AND m.kickoff_utc >= now()
               AND m.kickoff_utc <= now() + $1
             ORDER BY m.kickoff_utc
            """,
            timedelta(days=days),
        )


async def teams_without_venue(pool: asyncpg.Pool, limit: int) -> list[asyncpg.Record]:
    """Команды, для которых ещё не известен город стадиона."""
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT DISTINCT ON (m.home_team)
                   m.home_team AS team, m.source_game_id, c.source_key AS slug
              FROM matches m
              JOIN competitions c ON c.id = m.competition_id
              LEFT JOIN venues v ON v.team = m.home_team
             WHERE v.team IS NULL
               AND m.source_game_id IS NOT NULL
               AND m.status = 'finished'
             ORDER BY m.home_team, m.kickoff_utc DESC
             LIMIT $1
            """,
            limit,
        )


async def upsert_venue(
    pool: asyncpg.Pool,
    team: str,
    city: str | None,
    country: str | None,
    lat: float | None = None,
    lon: float | None = None,
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO venues (team, city, country, lat, lon, updated_at)
            VALUES ($1, $2, $3, $4, $5, now())
            ON CONFLICT (team) DO UPDATE SET
                city = COALESCE(EXCLUDED.city, venues.city),
                country = COALESCE(EXCLUDED.country, venues.country),
                lat = COALESCE(EXCLUDED.lat, venues.lat),
                lon = COALESCE(EXCLUDED.lon, venues.lon),
                updated_at = now()
            """,
            team,
            city,
            country,
            lat,
            lon,
        )


async def venue_coords(pool: asyncpg.Pool, team: str) -> tuple[float, float] | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT lat, lon FROM venues WHERE team = $1 AND lat IS NOT NULL", team
        )
    if row is None:
        return None
    return float(row["lat"]), float(row["lon"])


async def competition_ids(pool: asyncpg.Pool) -> list[str]:
    """Список соревнований, по которым есть матчи со счётом."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT competition_id, count(*) AS matches
              FROM matches
             WHERE status = 'finished' AND home_goals IS NOT NULL
             GROUP BY competition_id
            HAVING count(*) >= 100
             ORDER BY count(*) DESC
            """
        )
    return [row["competition_id"] for row in rows]


async def due_matches(pool: asyncpg.Pool, lead_hours: int) -> list[asyncpg.Record]:
    """Матчи, до которых осталось не больше lead_hours и которые ещё не начались."""
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT m.id, m.competition_id, c.name_ru, m.home_team, m.away_team,
                   m.kickoff_utc
              FROM matches m
              JOIN competitions c ON c.id = m.competition_id
             WHERE m.status = 'scheduled'
               AND m.kickoff_utc > now()
               AND m.kickoff_utc <= now() + $1
             ORDER BY m.kickoff_utc
            """,
            timedelta(hours=lead_hours),
        )


async def active_subscribers(pool: asyncpg.Pool) -> list[asyncpg.Record]:
    """Подписчики с действующей подпиской."""
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT chat_id, username
              FROM subscribers
             WHERE is_active
               AND paid_until IS NOT NULL
               AND paid_until > now()
               -- Без согласия слать нельзя: это обработка персональных данных.
               AND consent_at IS NOT NULL
               -- Человек мог выключить уведомления, оставив доступ.
               AND notifications
             ORDER BY chat_id
            """
        )


async def save_prediction(
    pool: asyncpg.Pool, match_id: int, model_version: str, payload: str
) -> None:
    """Сохранить прогноз (пересчёт того же матча перезаписывает запись)."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO predictions (match_id, model_version, payload)
            VALUES ($1, $2, $3::jsonb)
            ON CONFLICT (match_id, model_version) DO UPDATE SET
                payload = EXCLUDED.payload,
                created_at = now()
            """,
            match_id,
            model_version,
            payload,
        )


async def try_insert_delivery(
    pool: asyncpg.Pool, match_id: int, chat_id: int, status: str, error: str | None = None
) -> bool:
    """Зафиксировать отправку. False — уже было (значит, повторять не надо)."""
    async with pool.acquire() as conn:
        try:
            await conn.execute(
                """
                INSERT INTO deliveries (match_id, chat_id, status, error)
                VALUES ($1, $2, $3, $4)
                """,
                match_id,
                chat_id,
                status,
                error,
            )
        except asyncpg.UniqueViolationError:
            return False
    return True


async def delivery_stats(pool: asyncpg.Pool) -> dict[str, int]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT count(*) FILTER (WHERE status = 'sent') AS sent,
                   count(*) FILTER (WHERE status = 'dry_run') AS dry_run,
                   count(*) FILTER (WHERE status = 'failed') AS failed
              FROM deliveries
            """
        )
    return {key: int(row[key] or 0) for key in ("sent", "dry_run", "failed")}


async def latest_prediction(pool: asyncpg.Pool) -> str | None:
    """Текстовый прогноз по ближайшему матчу — для кнопки «Прогноз на сегодня»."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT m.home_team, m.away_team, m.kickoff_utc
              FROM predictions p
              JOIN matches m ON m.id = p.match_id
             WHERE m.kickoff_utc > now()
             ORDER BY m.kickoff_utc
             LIMIT 1
            """
        )
    if row is None:
        return None
    return "%s — %s\\n%s UTC" % (
        row["home_team"],
        row["away_team"],
        row["kickoff_utc"].strftime("%d.%m %H:%M"),
    )


async def has_active_subscription(pool: asyncpg.Pool, chat_id: int) -> bool:
    """Есть ли у пользователя действующая подписка."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT 1 FROM subscribers
             WHERE chat_id = $1
               AND is_active
               AND paid_until IS NOT NULL
               AND paid_until > now()
            """,
            chat_id,
        )
    return row is not None


# Версия текста согласия. Растёт, если меняется формулировка, и тогда согласие
# запрашивается заново — старое согласие на новый текст не распространяется.
CONSENT_VERSION = "1.0"


async def has_consent(pool: asyncpg.Pool, chat_id: int) -> bool:
    """Дал ли пользователь согласие на текущую редакцию."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT consent_version FROM subscribers WHERE chat_id = $1", chat_id
        )
    return bool(row and row["consent_version"] == CONSENT_VERSION)


async def record_consent(pool: asyncpg.Pool, chat_id: int, username: str | None) -> None:
    """Зафиксировать согласие (создаёт запись, если пользователь новый)."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO subscribers (chat_id, username, consent_version, consent_at, age_confirmed)
            VALUES ($1, $2, $3, now(), TRUE)
            ON CONFLICT (chat_id) DO UPDATE SET
                username = COALESCE(EXCLUDED.username, subscribers.username),
                consent_version = EXCLUDED.consent_version,
                consent_at = now(),
                age_confirmed = TRUE,
                updated_at = now()
            """,
            chat_id,
            username,
            CONSENT_VERSION,
        )


async def subscription_until(pool: asyncpg.Pool, chat_id: int) -> datetime | None:
    """До какого срока действует подписка (None — подписки нет)."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT paid_until FROM subscribers WHERE chat_id = $1", chat_id)
    return row["paid_until"] if row else None


async def admin_summary(pool: asyncpg.Pool) -> dict[str, int]:
    """Сводка для админа: пользователи, подписки, матчи, отправки."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT
              (SELECT count(*) FROM subscribers) AS users,
              (SELECT count(*) FROM subscribers WHERE consent_at IS NOT NULL) AS consented,
              (SELECT count(*) FROM subscribers
                WHERE paid_until IS NOT NULL AND paid_until > now()) AS active_subs,
              (SELECT count(*) FROM matches) AS matches,
              (SELECT count(*) FROM matches
                WHERE status = 'scheduled' AND kickoff_utc > now()) AS upcoming,
              (SELECT count(*) FROM predictions) AS predictions,
              (SELECT count(*) FROM deliveries WHERE status = 'sent') AS sent,
              (SELECT count(*) FROM deliveries WHERE status = 'dry_run') AS dry_run,
              (SELECT count(*) FROM deliveries WHERE status = 'failed') AS failed
            """
        )
    return {key: int(row[key] or 0) for key in row.keys()}


async def recent_subscribers(pool: asyncpg.Pool, limit: int = 10) -> list[asyncpg.Record]:
    """Последние пользователи: кто, когда пришёл, до какого числа подписка."""
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT chat_id, username, consent_at, paid_until
              FROM subscribers
             ORDER BY COALESCE(consent_at, created_at) DESC
             LIMIT $1
            """,
            limit,
        )


async def next_post(pool: asyncpg.Pool) -> asyncpg.Record | None:
    """Следующий пост очереди, который ещё не публиковали."""
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT id, kind, body FROM channel_posts"
            " WHERE published_at IS NULL ORDER BY id LIMIT 1"
        )


async def mark_posted(pool: asyncpg.Pool, post_id: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute("UPDATE channel_posts SET published_at = now() WHERE id = $1", post_id)


async def add_posts(pool: asyncpg.Pool, posts: list[dict]) -> int:
    """Добавить посты, пропуская точные дубликаты текста."""
    added = 0
    async with pool.acquire() as conn:
        for post in posts:
            exists = await conn.fetchval(
                "SELECT 1 FROM channel_posts WHERE body = $1 AND kind = $2",
                post.get("body"),
                post.get("kind", "text"),
            )
            if exists:
                continue
            await conn.execute(
                "INSERT INTO channel_posts (kind, body) VALUES ($1, $2)",
                post.get("kind", "text"),
                post.get("body"),
            )
            added += 1
    return added


async def pending_posts(pool: asyncpg.Pool) -> int:
    async with pool.acquire() as conn:
        return int(
            await conn.fetchval("SELECT count(*) FROM channel_posts WHERE published_at IS NULL")
            or 0
        )


async def log_event(pool: asyncpg.Pool, chat_id: int, name: str, meta: str | None = None) -> None:
    """Записать шаг воронки. Ошибки записи не должны ломать сценарий бота."""
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO events (chat_id, name, meta) VALUES ($1, $2, $3::jsonb)",
            chat_id,
            name,
            meta,
        )


async def funnel(pool: asyncpg.Pool) -> list[asyncpg.Record]:
    """Сколько уникальных пользователей дошло до каждого шага."""
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT name,
                   count(DISTINCT chat_id) AS users,
                   count(*) AS total
              FROM events
             GROUP BY name
             ORDER BY users DESC
            """
        )


async def set_referrer(pool: asyncpg.Pool, chat_id: int, referrer: int) -> bool:
    """Записать, кто пригласил. False — если себя или уже был приглашён."""
    if chat_id == referrer:
        return False
    async with pool.acquire() as conn:
        existing = await conn.fetchval(
            "SELECT referred_by FROM subscribers WHERE chat_id = $1", chat_id
        )
        if existing:
            return False
        await conn.execute(
            """
            INSERT INTO subscribers (chat_id, referred_by, referred_at)
            VALUES ($1, $2, now())
            ON CONFLICT (chat_id) DO UPDATE SET
                referred_by = EXCLUDED.referred_by,
                referred_at = now(),
                updated_at = now()
             WHERE subscribers.referred_by IS NULL
            """,
            chat_id,
            referrer,
        )
    return True


async def grant_days(pool: asyncpg.Pool, chat_id: int, days: int) -> datetime:
    """Продлить подписку на N дней (от текущей даты окончания или от сегодня)."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO subscribers (chat_id, paid_until)
            VALUES ($1, now() + $2)
            ON CONFLICT (chat_id) DO UPDATE SET
                paid_until = GREATEST(coalesce(subscribers.paid_until, now()), now()) + $2,
                updated_at = now()
            RETURNING paid_until
            """,
            chat_id,
            timedelta(days=days),
        )
    return row["paid_until"]


async def referral_bonus(pool: asyncpg.Pool, invited_chat_id: int, days: int = 7) -> int | None:
    """Начислить бонус пригласившему, если приглашённый оплатил подписку.

    Вызывается в момент активации подписки. Возвращает id пригласившего или None.
    """
    async with pool.acquire() as conn:
        referrer = await conn.fetchval(
            "SELECT referred_by FROM subscribers WHERE chat_id = $1 AND referred_by IS NOT NULL",
            invited_chat_id,
        )
    if referrer is None:
        return None
    await grant_days(pool, int(referrer), days)
    return int(referrer)


async def set_source(pool: asyncpg.Pool, chat_id: int, source: str) -> None:
    """Запомнить источник привлечения (?start=ch_<код>)."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO subscribers (chat_id, source)
            VALUES ($1, $2)
            ON CONFLICT (chat_id) DO UPDATE SET
                source = COALESCE(subscribers.source, EXCLUDED.source),
                updated_at = now()
            """,
            chat_id,
            source,
        )


async def start_trial(pool: asyncpg.Pool, chat_id: int, days: int = 3) -> datetime | None:
    """Дать пробный доступ один раз. None — если уже использован."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT trial_used FROM subscribers WHERE chat_id = $1", chat_id)
        if row and row["trial_used"]:
            return None
        result = await conn.fetchrow(
            """
            INSERT INTO subscribers (chat_id, paid_until, trial_used)
            VALUES ($1, now() + $2, TRUE)
            ON CONFLICT (chat_id) DO UPDATE SET
                paid_until = GREATEST(coalesce(subscribers.paid_until, now()), now()) + $2,
                trial_used = TRUE,
                updated_at = now()
            RETURNING paid_until
            """,
            chat_id,
            timedelta(days=days),
        )
    return result["paid_until"]


async def beat(pool: asyncpg.Pool, name: str = "scheduler") -> None:
    """Отметка «бот жив»."""
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO heartbeat (name, updated_at) VALUES ($1, now())
            ON CONFLICT (name) DO UPDATE SET updated_at = now()
            """,
            name,
        )


async def heartbeat_age(pool: asyncpg.Pool, name: str = "scheduler") -> float | None:
    """Сколько секунд назад был пульс. None — пульса не было ни разу."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT extract(epoch FROM (now() - updated_at)) AS age FROM heartbeat WHERE name = $1",
            name,
        )
    return float(row["age"]) if row else None


async def expiring_subscriptions(pool: asyncpg.Pool, hours: int = 24) -> list[int]:
    """Кому напомнить о продлении: подписка кончается в ближайшие N часов."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT s.chat_id
              FROM subscribers s
             WHERE s.paid_until BETWEEN now() AND now() + make_interval(hours => $1)
               AND NOT EXISTS (
                     SELECT 1 FROM events e
                      WHERE e.chat_id = s.chat_id
                        AND e.name = 'renewal_reminder'
                        AND e.created_at > now() - interval '7 days'
                   )
            """,
            hours,
        )
    return [int(row["chat_id"]) for row in rows]


async def ops_summary(pool: asyncpg.Pool) -> dict[str, object]:
    """Сводка для проверки здоровья: пульс, последняя отправка, данные."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT
              (SELECT extract(epoch FROM (now() - updated_at)) FROM heartbeat
                WHERE name = 'scheduler') AS heartbeat_age,
              (SELECT max(created_at) FROM deliveries) AS last_delivery,
              (SELECT count(*) FROM matches
                WHERE kickoff_utc BETWEEN now() AND now() + interval '5 hours') AS due,
              (SELECT count(*) FROM channel_posts WHERE published_at IS NULL) AS pending_posts,
              (SELECT count(*) FROM subscribers WHERE paid_until > now()) AS active
            """
        )
    return {key: row[key] for key in row.keys()}


async def matches_without_referee(pool: asyncpg.Pool, limit: int) -> list[asyncpg.Record]:
    """Завершённые матчи, у которых арбитр ещё не запрашивался."""
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT m.id, m.source_game_id, c.source_key AS espn_slug
              FROM matches m
              JOIN competitions c ON c.id = m.competition_id
             WHERE m.status = 'finished'
               AND m.referee_fetched_at IS NULL
               AND m.source_game_id IS NOT NULL
             ORDER BY m.kickoff_utc DESC
             LIMIT $1
            """,
            limit,
        )


async def save_referee(pool: asyncpg.Pool, match_id: int, name: str | None) -> None:
    """Записать арбитра (даже если его нет — отметка о запросе обязательна)."""
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE matches SET referee = $2, referee_fetched_at = now() WHERE id = $1",
            match_id,
            name,
        )


async def referee_progress(pool: asyncpg.Pool) -> dict[str, int]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT count(*) FILTER (WHERE status = 'finished') AS finished,
                   count(*) FILTER (WHERE referee IS NOT NULL) AS with_referee,
                   count(*) FILTER (WHERE status = 'finished' AND referee_fetched_at IS NOT NULL)
                       AS checked
              FROM matches
            """
        )
    return {key: int(row[key] or 0) for key in row.keys()}


async def set_notifications(pool: asyncpg.Pool, chat_id: int, enabled: bool) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE subscribers SET notifications = $2, updated_at = now() WHERE chat_id = $1",
            chat_id,
            enabled,
        )


async def notifications_state(pool: asyncpg.Pool, chat_id: int) -> bool:
    """Включены ли уведомления. Для новых пользователей — да."""
    async with pool.acquire() as conn:
        value = await conn.fetchval(
            "SELECT notifications FROM subscribers WHERE chat_id = $1", chat_id
        )
    return True if value is None else bool(value)


async def user_predictions(
    pool: asyncpg.Pool, chat_id: int, limit: int = 5
) -> list[asyncpg.Record]:
    """Последние прогнозы, которые человек уже получил."""
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT m.id, m.competition_id, m.home_team, m.away_team, m.kickoff_utc, m.referee,
                   c.name_ru, p.payload
              FROM deliveries d
              JOIN matches m ON m.id = d.match_id
              JOIN competitions c ON c.id = m.competition_id
              LEFT JOIN predictions p ON p.match_id = m.id
             WHERE d.chat_id = $1 AND d.status = 'sent'
             ORDER BY m.kickoff_utc DESC
             LIMIT $2
            """,
            chat_id,
            limit,
        )


async def prediction_payload(pool: asyncpg.Pool, match_id: int) -> str | None:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT payload::text FROM predictions WHERE match_id = $1"
            " ORDER BY created_at DESC LIMIT 1",
            match_id,
        )


async def match_for_forecast(pool: asyncpg.Pool, match_id: int) -> asyncpg.Record | None:
    """Матч по id — для deep-link «открыть этот прогноз»."""
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            """
            SELECT m.id, m.competition_id, m.home_team, m.away_team,
                   m.kickoff_utc, m.referee, c.name_ru
              FROM matches m
              JOIN competitions c ON c.id = m.competition_id
             WHERE m.id = $1
            """,
            match_id,
        )


async def create_payment(pool: asyncpg.Pool, chat_id: int, days: int, amount: int) -> int:
    """Записать начало оплаты. Возвращает id записи."""
    async with pool.acquire() as conn:
        return int(
            await conn.fetchval(
                "INSERT INTO payments (chat_id, days, amount) VALUES ($1, $2, $3) RETURNING id",
                chat_id,
                days,
                amount,
            )
        )


async def fail_payment(pool: asyncpg.Pool, row_id: int, error: str) -> None:
    """Пометить платёж неудачным и сохранить причину.

    Статус pending оставлять нельзя: по нему pay-poll снова и снова спрашивает
    ЮKassa про платёж, которого не существует. Текст ошибки — в error_text,
    чтобы разбор шёл по базе, а не по логам (правило «доказательство — строка»).
    """
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE payments
               SET status = 'failed', error_text = $2, error_at = now()
             WHERE id = $1 AND status = 'pending'
            """,
            row_id,
            error[:500],
        )


async def attach_payment_id(pool: asyncpg.Pool, row_id: int, yookassa_id: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE payments SET yookassa_id = $2 WHERE id = $1", row_id, yookassa_id
        )


async def pending_payments(pool: asyncpg.Pool, limit: int = 50) -> list[asyncpg.Record]:
    """Незакрытые платежи: по ним ещё нужно узнать статус."""
    async with pool.acquire() as conn:
        return await conn.fetch(
            "SELECT id, chat_id, days, amount, yookassa_id FROM payments"
            " WHERE status = 'pending' AND yookassa_id IS NOT NULL"
            " ORDER BY created_at LIMIT $1",
            limit,
        )


async def close_payment(pool: asyncpg.Pool, row_id: int, status: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE payments SET status = $2, paid_at = now() WHERE id = $1",
            row_id,
            status,
        )


async def matches_for_archive(pool: asyncpg.Pool, ids: list[int]) -> list[asyncpg.Record]:
    """Завершённые матчи по списку id — для страниц-архива с результатом."""
    if not ids:
        return []
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT m.id, m.competition_id, m.home_team, m.away_team, m.kickoff_utc, m.referee,
                   m.home_goals, m.away_goals, m.home_corners, m.away_corners,
                   m.home_yellow, m.away_yellow, c.name_ru
              FROM matches m
              JOIN competitions c ON c.id = m.competition_id
             WHERE m.id = ANY($1::bigint[]) AND m.status = 'finished'
            """,
            ids,
        )


async def finished_match_ids_since(pool: asyncpg.Pool, days: int) -> list[int]:
    """Id завершённых матчей за последние N дней, свежие сначала.

    Нужно сборщику страниц: у матча в окне индексации должна быть страница,
    даже если её никогда не создавали (база наполнялась до появления окна).
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id FROM matches
             WHERE status = 'finished'
               AND home_goals IS NOT NULL
               AND kickoff_utc > now() - make_interval(days => $1)
             ORDER BY kickoff_utc DESC
            """,
            days,
        )
    return [int(row["id"]) for row in rows]


async def next_post_for_vk(pool: asyncpg.Pool) -> asyncpg.Record | None:
    """Следующий пост, ещё не опубликованный в ВК."""
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT id, kind, body FROM channel_posts"
            " WHERE vk_published_at IS NULL ORDER BY id LIMIT 1"
        )


async def mark_vk_posted(pool: asyncpg.Pool, post_id: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE channel_posts SET vk_published_at = now() WHERE id = $1", post_id
        )


async def value_alerts_for(pool: asyncpg.Pool, chat_id: int, match_ids: list[int]) -> set[int]:
    """По каким матчам выжимка уже отправлена."""
    if not match_ids:
        return set()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT match_id FROM value_alerts WHERE chat_id = $1 AND match_id = ANY($2::bigint[])",
            chat_id,
            match_ids,
        )
    return {int(row["match_id"]) for row in rows}


async def mark_value_alert(pool: asyncpg.Pool, match_id: int, chat_id: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO value_alerts (match_id, chat_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            match_id,
            chat_id,
        )


async def next_text_post(pool: asyncpg.Pool) -> asyncpg.Record | None:
    """Следующий готовый текстовый пост.

    Нужен как запасной вариант: если первым в очереди стоит прогноз, а матчей
    в окне нет, канал не должен оставаться без публикации.
    """
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT id, kind, body FROM channel_posts"
            " WHERE published_at IS NULL AND kind = 'text' AND body IS NOT NULL"
            " ORDER BY id LIMIT 1"
        )


async def referral_stats(pool: asyncpg.Pool, chat_id: int) -> tuple[int, int, int]:
    """Сколько приглашено, сколько оплатило и сколько дней бонуса начислено."""
    async with pool.acquire() as conn:
        invited = await conn.fetchval(
            "SELECT count(*) FROM subscribers WHERE referred_by = $1", chat_id
        )
        paid = await conn.fetchval(
            "SELECT count(*) FROM subscribers WHERE referred_by = $1 AND paid_until IS NOT NULL",
            chat_id,
        )
        bonuses = await conn.fetchval(
            "SELECT count(*) FROM events WHERE chat_id = $1 AND name = 'referral_bonus'",
            chat_id,
        )
    return int(invited or 0), int(paid or 0), int(bonuses or 0) * 7


async def claim_delivery(pool: asyncpg.Pool, match_id: int, chat_id: int) -> bool:
    """Занять отправку ДО того, как сообщение уйдёт.

    Ключ (матч, чат) уникален, поэтому выиграть может только один процесс.
    Раньше запись создавалась после отправки — и два отправителя (бот и
    таймер) успевали отправить прогноз дважды, а в базе оставалась одна строка.
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO deliveries (match_id, chat_id, status) VALUES ($1, $2, 'sending')"
            " ON CONFLICT DO NOTHING RETURNING id",
            match_id,
            chat_id,
        )
    return row is not None


async def finish_delivery(pool: asyncpg.Pool, match_id: int, chat_id: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE deliveries SET status = 'sent'"
            " WHERE match_id = $1 AND chat_id = $2 AND status = 'sending'",
            match_id,
            chat_id,
        )


async def release_delivery(pool: asyncpg.Pool, match_id: int, chat_id: int) -> None:
    """Снять захват после ошибки — иначе прогноз не уйдёт уже никогда."""
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM deliveries WHERE match_id = $1 AND chat_id = $2 AND status = 'sending'",
            match_id,
            chat_id,
        )


async def partner_by_slug(pool: asyncpg.Pool, slug: str) -> asyncpg.Record | None:
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT slug, name, channel_url, audience, brand_color FROM partners"
            " WHERE slug = $1 AND active",
            slug,
        )


async def partners_list(pool: asyncpg.Pool) -> list[asyncpg.Record]:
    async with pool.acquire() as conn:
        return await conn.fetch(
            "SELECT slug, name, channel_url, audience, brand_color FROM partners"
            " WHERE active ORDER BY created_at"
        )


async def add_partner(
    pool: asyncpg.Pool,
    *,
    slug: str,
    name: str,
    channel_url: str | None = None,
    audience: str | None = None,
    brand_color: str = "#e5320f",
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO partners (slug, name, channel_url, audience, brand_color)"
            " VALUES ($1, $2, $3, $4, $5)"
            " ON CONFLICT (slug) DO UPDATE SET name = EXCLUDED.name,"
            " channel_url = EXCLUDED.channel_url, audience = EXCLUDED.audience,"
            " brand_color = EXCLUDED.brand_color",
            slug,
            name,
            channel_url,
            audience,
            brand_color,
        )


async def add_promo(
    pool: asyncpg.Pool, *, code: str, partner_slug: str | None, days: int, max_uses: int
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO promo_codes (code, partner_slug, days, max_uses)"
            " VALUES ($1, $2, $3, $4)"
            " ON CONFLICT (code) DO UPDATE SET days = EXCLUDED.days,"
            " max_uses = EXCLUDED.max_uses, active = true",
            code.upper(),
            partner_slug,
            days,
            max_uses,
        )


async def redeem_promo(pool: asyncpg.Pool, code: str, chat_id: int) -> tuple[int | None, str]:
    """Погасить промокод. Возвращает (дни, сообщение) или None."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT code, days, max_uses, used_count, active FROM promo_codes"
                " WHERE code = $1 FOR UPDATE",
                code.upper(),
            )
            if row is None:
                return None, "Такого промокода нет."
            if not row["active"]:
                return None, "Промокод больше не действует."
            if row["used_count"] >= row["max_uses"]:
                return None, "Лимит активаций промокода исчерпан."
            used = await conn.fetchrow(
                "SELECT 1 FROM promo_uses WHERE code = $1 AND chat_id = $2",
                row["code"],
                chat_id,
            )
            if used is not None:
                return None, "Вы уже использовали этот промокод."
            await conn.execute(
                "INSERT INTO promo_uses (code, chat_id, days) VALUES ($1, $2, $3)",
                row["code"],
                chat_id,
                row["days"],
            )
            await conn.execute(
                "UPDATE promo_codes SET used_count = used_count + 1 WHERE code = $1",
                row["code"],
            )
    return int(row["days"]), "Промокод активирован."


async def set_email(pool: asyncpg.Pool, chat_id: int, email: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE subscribers SET email = $2, updated_at = now() WHERE chat_id = $1",
            chat_id,
            email,
        )


async def email_for(pool: asyncpg.Pool, chat_id: int) -> str | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT email FROM subscribers WHERE chat_id = $1", chat_id)
    return row["email"] if row and row["email"] else None


async def set_payment_contact(pool: asyncpg.Pool, row_id: int, contact: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute("UPDATE payments SET contact = $2 WHERE id = $1", row_id, contact)


async def team_recent(
    pool: asyncpg.Pool, team: str, limit: int = 10, competition_id: str | None = None
) -> list[asyncpg.Record]:
    """Последние завершённые матчи команды (для формы и серий)."""
    async with pool.acquire() as conn:
        if competition_id:
            return await conn.fetch(
                "SELECT id, competition_id, home_team, away_team, home_goals, away_goals,"
                " home_corners, away_corners, home_yellow, away_yellow, kickoff_utc"
                " FROM matches WHERE status = 'finished' AND home_goals IS NOT NULL"
                " AND (home_team = $1 OR away_team = $1) AND competition_id = $2"
                " ORDER BY kickoff_utc DESC LIMIT $3",
                team,
                competition_id,
                limit,
            )
        return await conn.fetch(
            "SELECT id, competition_id, home_team, away_team, home_goals, away_goals,"
            " home_corners, away_corners, home_yellow, away_yellow, kickoff_utc"
            " FROM matches WHERE status = 'finished' AND home_goals IS NOT NULL"
            " AND (home_team = $1 OR away_team = $1) ORDER BY kickoff_utc DESC LIMIT $2",
            team,
            limit,
        )


async def head_to_head(
    pool: asyncpg.Pool, first: str, second: str, limit: int = 6
) -> list[asyncpg.Record]:
    """Очные встречи: только завершённые, что есть в нашей базе."""
    async with pool.acquire() as conn:
        return await conn.fetch(
            "SELECT id, competition_id, home_team, away_team, home_goals, away_goals, kickoff_utc"
            " FROM matches WHERE status = 'finished' AND home_goals IS NOT NULL"
            " AND ((home_team = $1 AND away_team = $2) OR (home_team = $2 AND away_team = $1))"
            " ORDER BY kickoff_utc DESC LIMIT $3",
            first,
            second,
            limit,
        )
