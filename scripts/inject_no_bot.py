"""Сайт без бота: убрать призывы в нерабочий Telegram-бот.

Бот выключен вместе со старым сервером. Ссылки «Открыть бота» и страницы
подписки после переезда ведут в пустоту, поэтому заменяем их на матч-центр
и честную плашку: прогнозы открыты на сайте.
"""

from __future__ import annotations

import re
from pathlib import Path

LANDING = Path(__file__).resolve().parent.parent / "docs" / "landing"

CTA_MAP = {
    "Открыть бота": "Матч-центр",
    "Открыть в Telegram": "Матч-центр",
    "Открыть бота →": "Матч-центр",
}

NOTICE = (
    '<p class="notice-pause"><b>Подписка приостановлена.</b> '
    "Все прогнозы и вероятности открыты на сайте бесплатно — "
    'смотрите <a href="/match-center/">матч-центр</a>.</p>\n'
)


def main() -> None:
    changed = 0
    for path in LANDING.rglob("*.html"):
        if path.name.startswith("google"):
            continue
        text = path.read_text(encoding="utf-8")
        original = text

        for label, replacement in CTA_MAP.items():
            text = text.replace(">%s<" % label, ">%s<" % replacement)

        # ссылки на бота → матч-центр
        text = re.sub(
            r'href="https://t\.me/footballizator_bot[^"]*"', 'href="/match-center/"', text
        )

        # цены: вместо оплаты — плашка о бесплатном доступе
        if path.name == "prices.html" and "notice-pause" not in text:
            text = text.replace("    <h1>Тарифы</h1>\n", "    <h1>Тарифы</h1>\n" + NOTICE, 1)

        if text != original:
            path.write_text(text, encoding="utf-8")
            changed += 1
    print("страниц без бота: %d" % changed)


if __name__ == "__main__":
    main()
