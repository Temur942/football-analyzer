"""ЮKassa: создание платежа и проверка статуса.

Используем только два метода API: создание платежа и чтение его статуса.
Webhook не нужен: бот сам опрашивает незакрытые платежи раз в две минуты,
поэтому оплата не потеряется, даже если ответ пришёл позже или сервер
перезапускался.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

import aiohttp
from aiohttp import BasicAuth

log = logging.getLogger(__name__)

API_URL = "https://api.yookassa.ru/v3/payments"


class YooKassaError(RuntimeError):
    """Ошибка платёжного сервиса с понятным текстом для лога."""


def describe_error(status: int, data: dict[str, Any] | None) -> str:
    """Короткий и однозначный текст ошибки API для лога и таблицы платежей.

    Нужен, чтобы причина неудачи читалась без похода в логи: «HTTP 400,
    invalid_request, Receipt is missing» сразу говорит, что чинить.
    """
    payload = data or {}
    parts = ["HTTP %d" % status]
    code = str(payload.get("code") or "").strip()
    description = str(payload.get("description") or "").strip()
    if code:
        parts.append(code)
    if description:
        parts.append(description)
    return ", ".join(parts)


def _auth(shop_id: str, secret_key: str) -> BasicAuth:
    return BasicAuth(shop_id, secret_key, encoding="utf-8")


async def create_payment(
    session: aiohttp.ClientSession,
    *,
    shop_id: str,
    secret_key: str,
    amount_rub: int,
    description: str,
    return_url: str,
    chat_id: int,
    days: int,
    receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Создать платёж. Возвращает ответ ЮKassa (id и confirmation_url)."""
    payload = {
        "amount": {"value": "%d.00" % amount_rub, "currency": "RUB"},
        "capture": True,
        "confirmation": {"type": "redirect", "return_url": return_url},
        "description": description,
        "metadata": {"chat_id": str(chat_id), "days": str(days)},
    }
    if receipt:
        payload["receipt"] = receipt
    headers = {"Idempotence-Key": str(uuid.uuid4()), "Content-Type": "application/json"}
    async with session.post(
        API_URL, json=payload, headers=headers, auth=_auth(shop_id, secret_key)
    ) as response:
        data = await response.json(content_type=None)
        if response.status >= 300:
            raise YooKassaError("создание платежа: " + describe_error(response.status, data))
        return data


async def fetch_payment(
    session: aiohttp.ClientSession,
    *,
    shop_id: str,
    secret_key: str,
    payment_id: str,
) -> dict[str, Any]:
    """Узнать текущий статус платежа."""
    async with session.get(
        "%s/%s" % (API_URL, payment_id), auth=_auth(shop_id, secret_key)
    ) as response:
        data = await response.json(content_type=None)
        if response.status >= 300:
            raise YooKassaError("статус платежа: " + describe_error(response.status, data))
        return data


def build_receipt(
    email: str, amount_rub: int, days: int, tax_system: int | None = None
) -> dict[str, Any]:
    """Чек 54-ФЗ для магазина ИП.

    Без этого блока ЮKassa отвечает «Receipt is missing or illegal». НДС не
    начисляется (код 1), предмет расчёта — услуга, оплата полная.
    """
    receipt: dict[str, Any] = {
        "customer": {"email": email},
        "items": [
            {
                "description": "Подписка FOOTBALLINHO, %d дней" % days,
                "quantity": "1.00",
                "amount": {"value": "%d.00" % amount_rub, "currency": "RUB"},
                "vat_code": 1,
                "payment_mode": "full_payment",
                "payment_subject": "service",
            }
        ],
    }
    if tax_system:
        receipt["tax_system_code"] = tax_system
    return receipt
