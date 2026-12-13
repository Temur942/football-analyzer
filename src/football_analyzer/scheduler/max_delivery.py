"""Рассылка прогнозов в MAX: за N часов до матча, один раз на матч и пользователя.

Идемпотентность — через первичный ключ `max_deliveries (match_id, user_id)`:
повторный проход или перезапуск бота не пришлют прогноз дважды.

Лимит MAX — 5 запросов в секунду, поэтому между отправками пауза 0,25 с.
Пробный доступ: первые 3 дня с момента регистрации, дальше только оплата.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import asyncpg

from football_analyzer.analysis.forecast import CUP_PREFIXES, build_forecast, render_text
from football_analyzer.analysis.service import fit_all_models
from football_analyzer.storage import db

log = logging.getLogger("max_delivery")

SendFunc = Callable[[int, str], Awaitable[None]]
TRIAL_DAYS = 3
PAUSE_SECONDS = 0.25


async def recipients(pool: asyncpg.Pool) -> list[int]:
    """Кому можно слать: согласие есть, подписка жива или пробный период идёт."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT chat_id FROM max_users
             WHERE consent_at IS NOT NULL
               AND (paid_until > now()
                    OR created_at > now() - make_interval(days => $1))
             ORDER BY chat_id
            """,
            TRIAL_DAYS,
        )
    return [int(r["chat_id"]) for r in rows]


async def already_sent(pool: asyncpg.Pool, match_id: int, user_id: int) -> bool:
    async with pool.acquire() as conn:
        row = await conn.fetchval(
            "SELECT 1 FROM max_deliveries WHERE match_id = $1 AND user_id = $2",
            match_id,
            user_id,
        )
    return row is not None


async def journal(pool: asyncpg.Pool, match_id: int, user_id: int, status: str,
                  error: str | None = None) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO max_deliveries (match_id, user_id, status, error)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (match_id, user_id) DO UPDATE
               SET status = EXCLUDED.status, error = EXCLUDED.error
            """,
            match_id,
            user_id,
            status,
            error,
        )


async def deliver_due(pool: asyncpg.Pool, send: SendFunc, lead_hours: int = 5,
                      max_matches: int = 50) -> dict[str, int]:
    """Разослать прогнозы по матчам в окне «за lead_hours»."""
    stats = {"matches": 0, "sent": 0, "skipped": 0, "failed": 0}
    chats = await recipients(pool)
    if not chats:
        return stats
    rows = (await db.due_matches(pool, lead_hours))[:max_matches]
    if not rows:
        return stats

    model = await fit_all_models(pool)
    for row in rows:
        competition_id = row["competition_id"]
        rates = model if competition_id.startswith(CUP_PREFIXES) else \
            model.league_rates.get(competition_id)
        if rates is None or model.team_league.get(row["home_team"]) is None or \
                model.team_league.get(row["away_team"]) is None:
            stats["skipped"] += 1
            continue
        forecast = build_forecast(
            rates,  # type: ignore[arg-type]
            competition_id=competition_id,
            home_team=row["home_team"],
            away_team=row["away_team"],
            kickoff_utc=row["kickoff_utc"],
        )
        text = render_text(forecast, row["name_ru"])
        stats["matches"] += 1
        for chat_id in chats:
            if await already_sent(pool, row["id"], chat_id):
                continue
            try:
                await send(chat_id, text)
                await journal(pool, row["id"], chat_id, "sent")
                stats["sent"] += 1
            except Exception as exc:  # noqa: BLE001
                log.warning("MAX: отправка матча %s пользователю %s не удалась: %s",
                            row["id"], chat_id, exc)
                await journal(pool, row["id"], chat_id, "failed", str(exc)[:300])
                stats["failed"] += 1
            await asyncio.sleep(PAUSE_SECONDS)
    return stats


async def delivery_loop(pool: asyncpg.Pool, send: SendFunc,
                        interval_seconds: int = 600) -> None:
    """Фоновый цикл: раз в 10 минут проверяем окно и рассылаем."""
    while True:
        try:
            stats = await deliver_due(pool, send)
            if stats["sent"] or stats["failed"]:
                log.info("MAX-рассылка: матчей %d, отправлено %d, ошибок %d",
                         stats["matches"], stats["sent"], stats["failed"])
        except Exception:  # noqa: BLE001
            log.exception("MAX: проход рассылки упал")
        await asyncio.sleep(interval_seconds)
