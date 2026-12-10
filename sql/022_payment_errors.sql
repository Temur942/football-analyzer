-- =============================================================================
-- football-analyzer — причина неудачного создания платежа (022).
--
-- Зачем: 01.12.2026 в payments появилась строка без yookassa_id — платёж не
-- создался, а текст ошибки потерялся в логе. Пользователь нажал «оплатить»,
-- увидел общее «не получилось» и ушёл; разобраться постфактум было нечем.
-- Теперь причина хранится рядом с платежом: видно, что именно ответила ЮKassa
-- (нет чека, неверный магазин, таймаут) — и сколько таких случаев.
-- =============================================================================

ALTER TABLE payments ADD COLUMN IF NOT EXISTS error_text TEXT;
ALTER TABLE payments ADD COLUMN IF NOT EXISTS error_at   TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_payments_failed
    ON payments (created_at)
 WHERE status = 'failed';
