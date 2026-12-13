"""Бот MAX (max.ru) — основной канал с 14.12.2026.

Почему отдельный файл, а не адаптер к aiogram: Telegram у заказчика живёт
только через туннель на амстердамский сервер, и он его выключает. Логика
прогноза общая (analysis.*), различается только транспорт: у aiogram —
роутеры и InlineKeyboard, у aiomax — Bot с обработчиками и KeyboardBuilder.

Запуск: systemd-юнит football-max.service (stage), команда
    python -m football_analyzer.bot.max_app
"""

from __future__ import annotations

import asyncio
import logging
import re

import aiohttp
import asyncpg
from aiomax import Bot, Callback, CommandContext, Message, buttons

from football_analyzer.analysis.forecast import CUP_PREFIXES, build_forecast, render_text
from football_analyzer.analysis.service import fit_all_models
from football_analyzer.config import get_settings
from football_analyzer.payments.yookassa import build_receipt, create_payment, fetch_payment
from football_analyzer.scheduler.max_delivery import delivery_loop
from football_analyzer.storage import db

log = logging.getLogger("max_app")

BOT_LINK = "https://max.ru/%s"
SITE = "https://footballinho.ru"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")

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

CONSENT_NO = "Понял. Ничего присылать не буду. Если передумаете — /start."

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
    "Первые 3 дня бесплатно, без автопродления. Оплата картой или СБП. "
    "Чек приходит на email по 54-ФЗ."
)

TARIFF_PRICES = {7: 149, 30: 499, 90: 1199}

PAUSE_TEXT = (
    "<b>Оплата временно недоступна</b>\n\n"
    "Платёжный сервис приостановил приём платежей. Действующие подписки работают, "
    "автопродления нет. Вопросы — через этот бот."
)

# Кто ждёт ввода email: user_id -> срок подписки в днях.
PENDING_EMAIL: dict[int, int] = {}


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
            "SELECT chat_id, name, email, consent_at, paid_until"
            " FROM max_users WHERE chat_id = $1",
            chat_id,
        )


async def set_consent(pool: asyncpg.Pool, chat_id: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE max_users SET consent_at = now(), updated_at = now() WHERE chat_id = $1",
            chat_id,
        )


async def set_email(pool: asyncpg.Pool, chat_id: int, email: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE max_users SET email = $2, updated_at = now() WHERE chat_id = $1",
            chat_id,
            email,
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


def tariffs_menu() -> buttons.KeyboardBuilder:
    kb = buttons.KeyboardBuilder()
    for days, price in TARIFF_PRICES.items():
        kb.row(buttons.CallbackButton("%d дней — %d ₽" % (days, price), "buy:%d" % days))
    kb.row(buttons.CallbackButton("⬅️ Назад", "menu"))
    return kb


async def send_forecasts(bot: Bot, chat_id: int) -> int:
    """Прогнозы на ближайшие матчи — тот же расчёт, что в Telegram."""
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


async def create_order(bot: Bot, pool: asyncpg.Pool, user_id: int, days: int,
                       email: str) -> str | None:
    """Создать платёж ЮKassa и вернуть ссылку. Ошибка остаётся в базе."""
    settings = get_settings()
    price = TARIFF_PRICES[days]
    async with pool.acquire() as conn:
        row_id = await conn.fetchval(
            "INSERT INTO max_payments (user_id, days, amount) VALUES ($1, $2, $3) RETURNING id",
            user_id,
            days,
            price,
        )
    try:
        receipt = build_receipt(email, price, days, settings.yookassa_tax_system)
        async with aiohttp.ClientSession() as session:
            data = await create_payment(
                session,
                shop_id=settings.yookassa_shop_id or "",
                secret_key=settings.yookassa_secret_key or "",
                amount_rub=price,
                description="Футболиньо MAX: подписка %d дней" % days,
                return_url=settings.yookassa_return_url or "https://footballizator.ru",
                chat_id=user_id,
                days=days,
                receipt=receipt,
            )
        url = (data.get("confirmation") or {}).get("confirmation_url")
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE max_payments SET yookassa_id = $2 WHERE id = $1",
                row_id,
                str(data.get("id") or ""),
            )
        return str(url) if url else None
    except Exception as exc:  # noqa: BLE001
        log.exception("MAX: не удалось создать платёж (строка %s): %s", row_id, exc)
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE max_payments SET status = 'failed', error_text = $2 WHERE id = $1",
                row_id,
                str(exc)[:500],
            )
        return None


async def poll_payments(pool: asyncpg.Pool) -> None:
    """Дожать незакрытые платежи: подтверждение оплаты не теряется."""
    settings = get_settings()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, user_id, days, yookassa_id FROM max_payments"
            " WHERE status = 'pending' AND yookassa_id IS NOT NULL"
        )
    for row in rows:
        try:
            async with aiohttp.ClientSession() as session:
                data = await fetch_payment(
                    session,
                    shop_id=settings.yookassa_shop_id or "",
                    secret_key=settings.yookassa_secret_key or "",
                    payment_id=str(row["yookassa_id"]),
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("MAX: статус платежа %s не получен: %s", row["id"], exc)
            continue
        status = str(data.get("status") or "")
        if status == "succeeded":
            async with pool.acquire() as conn, conn.transaction():
                await conn.execute(
                    "UPDATE max_payments SET status = 'succeeded', paid_at = now() WHERE id = $1",
                    row["id"],
                )
                await conn.execute(
                    """
                    UPDATE max_users
                       SET paid_until = GREATEST(COALESCE(paid_until, now()), now())
                                      + make_interval(days => $2),
                           updated_at = now()
                     WHERE chat_id = $1
                    """,
                    row["user_id"],
                    row["days"],
                )
            log.info("MAX: платёж %s оплачен, +%d дней пользователю %s",
                     row["id"], row["days"], row["user_id"])
        elif status == "canceled":
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE max_payments SET status = 'canceled' WHERE id = $1", row["id"])


async def payment_loop(pool: asyncpg.Pool) -> None:
    while True:
        try:
            await poll_payments(pool)
        except Exception:  # noqa: BLE001
            log.exception("MAX: проход по платежам упал")
        await asyncio.sleep(120)


def build_app() -> Bot:
    settings = get_settings()
    if not settings.max_bot_token:
        raise RuntimeError("MAX_BOT_TOKEN пуст: добавьте токен в .env.local")
    bot = Bot(settings.max_bot_token, default_format="html", api_url=settings.max_api_url)
    bot.pool = None  # заполняется в on_ready

    @bot.on_ready()
    async def on_ready() -> None:
        me = await bot.get_me()
        bot.pool = await db.connect(settings.require_database_url())

        async def send_to(chat_id: int, text: str) -> None:
            await bot.send_message(text, user_id=chat_id, format="html")

        asyncio.create_task(payment_loop(bot.pool))
        asyncio.create_task(delivery_loop(bot.pool, send_to))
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
            await cb.send(CONSENT_OK, keyboard=main_menu())
            return
        if payload == "consent_no":
            await cb.answer(notification="Хорошо")
            await cb.send(CONSENT_NO)
            return
        if not row or not row["consent_at"]:
            await cb.answer(notification="Сначала согласие")
            await cb.send(WELCOME, keyboard=consent_menu())
            return
        if payload == "menu":
            await cb.answer(notification="Меню")
            await cb.send("Что посчитать?", keyboard=main_menu())
            return
        if payload == "today":
            await cb.answer(notification="Считаю прогнозы…")
            await send_forecasts(bot, chat_id)
            return
        if payload == "tariffs":
            await cb.answer(notification="Тарифы")
            if get_settings().payments_paused:
                await cb.send(PAUSE_TEXT, keyboard=tariffs_menu())
                return
            await cb.send(TARIFFS, keyboard=tariffs_menu())
            return
        if payload.startswith("buy:"):
            if get_settings().payments_paused:
                await cb.answer(notification="Оплата приостановлена")
                await cb.send(PAUSE_TEXT, keyboard=main_menu())
                return
            days = int(payload.split(":", 1)[1])
            if days not in TARIFF_PRICES:
                await cb.answer(notification="Неизвестный тариф")
                return
            email = row["email"]
            if not email:
                PENDING_EMAIL[chat_id] = days
                await cb.answer(notification="Нужен email для чека")
                await cb.send(
                    "Для чека по 54-ФЗ нужен email. Пришлите адрес — сразу создам "
                    "заказ на <b>%d дней за %d ₽</b>." % (days, TARIFF_PRICES[days]),
                    keyboard=main_menu())
                return
            await cb.answer(notification="Создаю заказ…")
            url = await create_order(bot, bot.pool, chat_id, days, email)
            if not url:
                await cb.send("Не получилось создать платёж. Попробуйте через минуту "
                              "или напишите @khid71.", keyboard=main_menu())
                return
            kb = buttons.KeyboardBuilder()
            kb.row(buttons.LinkButton("💳 Оплатить %d ₽" % TARIFF_PRICES[days], url))
            kb.row(buttons.CallbackButton("⬅️ Меню", "menu"))
            await cb.send(
                "Заказ на <b>%d дней</b> создан. Оплата — по кнопке ниже, чек придёт "
                "на %s. Доступ включится автоматически в течение пары минут."
                % (days, email),
                keyboard=kb)
            return
        if payload == "about":
            await cb.answer(notification="О проекте")
            await cb.send(ABOUT, keyboard=main_menu())
            return
        if payload == "status":
            await cb.answer(notification="Ваша подписка")
            paid = row["paid_until"]
            text = ("Подписка активна до %s" % paid.strftime("%d.%m.%Y %H:%M")) if paid else \
                "Подписки нет. Первые 3 дня бесплатно — нажмите «Тарифы»."
            await cb.send(text, keyboard=main_menu())
            return
        await cb.answer(notification="Не понял кнопку")

    @bot.on_message()
    async def on_message(msg: Message) -> None:
        if msg.sender is None:
            return
        chat_id = msg.sender.user_id
        await upsert_user(bot.pool, chat_id, msg.sender.name or "")
        text = (msg.body.text or "").strip() if msg.body else ""

        days = PENDING_EMAIL.get(chat_id)
        if days and EMAIL_RE.match(text):
            PENDING_EMAIL.pop(chat_id, None)
            await set_email(bot.pool, chat_id, text)
            url = await create_order(bot, bot.pool, chat_id, days, text)
            if not url:
                await msg.send("Не получилось создать платёж. Попробуйте через минуту.")
                return
            kb = buttons.KeyboardBuilder()
            kb.row(buttons.LinkButton("💳 Оплатить %d ₽" % TARIFF_PRICES[days], url))
            kb.row(buttons.CallbackButton("⬅️ Меню", "menu"))
            await msg.send("Заказ на <b>%d дней</b> создан. Чек придёт на %s."
                           % (days, text), keyboard=kb)
            return
        if days:
            await msg.send("Не похоже на email. Пришлите адрес вида name@mail.ru — "
                           "на него придёт чек.")
            return

        await msg.send("Я понимаю команды и кнопки. Начните с /start.", keyboard=main_menu())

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
