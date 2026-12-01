-- =============================================================================
-- football-analyzer — контакт для фискального чека (020).
--
-- Новый магазин ИП требует чек (54-ФЗ): без email/телефона покупателя
-- ЮKassa отвечает «Receipt is missing or illegal». Контакт спрашиваем один раз
-- и храним, чтобы не спрашивать при каждой оплате.
-- =============================================================================

ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS email TEXT;
ALTER TABLE payments ADD COLUMN IF NOT EXISTS contact TEXT;
