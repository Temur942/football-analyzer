"""Страница «прогноз дня»: один матч, который можно репостить.

Зачем: каналам и пабликам нужен готовый объект для поста. Одна страница с
карточкой-картинкой и полным разбором проще распространяется, чем матч-центр
из 360 матчей.
"""

from __future__ import annotations

import asyncio
import html
import os
from pathlib import Path

from football_analyzer.analysis.forecast import MSK, build_forecast
from football_analyzer.analysis.narrative import build_narrative
from football_analyzer.analysis.poisson import score_matrix
from football_analyzer.analysis.service import CUP_PREFIXES, fit_all_models
from football_analyzer.bot_link import bot_url
from football_analyzer.competitions import load_competitions
from football_analyzer.media.card import render_forecast_card
from football_analyzer.storage import db
from football_analyzer.team_logos import team_html
from football_analyzer.teams_ru import to_russian

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "landing" / "today"
BASE = "https://footballinho.ru"
BOT = bot_url("ch_site")

TOP = (
    "rus-premier-league",
    "eng-premier-league",
    "esp-la-liga",
    "ita-serie-a",
    "ger-bundesliga",
    "fra-ligue-1",
    "uefa-champions-league",
    "uefa-europa-league",
)

PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="{description}">
<meta name="yandex-verification" content="2d7c2dde8b71028d">
<link rel="canonical" href="{canonical}">
<meta property="og:type" content="article">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{description}">
<meta property="og:image" content="{og_image}">
<link rel="stylesheet" href="/fonts/onest.css">
<link rel="stylesheet" href="/style.css">
</head>
<body>
<header class="nav">
  <a class="brand" href="/">FOOTBALLINHO</a>
  <nav>
    <a href="/today/">Прогноз дня</a>
    <a href="/line/">Беттинг-центр</a>
    <a href="/live/">Live</a>
    <a href="/schedule/">Расписание</a>
    <a href="/table/">Таблицы</a>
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
  <p><a href="/offer.html">Оферта</a> · <a href="/privacy.html">Политика ПД</a> ·
     <a href="/cookies.html">Cookie</a></p>
</footer>
</body>
</html>
"""


def pct(value: float) -> str:
    return "%.0f%%" % (value * 100)


def table_rows(forecast) -> str:
    rows: list[tuple[str, float]] = [
        ("Победа: %s" % to_russian(forecast.home_team), forecast.p_home),
        ("Ничья", forecast.p_draw),
        ("Победа: %s" % to_russian(forecast.away_team), forecast.p_away),
    ]
    for line in (0.5, 1.5, 2.5, 3.5):
        if line in forecast.total:
            rows.append(("Тотал больше %s" % str(line).replace(".", ","), forecast.total[line]))
    for line in (1.5, 2.5):
        if line in forecast.first_half:
            rows.append(
                (
                    "Тотал 1-го тайма больше %s" % str(line).replace(".", ","),
                    forecast.first_half[line],
                )
            )
    for line in (1.5, 2.5):
        if line in forecast.home_goals:
            rows.append(
                (
                    "%s больше %s" % (to_russian(forecast.home_team), str(line).replace(".", ",")),
                    forecast.home_goals[line],
                )
            )
    for line in (1.5, 2.5):
        if line in forecast.away_goals:
            rows.append(
                (
                    "%s больше %s" % (to_russian(forecast.away_team), str(line).replace(".", ",")),
                    forecast.away_goals[line],
                )
            )
    for line in (8.5, 9.5, 10.5):
        if line in forecast.corners:
            rows.append(("Углы больше %s" % str(line).replace(".", ","), forecast.corners[line]))
    for line in (3.5, 4.5, 5.5):
        if line in forecast.yellow:
            rows.append(
                ("Жёлтые карточки больше %s" % str(line).replace(".", ","), forecast.yellow[line])
            )
    return "".join(
        "<tr><td>%s</td><td>%s</td></tr>" % (html.escape(label), pct(prob)) for label, prob in rows
    )


async def build() -> None:
    pool = await db.connect(os.environ["DATABASE_URL"])
    try:
        upcoming = await db.upcoming_matches(pool, 3)
        model = await fit_all_models(pool)
    finally:
        await pool.close()

    names = {getattr(c, "id", ""): getattr(c, "name_ru", "") for c in load_competitions()}

    candidates = []
    for match in upcoming:
        competition = match["competition_id"]
        if competition.startswith(CUP_PREFIXES):
            rates = model
        else:
            rates = model.league_rates.get(competition)
        if rates is None:
            continue
        try:
            forecast = build_forecast(
                rates,
                competition_id=competition,
                home_team=match["home_team"],
                away_team=match["away_team"],
                kickoff_utc=match["kickoff_utc"],
            )
        except Exception:  # noqa: BLE001
            continue
        priority = TOP.index(competition) if competition in TOP else len(TOP)
        candidates.append((priority, match["kickoff_utc"], match, forecast, rates.rho))

    if not candidates:
        print("прогноза дня нет: матчей в ближайшие 3 дня не найдено")
        return

    candidates.sort(key=lambda item: (item[0], item[1]))
    _, _, match, forecast, rho = candidates[0]

    pool = await db.connect(os.environ["DATABASE_URL"])
    try:
        home_matches = await db.team_recent(pool, match["home_team"], 24, match["competition_id"])
        away_matches = await db.team_recent(pool, match["away_team"], 24, match["competition_id"])
        h2h = await db.head_to_head(pool, match["home_team"], match["away_team"])
    finally:
        await pool.close()

    competition_name = names.get(match["competition_id"], match["competition_id"])
    kickoff = match["kickoff_utc"].astimezone(MSK)
    home_ru = to_russian(match["home_team"])
    away_ru = to_russian(match["away_team"])

    OUT.mkdir(parents=True, exist_ok=True)
    card_path = OUT / "card.png"
    try:
        render_forecast_card(
            competition=competition_name,
            home=home_ru,
            away=away_ru,
            kickoff=kickoff.strftime("%d.%m, %H:%M МСК"),
            rows=[
                ("П1", forecast.p_home),
                ("Х", forecast.p_draw),
                ("П2", forecast.p_away),
                ("ТБ 2,5", forecast.total.get(2.5, 0.0)),
            ],
            out_path=card_path,
        )
        og_image = "%s/today/card.png" % BASE
    except Exception:  # noqa: BLE001
        og_image = "%s/og.png" % BASE

    top_score = forecast.scores[0] if forecast.scores else None
    score_text = (
        "%d:%d (%s)" % (top_score[0], top_score[1], pct(top_score[2])) if top_score else "—"
    )
    # «Обе забьют» считаем по полной матрице счёта, а не по топ-счетам:
    # иначе получается заметно заниженная вероятность.
    matrix = score_matrix(forecast.lam_home, forecast.lam_away, rho)
    both_score = sum(matrix[h][a] for h in range(1, len(matrix)) for a in range(1, len(matrix[h])))

    content = (
        '<p class="muted">%s · %s</p>'
        % (html.escape(competition_name), kickoff.strftime("%d.%m.%Y, %H:%M МСК"))
        + "<h1>Прогноз дня: %s — %s</h1>"
        % (team_html(match["home_team"]), team_html(match["away_team"]))
        + "<p>Ближайший крупный матч по модели FOOTBALLINHO. Вероятности посчитаны "
        "по истории команд: атака, оборона, домашнее преимущество, затухание формы. "
        "Модель не знает о травмах и составах — учитывайте это.</p>"
        + '<p><img src="/today/card.png" alt="Карточка прогноза" style="max-width:100%"></p>'
        + '<div class="grid">'
        + '<div class="card"><h3>Исход</h3><p>П1 %s · Х %s · П2 %s</p></div>'
        % (pct(forecast.p_home), pct(forecast.p_draw), pct(forecast.p_away))
        + '<div class="card"><h3>Вероятный счёт</h3><p>%s</p></div>' % score_text
        + '<div class="card"><h3>Обе забьют</h3><p>%s</p></div>' % pct(both_score)
        + "</div>"
        + '<h2 class="section-title">Все вероятности</h2>'
        + "<table><thead><tr><th>Событие</th><th>Вероятность</th></tr></thead>"
        "<tbody>%s</tbody></table>"
        % table_rows(forecast)
        + '<p class="muted">Подробнее о том, как считается: '
        '<a href="/guide/probabilities/">разбор модели</a>. '
        '<a href="/match/%d/">Страница матча</a> · <a href="/match-center/">Все матчи</a></p>'
        % match["id"]
        + '<h2 class="section-title">Разбор матча</h2>'
        + "".join(
            "<h3>%s</h3>%s" % (html.escape(heading), paragraph)
            for heading, paragraph in build_narrative(
                forecast,
                home_key=match["home_team"],
                away_key=match["away_team"],
                home_ru=home_ru,
                away_ru=away_ru,
                kickoff=kickoff,
                home_matches=home_matches,
                away_matches=away_matches,
                h2h=h2h,
                rho=rho,
                name_of=to_russian,
            )
        )
        + '<p><a class="button" href="%s">Прогнозы в бот за 5 часов до матча</a></p>' % BOT
    )

    (OUT / "index.html").write_text(
        PAGE.format(
            title="Прогноз дня: %s — %s — FOOTBALLINHO" % (home_ru, away_ru),
            description="Прогноз дня %s — %s: вероятности исхода, тоталов, углов и карточек "
            "по модели. 18+" % (home_ru, away_ru),
            canonical="%s/today/" % BASE,
            og_image=og_image,
            content=content,
            bot=BOT,
        ),
        encoding="utf-8",
    )
    print("прогноз дня: %s — %s (%s)" % (home_ru, away_ru, kickoff.strftime("%d.%m %H:%M")))


if __name__ == "__main__":
    asyncio.run(build())
