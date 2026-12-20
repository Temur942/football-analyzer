"""Турнирные таблицы по соревнованиям.

Зачем: по Вордстату кластер «таблица» — 43,8 млн показов, в 100 раз больше, чем
«прогнозы». Люди ищут таблицу, а не вероятности, поэтому страница таблицы —
точка входа: рядом ставим ближайший матч команды с вероятностями и ссылкой в бота.

Считаем из своей базы завершённых матчей: очки 3-1-0, разница мячей, форма.
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
from pathlib import Path

from football_analyzer.analysis.forecast import MSK, build_forecast
from football_analyzer.analysis.service import CUP_PREFIXES, fit_all_models
from football_analyzer.bot_link import bot_url
from football_analyzer.competitions import load_competitions
from football_analyzer.storage import db
from football_analyzer.team_logos import team_html
from football_analyzer.team_slug import team_slug
from football_analyzer.teams_ru import to_russian

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "landing" / "table"
BASE_URL = "https://footballinho.ru"
BOT_URL = bot_url("ch_site")


def slugify(value: str) -> str:
    value = value.lower().replace("ё", "е")
    return re.sub(r"[^a-zа-я0-9]+", "-", value).strip("-") or "league"


def season_label(season: str) -> str:
    return season.replace("-", "/")


PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="{description}">
<meta name="yandex-verification" content="2d7c2dde8b71028d">
<meta property="og:image" content="https://footballinho.ru/og.png">
<link rel="canonical" href="{canonical}">
<link rel="stylesheet" href="/fonts/onest.css">
<link rel="stylesheet" href="/style.css">
</head>
<body>
<header class="nav">
  <a class="brand" href="/">FOOTBALLINHO</a>
  <nav>
    <a href="/line/">Беттинг-центр</a>
    <a href="/live/">Live</a>
    <a href="/schedule/">Расписание</a>
    <a href="/results/">Результаты</a>
    <a href="/table/">Таблицы</a>
    <a href="/archive/">Архив</a>
    <a href="/match-center/">Матч-центр</a>
    <a href="/blog/">Статьи</a>
    <a class="cta" href="{bot}">Открыть бота</a>
  </nav>
</header>
<main>
{content}
</main>
<footer>
  <p>18+. Материалы — аналитика и вероятности, а не призыв к ставкам.</p>
  <p>Индивидуальный предприниматель Хидиров Темур Орифжонович</p>
  <p>ИНН 021904477296 · ОГРНИП 326860000090564 · khidrov@yandex.ru</p>
  <p>
    <a href="/offer.html">Оферта</a> ·
    <a href="/terms.html">Соглашение</a> ·
    <a href="/privacy.html">Политика ПД</a> ·
    <a href="/consent.html">Согласие</a> ·
    <a href="/rights.html">Права</a> ·
    <a href="/cookies.html">Cookie</a> ·
    <a href="#" data-cookie-settings>Настройки cookie</a>
  </p>
</footer>
</body>
</html>
"""


def build_table(matches: list) -> list[dict]:
    stats: dict[str, dict] = {}
    form: dict[str, list[str]] = {}
    for row in matches:
        home = row["home_team"]
        away = row["away_team"]
        home_goals = int(row["home_goals"])
        away_goals = int(row["away_goals"])
        for team in (home, away):
            stats.setdefault(
                team,
                {"played": 0, "won": 0, "drawn": 0, "lost": 0, "gf": 0, "ga": 0},
            )
        stats[home]["played"] += 1
        stats[away]["played"] += 1
        stats[home]["gf"] += home_goals
        stats[home]["ga"] += away_goals
        stats[away]["gf"] += away_goals
        stats[away]["ga"] += home_goals
        if home_goals > away_goals:
            stats[home]["won"] += 1
            stats[away]["lost"] += 1
            form.setdefault(home, []).append("В")
            form.setdefault(away, []).append("П")
        elif home_goals == away_goals:
            stats[home]["drawn"] += 1
            stats[away]["drawn"] += 1
            form.setdefault(home, []).append("Н")
            form.setdefault(away, []).append("Н")
        else:
            stats[away]["won"] += 1
            stats[home]["lost"] += 1
            form.setdefault(away, []).append("В")
            form.setdefault(home, []).append("П")

    rows = []
    for team, values in stats.items():
        points = values["won"] * 3 + values["drawn"]
        rows.append(
            {
                **values,
                "team": team,
                "points": points,
                "diff": values["gf"] - values["ga"],
                "form": form.get(team, [])[-5:],
            }
        )
    rows.sort(key=lambda item: (-item["points"], -item["diff"], -item["gf"]))
    return rows


# В новом формате еврокубков общий этап — 8 матчей на команду. Дальше идут
# стыковые матчи, и таблица превратилась бы в кашу, поэтому берём первые 8 туров.
CUP_PHASE_MATCHES = 8


def build_cup_table(matches: list, limit: int = CUP_PHASE_MATCHES) -> list[dict]:
    """Таблица общего этапа еврокубка: не больше limit матчей на команду."""
    phase = []
    played: dict[str, int] = {}
    for row in sorted(matches, key=lambda item: item["kickoff_utc"]):
        home, away = row["home_team"], row["away_team"]
        if played.get(home, 0) >= limit or played.get(away, 0) >= limit:
            continue
        phase.append(row)
        played[home] = played.get(home, 0) + 1
        played[away] = played.get(away, 0) + 1
    return build_table(phase)


async def build() -> None:
    pool = await db.connect(os.environ["DATABASE_URL"])
    competitions = load_competitions()
    model = await fit_all_models(pool)

    async with pool.acquire() as conn:
        latest_season = await conn.fetchval("SELECT max(season) FROM matches")
        # У каждой лиги свой последний сезон: Аллсвенскан играет календарный год,
        # и общая метка «max(season)» ставила ей чужой сезон в заголовок.
        latest_by_competition = {
            row["competition_id"]: row["season"]
            for row in await conn.fetch(
                "SELECT competition_id, max(season) AS season FROM matches"
                " WHERE status = 'finished' GROUP BY competition_id"
            )
        }
        matches = await conn.fetch(
            "SELECT competition_id, season, home_team, away_team,"
            " home_goals, away_goals, kickoff_utc"
            " FROM matches WHERE status = 'finished'"
            " AND home_goals IS NOT NULL ORDER BY kickoff_utc"
        )
    upcoming = await db.upcoming_matches(pool, 14)
    await pool.close()

    by_competition: dict[str, list] = {}
    for row in matches:
        if row["season"] != latest_by_competition.get(row["competition_id"]):
            continue
        by_competition.setdefault(row["competition_id"], []).append(row)

    upcoming_by_competition: dict[str, list] = {}
    for row in upcoming:
        upcoming_by_competition.setdefault(row["competition_id"], []).append(row)

    cards = []
    for competition in competitions:
        competition_id = getattr(competition, "id", "")
        name_ru = getattr(competition, "name_ru", competition_id)
        if not competition_id:
            continue
        is_cup = competition_id.startswith(CUP_PREFIXES)
        # У сборных и товарищеских турниров «общий этап» смысла не имеет:
        # таблицу строим только по клубным еврокубкам.
        if is_cup and not competition_id.startswith("uefa-"):
            continue
        season = latest_by_competition.get(competition_id) or latest_season
        rows = (
            build_cup_table(by_competition.get(competition_id, []))
            if is_cup
            else build_table(by_competition.get(competition_id, []))
        )
        if len(rows) < 4:
            continue
        slug = slugify(competition_id)
        stage = "общего этапа " if is_cup else ""

        table_rows = []
        for index, item in enumerate(rows, start=1):
            form = " ".join(item["form"])
            table_rows.append(
                "<tr><td>%d</td><td>%s</td><td>%d</td><td>%d</td><td>%d</td><td>%d</td>"
                "<td>%d:%d</td><td>%+d</td><td><b>%d</b></td><td class='muted'>%s</td></tr>"
                % (
                    index,
                    '<a href="/team/%s/">%s</a>'
                    % (team_slug(item["team"]), team_html(item["team"])),
                    item["played"],
                    item["won"],
                    item["drawn"],
                    item["lost"],
                    item["gf"],
                    item["ga"],
                    item["diff"],
                    item["points"],
                    form,
                )
            )

        # Блок ближайших матчей с вероятностями — мостик из поиска в бота.
        next_rows = []
        for match in upcoming_by_competition.get(competition_id, [])[:3]:
            rates = (
                model
                if competition_id.startswith(CUP_PREFIXES)
                else model.league_rates.get(competition_id)
            )
            if rates is None:
                continue
            try:
                forecast = build_forecast(
                    rates,
                    competition_id=competition_id,
                    home_team=match["home_team"],
                    away_team=match["away_team"],
                    kickoff_utc=match["kickoff_utc"],
                )
            except Exception:  # noqa: BLE001
                continue
            kickoff = match["kickoff_utc"].astimezone(MSK)
            next_rows.append(
                '<tr><td>%s</td><td><a href="/match/%d/">%s — %s</a></td>'
                "<td>П1 %.0f%% · Х %.0f%% · П2 %.0f%%</td></tr>"
                % (
                    kickoff.strftime("%d.%m %H:%M"),
                    match["id"],
                    html.escape(to_russian(match["home_team"])),
                    html.escape(to_russian(match["away_team"])),
                    forecast.p_home * 100,
                    forecast.p_draw * 100,
                    forecast.p_away * 100,
                )
            )
        next_block = (
            '<h2 class="section-title">Ближайшие матчи и вероятности</h2>'
            "<table><thead><tr><th>Время</th><th>Матч</th><th>Исход</th></tr></thead>"
            "<tbody>%s</tbody></table>" % "".join(next_rows)
            if next_rows
            else ""
        )

        content = (
            "<h1>Таблица %s%s %s</h1>"
            '<p class="muted">Очки, разница мячей и форма по последним 5 матчам. '
            "Пересчитывается автоматически.</p>"
            "<table><thead><tr><th>#</th><th>Команда</th><th>И</th><th>В</th><th>Н</th>"
            "<th>П</th><th>Голы</th><th>±</th><th>О</th><th>Форма</th></tr></thead>"
            "<tbody>%s</tbody></table>%s"
            % (stage, html.escape(name_ru), season_label(season), "".join(table_rows), next_block)
        )

        table_ld = json.dumps(
            {
                "@context": "https://schema.org",
                "@type": "ItemList",
                "name": "Таблица %s%s %s" % (stage, name_ru, season_label(season)),
                "itemListElement": [
                    {"@type": "ListItem", "position": index, "name": to_russian(item["team"])}
                    for index, item in enumerate(rows[:20], start=1)
                ],
            },
            ensure_ascii=False,
        )
        content += '<script type="application/ld+json">%s</script>' % table_ld
        path = OUT / slug / "index.html"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            PAGE.format(
                title="%s %s %s: очки, места и форма — FOOTBALLINHO"
                % (
                    "Таблица общего этапа" if is_cup else "Турнирная таблица",
                    html.escape(name_ru),
                    season_label(season),
                ),
                description="%s: %s %s — очки, разница мячей, форма команд "
                "и вероятности на ближайшие матчи. 18+"
                % (
                    name_ru,
                    "таблица общего этапа" if is_cup else "турнирная таблица",
                    season_label(season),
                ),
                canonical="%s/table/%s/" % (BASE_URL, slug),
                content=content,
                bot=BOT_URL,
            ),
            encoding="utf-8",
        )
        cards.append(
            '<a class="card" href="/table/%s/">'
            '<h3>%s</h3><p class="muted">%s · команд: %d</p></a>'
            % (slug, html.escape(name_ru), season_label(season), len(rows))
        )

    index_content = (
        "<h1>Турнирные таблицы</h1>"
        '<p class="muted">Сезон %s. Выберите турнир.</p>'
        '<div class="grid">%s</div>' % (season_label(season), "".join(cards))
    )
    index_path = OUT / "index.html"
    index_path.write_text(
        PAGE.format(
            title="Турнирные таблицы футбольных чемпионатов — FOOTBALLINHO",
            description="Турнирные таблицы 20 соревнований: очки, разница мячей, форма. "
            "Рядом — вероятности на ближайшие матчи. 18+",
            canonical="%s/table/" % BASE_URL,
            content=index_content,
            bot=BOT_URL,
        ),
        encoding="utf-8",
    )
    print("таблиц собрано: %d (сезон %s)" % (len(cards), latest_season))


if __name__ == "__main__":
    asyncio.run(build())
