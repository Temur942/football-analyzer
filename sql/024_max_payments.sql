-- =============================================================================
-- football-analyzer — оплаты в MAX (024).
--
-- Отдельные таблицы, а не строки в payments: там chat_id — ключ телеграмной
-- аудитории, и числовой id MAX мог бы совпасть. Пока каналы живут параллельно,
-- деньги MAX считаются здесь; при выключении Telegram таблицы объединим.
-- =============================================================================

ALTER TABLE max_users ADD COLUMN IF NOT EXISTS email TEXT;

CREATE TABLE IF NOT EXISTS max_payments (
    id          BIGSERIAL PRIMARY KEY,
    user_id     BIGINT      NOT NULL,
    days        INTEGER     NOT NULL,
    amount      NUMERIC(10, 2) NOT NULL,
    yookassa_id TEXT UNIQUE,
    status      TEXT        NOT NULL DEFAULT 'pending',
    error_text  TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    paid_at     TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_max_payments_status ON max_payments (status, created_at);
CREATE INDEX IF NOT EXISTS idx_max_payments_user ON max_payments (user_id);
