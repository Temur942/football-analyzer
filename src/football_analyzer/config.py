"""Типизированные настройки приложения.

Правила проекта:
- секреты только в .env.local / переменных окружения, в коде их нет;
- при старте на проде пустой BOT_TOKEN — это ошибка, а не «ну ладно».
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env.local", PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = Field(default="local", description="local | stage | prod")

    bot_token: str = Field(default="", description="токен Telegram-бота")
    bot_admin_ids: str = Field(default="", description="ID админов через запятую")
    # MAX (max.ru): основной мессенджер с 14.12.2026. Telegram живёт только через
    # амстердамский узел туннеля, поэтому бот переезжает в MAX.
    # Токен выдаёт business.max.ru → Чат-боты → Настройки.
    max_bot_token: str = Field(default="", description="токен бота MAX")
    max_api_url: str = Field(
        default="https://botapi.max.ru",
        description="база API MAX (platform-api2 требует сертификат Минцифры)",
    )
    max_admin_ids: str = Field(default="", description="ID админов MAX через запятую")
    # Строковый id бота в MAX (вид id0..._bot), нужен для ссылок на бота.
    max_id: str = Field(default="", description="id бота MAX для ссылок")
    # Закрытая бета: пускаем только админов и подписчиков. Выключить, когда
    # оплата заработает и бот откроется всем.
    closed_beta: bool = True
    # Канал для публикаций. Приватный канал задаётся числовым id (-100...).
    # Пустое значение = автопубликация выключена.
    channel_id: str = ""
    # Публикация в ВК: id сообщества и токен с правами на записи.
    vk_group_id: str = ""
    vk_token: str = ""

    # PostgreSQL на сервере (решение заказчика). Секрет: только .env.local или
    # EnvironmentFile systemd, в git не попадает.
    database_url: str = Field(default="")

    forecast_lead_hours: int = Field(default=5, ge=1, le=72)
    scheduler_tick_seconds: int = Field(default=60, ge=10, le=3600)

    weather_api_url: str = Field(default="https://api.open-meteo.com/v1/forecast")
    weather_api_key: str = Field(default="")
    http_timeout_seconds: int = Field(default=15, ge=1, le=120)

    log_level: str = Field(default="INFO")

    # --- ЮKassa: подписка ---
    # Аварийный флаг: приём платежей остановлен (магазин на паузе).
    payments_paused: bool = False
    # Фискальный чек 54-ФЗ: магазин ИП без чека платёж не примет.
    yookassa_receipt: bool = True
    yookassa_tax_system: int | None = None
    yookassa_shop_id: str = ""
    yookassa_secret_key: str = ""
    yookassa_return_url: str = "https://max.ru/id021904477296_3_bot"

    # --- Подписка ---
    subscription_price_rub: int = Field(default=499, ge=0)
    subscription_days: int = Field(default=30, ge=1, le=365)

    # --- Рассылка ---
    # True — считать и писать в журнал, но не отправлять (нужно, пока нет
    # доступа к Telegram). False — реальная отправка.
    delivery_dry_run: bool = True

    cost_prices: str = Field(default="config/prices.json")
    cost_ledger: str = Field(default="var/cost-ledger.sqlite3")
    budget_max_per_run_rub: float = Field(default=0.0, ge=0)
    budget_max_per_day_rub: float = Field(default=0.0, ge=0)

    @field_validator("app_env")
    @classmethod
    def _known_env(cls, value: str) -> str:
        allowed = {"local", "stage", "prod"}
        if value not in allowed:
            raise ValueError("app_env должен быть одним из %s" % sorted(allowed))
        return value

    @property
    def is_prod(self) -> bool:
        return self.app_env == "prod"

    @property
    def admin_ids(self) -> list[int]:
        result: list[int] = []
        for chunk in self.bot_admin_ids.replace(";", ",").split(","):
            chunk = chunk.strip()
            if chunk.isdigit():
                result.append(int(chunk))
        return result

    def resolve(self, relative: str) -> Path:
        """Путь из настроек → абсолютный путь (относительные считаются от корня)."""
        path = Path(relative)
        return path if path.is_absolute() else PROJECT_ROOT / path

    @property
    def yookassa_configured(self) -> bool:
        return bool(self.yookassa_shop_id and self.yookassa_secret_key)

    def require_yookassa(self) -> tuple[str, str]:
        """shopId и секрет. Без них оплату принимать нельзя."""
        if not self.yookassa_configured:
            raise RuntimeError(
                "ЮKassa не настроена: задайте YOOKASSA_SHOP_ID и YOOKASSA_SECRET_KEY "
                "в .env.local (локально) или /etc/football-analyzer/stage.env (сервер)."
            )
        return self.yookassa_shop_id, self.yookassa_secret_key

    def require_database_url(self) -> str:
        if not self.database_url:
            raise RuntimeError(
                "DATABASE_URL не задан: без базы расписание некуда писать. "
                "Заполните .env.local (см. .env.example) или EnvironmentFile systemd."
            )
        return self.database_url

    def require_bot_token(self) -> str:
        if not self.bot_token:
            raise RuntimeError(
                "BOT_TOKEN не задан. Для %s это ошибка запуска: заполните "
                ".env.local локально или /etc/football-analyzer/stage.env на сервере "
                "(см. .env.example)." % self.app_env
            )
        return self.bot_token


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
