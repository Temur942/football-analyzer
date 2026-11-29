"""Реквизиты оператора на каждой странице.

Старые страницы матчей собраны шаблоном, в котором подвала не было: генератор
их не перезаписывает, поэтому замена строки в шаблонах их не покрывает.
Скрипт проходит по всем HTML и приводит подвал к одному виду:
было «Самозанятый…» — стало ИП + ИНН + ОГРНИП, а где подвала нет — добавляет.
"""

from __future__ import annotations

import html
import re
from pathlib import Path

LANDING = Path(__file__).resolve().parent.parent / "docs" / "landing"

OLD_LINE = re.compile(
    r"<p>Самозанятый[^<]*Хидиров[^<]*ИНН[^<]*</p>",
)
OLD_TWO = re.compile(
    r"<p>Индивидуальный предприниматель Хидиров Темур Орифжонович</p>\s*"
    r"<p>ИНН 021904477296 · ОГРНИП 326860000090564 · khidrov@yandex\.ru</p>",
)
LONG_ONE = re.compile(
    r"<p>Индивидуальный предприниматель Хидиров Темур Орифжонович · "
    r"ИНН 021904477296 · [^<]*</p>",
)

FOOTER = (
    '<footer class="requisites">\n'
    "  <p>18+. Материалы — аналитика и вероятности, а не призыв к ставкам.</p>\n"
    "  <p>Индивидуальный предприниматель Хидиров Темур Орифжонович</p>\n"
    "  <p>ИНН 021904477296 · ОГРНИП 326860000090564 · khidrov@yandex.ru</p>\n"
    '  <p><a href="/offer.html">Оферта</a> · <a href="/privacy.html">Политика ПД</a> · '
    '<a href="/cookies.html">Cookie</a></p>\n'
    "</footer>\n"
)

CANON = (
    "  <p>Индивидуальный предприниматель Хидиров Темур Орифжонович</p>\n"
    "  <p>ИНН 021904477296 · ОГРНИП 326860000090564 · khidrov@yandex.ru</p>\n"
)


def fix(text: str) -> tuple[str, bool]:
    if "google" in text[:200] and "<title>Google" in text:
        return text, False

    if OLD_TWO.search(text) or LONG_ONE.search(text):
        return text, False

    if OLD_LINE.search(text):
        return OLD_LINE.sub(CANON.strip("\n"), text, count=1), True

    if "ОГРНИП 326860000090564" in text:
        return text, False

    # подвала нет вовсе (старые страницы матчей) — вставляем перед cookie-баннером
    marker = '<div class="fa-cookie"'
    if marker in text:
        return text.replace(marker, FOOTER + marker, 1), True
    return text.replace("</body>", FOOTER + "</body>", 1), True


def main() -> None:
    changed = 0
    for path in LANDING.rglob("*.html"):
        if path.name.startswith("google"):
            continue
        text = path.read_text(encoding="utf-8")
        fixed, was = fix(text)
        if was:
            path.write_text(fixed, encoding="utf-8")
            changed += 1
    print("реквизиты добавлены на страниц:", changed)


if __name__ == "__main__":
    main()
