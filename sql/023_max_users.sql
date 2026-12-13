-- =============================================================================
-- football-analyzer — пользователи MAX (023).
--
-- Отдельная таблица, а не строка в subscribers: там chat_id — первичный ключ,
-- и числовой id из MAX мог бы совпасть с телеграмным (перезапись чужой
-- подписки). Пока MAX идёт как второй канал, его аудитория живёт здесь;
-- объединение — отдельной миграцией, когда Telegram выключим.
-- =============================================================================

CREATE TABLE IF NOT EXISTS max_users (
    chat_id     BIGINT PRIMARY KEY,
    name        TEXT,
    consent_at  TIMESTAMPTZ,
    paid_until  TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_max_users_paid ON max_users (paid_until);
