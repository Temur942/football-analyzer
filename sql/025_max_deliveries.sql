-- =============================================================================
-- football-analyzer — журнал отправок в MAX (025).
--
-- Зачем отдельно от deliveries: там ключ (match_id, chat_id) с телеграмными
-- id. Здесь ключ (match_id, user_id) из MAX. Первичный ключ даёт идемпотентность:
-- повторный проход, перезапуск или два процесса не пришлют прогноз дважды.
-- =============================================================================

CREATE TABLE IF NOT EXISTS max_deliveries (
    match_id   BIGINT      NOT NULL REFERENCES matches(id),
    user_id    BIGINT      NOT NULL,
    status     TEXT        NOT NULL,           -- sent | dry_run | failed
    error      TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (match_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_max_deliveries_created ON max_deliveries (created_at);
