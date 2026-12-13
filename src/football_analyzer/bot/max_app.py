"""Бот MAX (max.ru) — основной канал с 14.12.2026.

Почему отдельный файл, а не адаптер к aiogram: Telegram у заказчика живёт
только через туннель на амстердамский сервер, и он его выключает. Логика
прогноза общая (analysis.*), различается только транспорт: у aiogram —
роутеры и InlineKeyboard, у aiomax — Bot с обработчиками и KeyboardBuilder.

Запуск (long polling, как у Telegram-бота):
    python -m football_analyzer.bot.max_app
"""

from __future__ import annotations

import asyncio
import logging

import asyncpg
from aiomax import Bot, Callback, CommandContext, Message, buttons

from football_analyzer.analysis.forecast import CUP_PREFIXES, build_forecast, render_text
from football_analyzer.analysis.service import fit_all_models
from football_analyzer.config import get_settings
from football_analyzer.storage import db

log = logging.getLogger("max_app")

BOT_LINK = "https://max.ru/%s"
SITE = "https://footballinho.ru"

WELCOME = (
    "<b>Футболиньо</b> — математический анализ футбольных матчей.\n\n"
    "Считаю вероятности локально: исходы, тоталы, счёт, голы команд, углы и карточки. "
    "Без «экспертных мнений» — только модель.\n\n"
    "Сайт: %s\n\n"
    "Прежде чем продолжить: бот обрабатывает ваш идентификатор в мессенджере и "
    "присылает прогнозы. Согласны?" % SITE
)

CONSENT_OK = (
    "Спасибо. Теперь доступны прогнозы — нажмите «Прогнозы на сегодня».\n\n"
    "Подписка: 149 ₽ за 7 дней, 499 ₽ за 30, 1199 ₽ за 90. Первые 3 дня бесплатно."
)

CONSENT_NO = (
    "Понял. Ничего присылать не буду. Если передумаете — /start."
)

ABOUT = (
    "<b>Как считаются вероятности</b>\n\n"
    "Пуассон с поправкой Диксона–Коулза: сила атаки и защиты команд, затухание "
    "старости матчей, сшивка силы лиг для еврокубков. Углы и карточки — отдельный "
    "Пуассон по ожидаемым значениям.\n\n"
    "Точность публикую на сайте: %s/accuracy\n"
    "18+" % SITE
)

TARIFFS = (
    "<b>Тарифы</b>\n\n"
    "7 дней — <b>149 ₽</b>\n"
    "30 дней — <b>499 ₽</b>\n"
    "90 дней — <b>1199 ₽</b>\n\n"
    "Первые 3 дня бесплатно, без автопродления. Оплата картой или СБП."
)


async def upsert_user(pool: asyncpg.Pool, chat_id: int, name: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO max_users (chat_id, name) VALUES ($1, $2)
            ON CONFLICT (chat_id) DO UPDATE SET name = EXCLUDED.name, updated_at = now()
            """,
            chat_id,
            name,
        )


async def user_row(pool: asyncpg.Pool, chat_id: int) -> asyncpg.Record | None:
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT chat_id, name, consent_at, paid_until FROM max_users WHERE chat_id = $1",
            chat_id,
        )


async def set_consent(pool: asyncpg.Pool, chat_id: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE max_users SET consent_at = now(), updated_at = now() WHERE chat_id = $1",
            chat_id,
        )


def main_menu() -> buttons.KeyboardBuilder:
    kb = buttons.KeyboardBuilder()
    kb.row(buttons.CallbackButton("⚽ Прогнозы на сегодня", "today"))
    kb.row(buttons.CallbackButton("💳 Тарифы", "tariffs"),
           buttons.CallbackButton("📄 Моя подписка", "status"))
    kb.row(buttons.LinkButton("🌐 Сайт", SITE),
           buttons.CallbackButton("ℹ️ О проекте", "about"))
    return kb


def consent_menu() -> buttons.KeyboardBuilder:
    kb = buttons.KeyboardBuilder()
    kb.row(buttons.CallbackButton("✅ Согласен", "consent_yes"),
           buttons.CallbackButton("❌ Нет", "consent_no"))
    return kb


async def send_forecasts(bot: Bot, chat_id: int) -> int:
    """Прогнозы на ближайшие матчи — те же, что в Telegram, но через MAX."""
    pool = await db.connect(get_settings().require_database_url())
    try:
        rows = await db.upcoming_matches(pool, 3)
        if not rows:
            await bot.send_message("На ближайшие дни матчей нет. Загляните позже.",
                                   user_id=chat_id, keyboard=main_menu())
            return 0
        model = await fit_all_models(pool)
    finally:
        await pool.close()

    sent = 0
    for row in rows:
        competition_id = row["competition_id"]
        rates = model if competition_id.startswith(CUP_PREFIXES) else \
            model.league_rates.get(competition_id)
        if rates is None:
            continue
        if model.team_league.get(row["home_team"]) is None or \
                model.team_league.get(row["away_team"]) is None:
            continue
        forecast = build_forecast(
            rates,  # type: ignore[arg-type]
            competition_id=competition_id,
            home_team=row["home_team"],
            away_team=row["away_team"],
            kickoff_utc=row["kickoff_utc"],
        )
        await bot.send_message(render_text(forecast, row["name_ru"]), user_id=chat_id,
                               format="html", keyboard=main_menu())
        sent += 1
        if sent >= 3:
            break
    if sent == 0:
        await bot.send_message(
            "По ближайшим матчам пока не хватает истории для расчёта.",
            user_id=chat_id, keyboard=main_menu())
    return sent


def build_app() -> Bot:
    settings = get_settings()
    if not settings.max_bot_token:
        raise RuntimeError("MAX_BOT_TOKEN пуст: добавьте токен в .env.local")
    bot = Bot(settings.max_bot_token, default_format="html", api_url=settings.max_api_url)

    @bot.on_ready()
    async def on_ready() -> None:
        me = await bot.get_me()
        bot.pool = await db.connect(settings.require_database_url())
        log.info("MAX: бот @%s, id %s", me.username, me.user_id)

    @bot.on_command("start")
    async def on_start(ctx: CommandContext) -> None:
        await upsert_user(bot.pool, ctx.sender.user_id, ctx.sender.name or "")
        row = await user_row(bot.pool, ctx.sender.user_id)
        if row and row["consent_at"]:
            await ctx.send("С возвращением. Что посчитать?", keyboard=main_menu())
            return
        await ctx.send(WELCOME, keyboard=consent_menu())

    @bot.on_button_callback()
    async def on_callback(cb: Callback) -> None:
        payload = (cb.payload or "").strip()
        chat_id = cb.user.user_id
        await upsert_user(bot.pool, chat_id, cb.user.name or "")
        row = await user_row(bot.pool, chat_id)

        if payload == "consent_yes":
            await set_consent(bot.pool, chat_id)
            await cb.answer(notification="Согласие получено")
            await cb.send(CONSENT_OK, keyboard=main_menu(), format="html")
            return
        if payload == "consent_no":
            await cb.answer(notification="Хорошо")
            await cb.send(CONSENT_NO)
            return
        if not row or not row["consent_at"]:
            await cb.answer(notification="Сначала согласие")
            await cb.send(WELCOME, keyboard=consent_menu(), format="html")
            return
        if payload == "today":
            await cb.answer(notification="Считаю прогнозы…")
            await send_forecasts(bot, chat_id)
            return
        if payload == "tariffs":
            await cb.answer(notification="Тарифы")
            await cb.send(TARIFFS, keyboard=main_menu(), format="html")
            return
        if payload == "about":
            await cb.answer(notification="О проекте")
            await cb.send(ABOUT, keyboard=main_menu(), format="html")
            return
        if payload == "status":
            await cb.answer(notification="Ваша подписка")
            paid = row["paid_until"]
            text = ("Подписка активна до %s" % paid.strftime("%d.%m.%Y")) if paid else \
                "Подписки нет. Первые 3 дня бесплатно — нажмите «Тарифы»."
            await cb.send(text, keyboard=main_menu())
            return
        await cb.answer(notification="Не понял кнопку")

    @bot.on_message()
    async def on_message(msg: Message) -> None:
        await upsert_user(bot.pool, msg.sender.user_id, msg.sender.name or "")
        await msg.send("Я понимаю команды и кнопки. Начните с /start.",
                       keyboard=main_menu())

    return bot


async def run() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    bot = build_app()
    await bot.start_polling()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
