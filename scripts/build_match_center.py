"""Матч-центр: страницы матчей, соревнований и общий список с фильтрами.

Бесплатная часть — короткая выжимка (тотал, углы, карточки, исход, счёт).
Полная раскладка остаётся в боте: иначе подписка теряет смысл. Это главное
правило при генерации страниц — показывать ровно столько, чтобы человек
понял ценность и открыл бота.
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
from pathlib import Path
from urllib.parse import quote

from football_analyzer.analysis.aliases import coverage_ok
from football_analyzer.analysis.forecast import MSK, build_forecast
from football_analyzer.analysis.narrative import build_facts, build_narrative
from football_analyzer.analysis.service import CUP_PREFIXES, fit_all_models
from football_analyzer.bot_link import bot_url
from football_analyzer.storage import db
from football_analyzer.team_logos import team_html as team_logo_html
from football_analyzer.teams_ru import to_russian

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "landing"
BASE_URL = "https://footballinho.ru"

# Окно индексации страниц прошедших матчей. До 21.12.2026 стояло 60 дней,
# и в sitemap оставалось 134 страницы матчей при 3 272 завершённых за полгода.
# Матчи — единственный раздел с доказанной конверсией из поиска (CTR 1,94%
# против 0,25% в среднем), поэтому окно расширено до 90 дней.
# Меняется переменной окружения MATCH_INDEX_DAYS, чтобы откатывать без правки кода.
MATCH_INDEX_DAYS = int(os.environ.get("MATCH_INDEX_DAYS", "90"))
# Сколько отсутствующих страниц создавать за один проход: сервер на 1 CPU,
# первый проход после расширения окна добавляет около полутора тысяч страниц.
NEW_MATCH_PAGES_PER_RUN = int(os.environ.get("NEW_MATCH_PAGES_PER_RUN", "400"))
BOT_URL = bot_url("ch_site")

PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="{description}">
<link rel="canonical" href="{canonical}">
{robots}
<meta property="og:image" content="https://footballinho.ru/og.png">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta name="twitter:card" content="summary_large_image">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{description}">
<link rel="stylesheet" href="/fonts/onest.css">
<meta name="yandex-verification" content="2d7c2dde8b71028d">
<link rel="stylesheet" href="/style.css">
<script type="application/ld+json">{jsonld}</script>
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
    <a href="/about.html">О сервисе</a>
    <a href="/#prices">Тарифы</a>
    <a class="cta" href="{bot}">Открыть бота</a>
  </nav>
</header>
<main>
{content}
<div class="card" style="margin-top:32px">
  <h3>Полная раскладка — в боте</h3>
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

FILTER_JS = """
<script>
const search = document.getElementById('q');
const dateFilter = document.getElementById('d');
function apply() {
  const q = search.value.toLowerCase();
  const d = dateFilter.value;
  document.querySelectorAll('#rows tr').forEach(row => {
    const text = row.dataset.text;
    const date = row.dataset.date;
    row.style.display = (text.includes(q) && (!d || date === d)) ? '' : 'none';
  });
}
search.addEventListener('input', apply);
dateFilter.addEventListener('change', apply);
</script>
"""


COMMENTS = """
<div class="match-layout">
  <aside class="comments-panel" data-subject="match:{match_id}">
    <h3>Обсуждение</h3>
    <div class="comments-list" id="comments-list"><p class="muted">Загружаем…</p></div>
    <div class="comments-auth" id="comments-auth"></div>
    <form class="comments-form" id="comments-form" hidden>
      <textarea id="comments-text" maxlength="500" placeholder="Ваш комментарий"></textarea>
      <button class="button" type="submit">Отправить</button>
      <p class="muted" id="comments-status"></p>
    </form>
  </aside>
  <div class="match-main">{content}</div>
</div>
<script>
(function () {{
  var panel = document.querySelector('.comments-panel');
  var subject = panel.dataset.subject;
  var list = document.getElementById('comments-list');
  var form = document.getElementById('comments-form');
  var auth = document.getElementById('comments-auth');
  var status = document.getElementById('comments-status');

  function esc(value) {{
    return String(value == null ? '' : value).replace(/[&<>"]/g, function (ch) {{
      return {{'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}}[ch];
    }});
  }}

  function render(items) {{
    if (!items.length) {{ list.innerHTML = '<p class="muted">Пока никто не писал.</p>'; return; }}
    list.innerHTML = items.map(function (item) {{
      return '<div class="comment"><div class="comment-head"><b>' + esc(item.name) +
        '</b> <span class="muted">' + new Date(item.at).toLocaleString('ru-RU') + '</span></div>' +
        '<div class="comment-body">' + esc(item.body) + '</div></div>';
    }}).join('');
  }}

  function load() {{
    fetch('/api/comments?subject=' + encodeURIComponent(subject))
      .then(function (r) {{ return r.json(); }})
      .then(function (data) {{ render(data.items || []); }})
      .catch(function () {{ list.innerHTML = '<p class="muted">Не удалось загрузить</p>'; }});
  }}

  fetch('/api/me').then(function (r) {{ return r.json(); }}).then(function (data) {{
    if (data.chat_id) {{
      form.hidden = false;
      auth.innerHTML = '<p class="muted">Вы вошли как ' + data.chat_id + '</p>';
    }} else {{
      auth.innerHTML = '<p class="muted">Войдите, чтобы комментировать:</p>' +
        '<script async src="https://telegram.org/js/telegram-widget.js?22" ' +
        'data-telegram-login="footballizator_bot" data-size="medium" data-radius="8" ' +
        'data-auth-url="https://footballinho.ru/auth/telegram"><\/script>';
    }}
  }});

  form.addEventListener('submit', function (event) {{
    event.preventDefault();
    var text = document.getElementById('comments-text').value.trim();
    if (text.length < 2) return;
    fetch('/api/comments', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{subject: subject, body: text}})
    }}).then(function (r) {{
      return r.json().then(function (data) {{ return {{ok: r.ok, data: data}}; }});
    }}).then(function (result) {{
      if (result.ok) {{
        document.getElementById('comments-text').value = '';
        status.textContent = 'Отправлено';
        load();
      }} else {{
        status.textContent = result.data.error === 'slow'
          ? 'Слишком часто: подождите 20 секунд'
          : 'Не удалось отправить';
      }}
    }});
  }});

  load();
  setInterval(load, 30000);
}})();
</script>
"""


def slugify(value: str) -> str:
    value = value.lower().replace("ё", "е")
    return re.sub(r"[^a-zа-я0-9]+", "-", value).strip("-") or "league"


def best(probability: float, label: str) -> str:
    """Подпись линии: сторона и процент."""
    if probability >= 1 - probability:
        return "ТБ %s" % label, probability * 100
    return "ТМ %s" % label, (1 - probability) * 100


def line_text(probability: float, label: str) -> str:
    """Текстовая подпись линии: «ТБ 2,5 — 54%»."""
    name, percent = best(probability, label)
    return "%s — %.0f%%" % (name, percent)


def bar(probability: float, label: str) -> str:
    """Ячейка с полоской вероятности — нагляднее, чем просто процент."""
    name, percent = best(probability, label)
    return (
        '<div class="prob"><span class="prob-label">%s</span>'
        '<span class="prob-bar"><span style="width:%.0f%%"></span></span>'
        '<span class="prob-value">%.0f%%</span></div>' % (name, percent, percent)
    )


def team(name: str) -> str:
    """Команда с эмблемой, а если её нет — с мини-бейджем из первых букв."""
    logo = team_logo_html(name)
    if logo is not None:
        return logo
    russian = to_russian(name)
    initials = "".join(part[0] for part in russian.split()[:2]).upper()
    return '<span class="team"><span class="team-badge">%s</span>%s</span>' % (
        html.escape(initials),
        html.escape(russian),
    )


def render_match(
    match, forecast, competition_name: str, history=None, rho: float = -0.03, season=None
) -> str:
    kickoff = match["kickoff_utc"].astimezone(MSK)
    home = html.escape(to_russian(match["home_team"]))
    away = html.escape(to_russian(match["away_team"]))
    score = " · ".join("%d:%d — %.0f%%" % (h, a, p * 100) for h, a, p in forecast.scores[:3])
    rows = [
        (
            "Исход",
            "П1 %.0f%% · Х %.0f%% · П2 %.0f%%"
            % (forecast.p_home * 100, forecast.p_draw * 100, forecast.p_away * 100),
        ),
        (
            "Тотал матча",
            line_text(forecast.total[2.5], "2,5") + " · " + line_text(forecast.total[1.5], "1,5"),
        ),
        ("Первый тайм", line_text(forecast.first_half[0.5], "0,5")),
        ("Угловые", line_text(forecast.corners[9.5], "9,5")),
        ("Жёлтые карточки", line_text(forecast.yellow[4.5], "4,5")),
        ("Вероятные счета", score),
    ]
    table = "".join("<tr><th>%s</th><td>%s</td></tr>" % (name, value) for name, value in rows)
    title = "%s — %s: прогноз и вероятности %s" % (home, away, kickoff.strftime("%d.%m.%Y"))
    description = (
        "%s — %s, %s МСК: вероятности тотала, углов и карточек по модели. "
        "Полная раскладка в боте за 5 часов до матча. 18+"
        % (home, away, kickoff.strftime("%d.%m %H:%M"))
    )[:300]
    content = (
        '<p class="muted">%s · %s МСК</p>'
        '<h1 class="match-hero">%s <span class="muted">—</span> %s</h1>'
        "<table>%s</table>"
        % (
            html.escape(competition_name),
            kickoff.strftime("%d.%m %H:%M"),
            team_logo_html(match["home_team"]),
            team_logo_html(match["away_team"]),
            table,
        )
    )
    if history is not None:
        sections = build_narrative(
            forecast,
            home_key=match["home_team"],
            away_key=match["away_team"],
            home_ru=to_russian(match["home_team"]),
            away_ru=to_russian(match["away_team"]),
            kickoff=kickoff,
            home_matches=history["by_team"].get(match["home_team"], [])[:24],
            away_matches=history["by_team"].get(match["away_team"], [])[:24],
            h2h=history["h2h"](match["home_team"], match["away_team"]),
            rho=rho,
            name_of=to_russian,
            positions=(season or {}).get("standings", {}).get(match["competition_id"]),
            league_averages=(season or {}).get("averages", {}).get(match["competition_id"]),
        )
        content += '<h2 class="section-title">Разбор матча</h2>'
        for heading, paragraph in sections:
            content += "<h3>%s</h3>%s" % (html.escape(heading), paragraph)

    # Комментарии слева: читать могут все, писать — только вошедшие.
    share_url = "https://t.me/share/url?url=%s&text=%s" % (
        quote("https://footballinho.ru/match/%d/" % int(match["id"]), safe=""),
        quote(title, safe=""),
    )
    content += (
        '<p><a class="button" href="%s" target="_blank" rel="noopener">Поделиться прогнозом</a></p>'
        % share_url
    )
    content = COMMENTS.format(match_id=int(match["id"]), content=content)
    jsonld = json.dumps(
        {
            "@context": "https://schema.org",
            "@type": "SportsEvent",
            "name": "%s — %s" % (home, away),
            "startDate": match["kickoff_utc"].isoformat(),
            "eventStatus": "https://schema.org/EventScheduled",
        },
        ensure_ascii=False,
    )
    return PAGE.format(
        title=html.escape(title),
        description=html.escape(description),
        robots="",
        canonical="%s/match/%d/" % (BASE_URL, match["id"]),
        jsonld=jsonld,
        content=content,
        bot=BOT_URL,
    )


def old_match_robots(kickoff) -> str:
    """Матчи за окном индексации закрываем от индексации.

    Внутри окна страница полезна: у неё есть прогноз модели, результат, углы,
    карточки и очные встречи — это не «тонкая» страница, а разбор матча.
    """
    from datetime import UTC, datetime

    age = datetime.now(UTC) - kickoff
    if age.days > MATCH_INDEX_DAYS:
        return '<meta name="robots" content="noindex, follow">'
    return ""


def render_result(row, history=None, season=None, prediction=None, market=None) -> str:
    """Страница прошедшего матча: результат и честная пометка."""
    kickoff = row["kickoff_utc"].astimezone(MSK)
    home = html.escape(to_russian(row["home_team"]))
    away = html.escape(to_russian(row["away_team"]))
    score = "%s %d:%d %s" % (home, row["home_goals"] or 0, row["away_goals"] or 0, away)
    stats = []
    if row["home_corners"] is not None:
        stats.append(("Угловые", "%d:%d" % (row["home_corners"], row["away_corners"] or 0)))
    if row["home_yellow"] is not None:
        stats.append(("Жёлтые карточки", "%d:%d" % (row["home_yellow"], row["away_yellow"] or 0)))
    table = "".join("<tr><th>%s</th><td>%s</td></tr>" % pair for pair in stats)
    content = (
        '<p class="muted">%s · %s МСК</p><h1>%s</h1>'
        "<p>Матч завершён. Прогноз по нему был опубликован до начала игры.</p>"
        "<table>%s</table>"
        % (html.escape(str(row["name_ru"])), kickoff.strftime("%d.%m %H:%M"), score, table)
    )
    title = "%s: результат матча %s" % (score, kickoff.strftime("%d.%m.%Y"))
    if history is not None:
        kickoff_raw = row["kickoff_utc"]
        home_all = history["by_team"].get(row["home_team"], [])
        away_all = history["by_team"].get(row["away_team"], [])
        pair = history["h2h"](row["home_team"], row["away_team"])
        facts = build_facts(
            home_key=row["home_team"],
            away_key=row["away_team"],
            home_ru=to_russian(row["home_team"]),
            away_ru=to_russian(row["away_team"]),
            kickoff=kickoff_raw,
            home_matches=home_all,
            away_matches=away_all,
            h2h=pair,
            result_text="Матч завершён: %s." % score,
            home_goals=int(row["home_goals"] or 0),
            away_goals=int(row["away_goals"] or 0),
            name_of=to_russian,
            referee=row["referee"],
            prediction=prediction,
            market=market,
        )
        content += '<h2 class="section-title">Разбор матча</h2>'
        for heading, paragraph in facts:
            content += "<h3>%s</h3>%s" % (html.escape(heading), paragraph)

    return PAGE.format(
        title=html.escape(title),
        description=html.escape(
            "%s — итог матча %s, статистика углов и карточек."
            % (score, kickoff.strftime("%d.%m.%Y"))
        )[:300],
        robots=old_match_robots(row["kickoff_utc"]),
        canonical="%s/match/%d/" % (BASE_URL, row["id"]),
        jsonld=json.dumps(
            {
                "@context": "https://schema.org",
                "@type": "SportsEvent",
                "name": score,
                "startDate": row["kickoff_utc"].isoformat(),
                "eventStatus": "https://schema.org/EventScheduled",
            },
            ensure_ascii=False,
        ),
        content=content,
        bot=BOT_URL,
    )


async def _alias_coverage(pool) -> float:
    """Доля матчей рынка, находящих свою пару. Ниже 95% — сигнал тревоги."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT count(*) AS total, count(m.id) AS matched
              FROM market_odds o
              LEFT JOIN team_aliases ha ON ha.competition_id = o.competition
               AND ha.source_name = o.home_team
              LEFT JOIN team_aliases aa ON aa.competition_id = o.competition
               AND aa.source_name = o.away_team
              LEFT JOIN matches m ON m.competition_id = o.competition
               AND m.home_team = ha.our_name AND m.away_team = aa.our_name
               AND m.status = 'finished'
               AND abs(m.kickoff_utc::date - o.match_date) <= 1
            """
        )
    total = int(row["total"] or 0)
    matched = int(row["matched"] or 0)
    return matched / total if total else 1.0


async def _load_season(pool) -> dict:
    """Таблицы текущего сезона и средние по турнирам (углы, ЖК)."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT competition_id, home_team, away_team, home_goals, away_goals,"
            " home_corners, away_corners, home_yellow, away_yellow"
            " FROM matches WHERE status = 'finished' AND home_goals IS NOT NULL"
            " AND season = (SELECT max(season) FROM matches)"
        )
    points: dict[tuple[str, str], int] = {}
    corners: dict[str, list[int]] = {}
    cards: dict[str, list[int]] = {}
    for row in rows:
        comp = row["competition_id"]
        home, away = row["home_team"], row["away_team"]
        hg, ag = int(row["home_goals"]), int(row["away_goals"])
        points[(comp, home)] = points.get((comp, home), 0) + (
            3 if hg > ag else 1 if hg == ag else 0
        )
        points[(comp, away)] = points.get((comp, away), 0) + (
            3 if ag > hg else 1 if hg == ag else 0
        )
        if row["home_corners"] is not None and row["away_corners"] is not None:
            corners.setdefault(comp, []).append(int(row["home_corners"]) + int(row["away_corners"]))
        if row["home_yellow"] is not None and row["away_yellow"] is not None:
            cards.setdefault(comp, []).append(int(row["home_yellow"]) + int(row["away_yellow"]))

    standings: dict[str, dict[str, tuple[int, int, int]]] = {}
    for (comp, team), pts in points.items():
        standings.setdefault(comp, {})[team] = (0, pts, 0)
    for comp, teams in standings.items():
        ordered = sorted(teams.items(), key=lambda item: -item[1][1])
        leader = ordered[0][1][1] if ordered else 0
        for place, (team, (_, pts, _)) in enumerate(ordered, start=1):
            standings[comp][team] = (place, pts, leader - pts)

    averages = {
        comp: {
            "corners": sum(values) / len(values),
            "cards": sum(cards.get(comp, [0])) / max(len(cards.get(comp, [1])), 1),
        }
        for comp, values in corners.items()
        if values
    }
    return {"standings": standings, "averages": averages}


async def _load_predictions(pool, ids: list[int]) -> dict[int, dict]:
    if not ids:
        return {}
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT match_id, payload FROM predictions WHERE match_id = ANY($1::bigint[])",
            ids,
        )
    result: dict[int, dict] = {}
    for row in rows:
        payload = row["payload"]
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                continue
        if isinstance(payload, dict):
            result[int(row["match_id"])] = payload
    return result


async def _load_market(pool, ids: list[int]) -> dict[int, dict]:
    """Средние коэффициенты рынка → вероятности без маржи."""
    if not ids:
        return {}
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT m.id AS match_id, o.avg_home, o.avg_draw, o.avg_away,
                   o.over25, o.under25
              FROM matches m
              JOIN team_aliases ha ON ha.competition_id = m.competition_id
               AND ha.our_name = m.home_team
              JOIN team_aliases aa ON aa.competition_id = m.competition_id
               AND aa.our_name = m.away_team
              JOIN market_odds o ON o.home_team = ha.source_name
               AND o.away_team = aa.source_name
               AND abs(o.match_date - m.kickoff_utc::date) <= 1
             WHERE m.id = ANY($1::bigint[])
               AND o.avg_home > 1 AND o.avg_draw > 1 AND o.avg_away > 1
            """,
            ids,
        )
    result: dict[int, dict] = {}
    for row in rows:
        raw = [1 / float(row["avg_home"]), 1 / float(row["avg_draw"]), 1 / float(row["avg_away"])]
        total = sum(raw)
        entry: dict = {"1x2": (raw[0] / total, raw[1] / total, raw[2] / total)}
        if row["over25"] and row["under25"]:
            over, under = 1 / float(row["over25"]), 1 / float(row["under25"])
            entry["over25"] = over / (over + under)
        result[int(row["match_id"])] = entry
    return result


def _rho_for(model, competition_id: str) -> float:
    """Параметр Диксона–Коулза: у кубков общий, у лиг свой."""
    if competition_id.startswith(CUP_PREFIXES):
        return float(model.rho)
    rates = model.league_rates.get(competition_id)
    return float(rates.rho) if rates is not None else -0.03


async def _load_history(pool) -> dict:
    """История для разборов: матчи за 400 дней и очные встречи."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, competition_id, home_team, away_team, home_goals, away_goals,"
            " home_corners, away_corners, home_yellow, away_yellow, kickoff_utc"
            " FROM matches WHERE status = 'finished' AND home_goals IS NOT NULL"
            " AND kickoff_utc > now() - interval '400 days'"
            " ORDER BY kickoff_utc DESC"
        )
    by_team: dict[str, list] = {}
    for row in rows:
        by_team.setdefault(row["home_team"], []).append(row)
        by_team.setdefault(row["away_team"], []).append(row)

    def head_to_head(first: str, second: str) -> list:
        return [
            row
            for row in rows
            if (row["home_team"] == first and row["away_team"] == second)
            or (row["home_team"] == second and row["away_team"] == first)
        ][:8]

    return {"by_team": by_team, "h2h": head_to_head}


async def build() -> None:
    pool = await db.connect(os.environ["DATABASE_URL"])
    rows = await db.upcoming_matches(pool, 14)
    model = await fit_all_models(pool)
    history = await _load_history(pool)
    season = await _load_season(pool)
    await pool.close()

    prepared = []
    for match in rows:
        competition = match["competition_id"]
        rates = (
            model if competition.startswith(CUP_PREFIXES) else model.league_rates.get(competition)
        )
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
        prepared.append((match, forecast))

    match_dir = OUT / "match"
    match_dir.mkdir(parents=True, exist_ok=True)
    for match, forecast in prepared:
        directory = match_dir / str(match["id"])
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "index.html").write_text(
            render_match(
                match,
                forecast,
                str(match["name_ru"]),
                history=history,
                rho=_rho_for(model, match["competition_id"]),
                season=season,
            ),
            encoding="utf-8",
        )

    # Страницы прошедших матчей: иначе они навсегда остаются «предстоящими».
    upcoming_ids = {match["id"] for match, _ in prepared}
    existing = [
        int(path.name) for path in match_dir.iterdir() if path.is_dir() and path.name.isdigit()
    ]
    stale = [mid for mid in existing if mid not in upcoming_ids]

    pool = await db.connect(os.environ["DATABASE_URL"])
    try:
        # Матчи в окне индексации: страница должна существовать у каждого.
        window_ids = await db.finished_match_ids_since(pool, MATCH_INDEX_DAYS)
        missing = [mid for mid in window_ids if mid not in existing][:NEW_MATCH_PAGES_PER_RUN]
        to_render = stale + missing
        if to_render:
            archive = await db.matches_for_archive(pool, to_render)
            predictions = await _load_predictions(pool, to_render)
            coverage = await _alias_coverage(pool)
            if not coverage_ok(coverage):
                print(
                    "ВНИМАНИЕ: сшивка с рынком %.1f%% (порог 95%%) — блок рынка пропущен"
                    % (coverage * 100)
                )
                market = {}
            else:
                market = await _load_market(pool, to_render)
        else:
            archive, predictions, market = [], {}, {}
    finally:
        await pool.close()
    for row in archive:
        directory = match_dir / str(row["id"])
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "index.html").write_text(
            render_result(
                row,
                history=history,
                season=season,
                prediction=predictions.get(int(row["id"])),
                market=market.get(int(row["id"])),
            ),
            encoding="utf-8",
        )
    if missing:
        print("добавлено страниц матчей: %d (окно %d дней)" % (len(missing), MATCH_INDEX_DAYS))

    all_rows = []
    shown = 0
    LIMIT = 60
    for match, forecast in prepared:
        kickoff = match["kickoff_utc"].astimezone(MSK)
        home = html.escape(to_russian(match["home_team"]))
        away = html.escape(to_russian(match["away_team"]))
        link = "/match/%d/" % match["id"]
        if shown >= LIMIT:
            continue
        text = ("%s %s %s" % (home, away, match["name_ru"])).lower()
        shown += 1
        all_rows.append(
            '<tr data-date="%s" data-text="%s"><td>%s</td><td>%s</td>'
            '<td><a href="%s">%s — %s</a></td><td>%s</td><td>%s</td><td>%s</td></tr>'
            % (
                kickoff.strftime("%Y-%m-%d"),
                html.escape(text, quote=True),
                kickoff.strftime("%d.%m %H:%M"),
                '<span class="chip">%s</span>' % html.escape(str(match["name_ru"])),
                link,
                team(match["home_team"]),
                team(match["away_team"]),
                bar(forecast.total[2.5], "2,5"),
                bar(forecast.corners[9.5], "9,5"),
                bar(forecast.yellow[4.5], "4,5"),
            )
        )

    dates = sorted(
        {match["kickoff_utc"].astimezone(MSK).strftime("%Y-%m-%d") for match, _ in prepared}
    )
    options = "".join('<option value="%s">%s</option>' % (day, day) for day in dates)
    index_content = """<h1>Футбол сегодня: матчи и вероятности</h1>
<p class="muted">Ближайшие матчи и то, что модель считает наиболее вероятным.</p>
<div class="filters">
  <input id="q" type="search" placeholder="Команда или соревнование">
  <select id="d"><option value="">Все даты</option>%s</select>
</div>
<table><thead><tr><th>Время</th><th>Соревнование</th><th>Матч</th>
<th>Тотал</th><th>Углы</th><th>ЖК</th></tr></thead>
<tbody id="rows">%s</tbody></table>%s
<div class="card" style="margin-top:24px">
  <h3>Разобраться в цифрах</h3>
  <p><a href="/guide/probabilities/">Как читать вероятности</a> ·
     <a href="/guide/corners/">Как считаются углы</a> ·
     <a href="/predictions/premier-league/">Прогнозы на АПЛ</a> ·
     <a href="/guide/">Все разборы</a></p>
</div>""" % (options, "".join(all_rows), FILTER_JS)

    (OUT / "match-center" / "index.html").write_text(
        PAGE.format(
            title="Футбол сегодня: матчи, расписание и вероятности",
            description="Расписание и вероятности по 20 соревнованиям: тотал, "
            "углы, карточки, исход. Прогнозы в боте за 5 часов до матча. 18+",
            robots="",
            canonical="%s/match-center/" % BASE_URL,
            jsonld='{"@context":"https://schema.org","@type":"ItemList"}',
            content=index_content,
            bot=BOT_URL,
        ),
        encoding="utf-8",
    )

    by_competition: dict[str, list] = {}
    for match, forecast in prepared:
        by_competition.setdefault(match["competition_id"], []).append((match, forecast))
    slugs = []
    for competition_id, items in sorted(by_competition.items()):
        items.sort(key=lambda pair: pair[0]["kickoff_utc"])
        name = str(items[0][0]["name_ru"])
        slug = slugify(competition_id)
        slugs.append(slug)
        body = []
        for match, forecast in items:
            kickoff = match["kickoff_utc"].astimezone(MSK)
            home = html.escape(to_russian(match["home_team"]))
            away = html.escape(to_russian(match["away_team"]))
            body.append(
                '<tr><td>%s</td><td><a href="/match/%d/">%s — %s</a></td>'
                "<td>%s</td><td>%s</td><td>%s</td></tr>"
                % (
                    kickoff.strftime("%d.%m %H:%M"),
                    match["id"],
                    team(match["home_team"]),
                    team(match["away_team"]),
                    bar(forecast.total[2.5], "2,5"),
                    bar(forecast.corners[9.5], "9,5"),
                    bar(forecast.yellow[4.5], "4,5"),
                )
            )
        content = (
            "<h1>%s</h1><p class='muted'>Ближайшие матчи и вероятности по модели.</p>"
            "<table><thead><tr><th>Время</th><th>Матч</th><th>Тотал</th>"
            "<th>Углы</th><th>ЖК</th></tr></thead><tbody>%s</tbody></table>"
            % (html.escape("Матч-центр: %s" % name), "".join(body))
        )
        directory = OUT / "match-center" / slug
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "index.html").write_text(
            PAGE.format(
                title=html.escape("Прогнозы на %s — вероятности матчей | FOOTBALLINHO" % name),
                description=html.escape(
                    "%s: расписание и вероятности — тотал, углы, карточки. 18+" % name
                ),
                robots="",
                canonical="%s/match-center/%s/" % (BASE_URL, slug),
                jsonld='{"@context":"https://schema.org","@type":"ItemList"}',
                content=content,
                bot=BOT_URL,
            ),
            encoding="utf-8",
        )

    urls = [
        "/",
        "/prices.html",
        "/about.html",
        "/offer.html",
        "/terms.html",
        "/privacy.html",
        "/cookies.html",
        "/consent.html",
        "/rights.html",
        "/blog/",
        "/match-center/",
        "/today/",
        "/table/",
        "/archive/",
        "/schedule/",
        "/schedule/today/",
        "/schedule/tomorrow/",
        "/results/",
        "/russia/",
        "/partners/",
        "/invite/",
        "/line/",
        "/invite/",
        "/live/",
        "/predictions/premier-league/",
        "/guide/corners/",
        "/guide/probabilities/",
    ]
    blog_dir = OUT / "blog"
    if blog_dir.is_dir():
        urls += [
            "/blog/%s" % path.name
            for path in sorted(blog_dir.glob("*.html"))
            if path.name != "index.html" and "-day-" not in path.name
        ]
    urls += ["/match-center/%s/" % slug for slug in slugs]
    guide_dir = OUT / "guide"
    if guide_dir.is_dir():
        fixed = {"corners", "probabilities"}
        urls += [
            "/guide/%s/" % path.parent.name
            for path in sorted(guide_dir.glob("*/index.html"))
            if path.parent.name not in fixed
        ]
        urls.append("/guide/")
    season_dir = OUT / "season"
    if season_dir.is_dir():
        urls += [
            "/season/%s/" % path.parent.name for path in sorted(season_dir.glob("*/index.html"))
        ]
    archive_dir = OUT / "archive"
    if archive_dir.is_dir():
        urls += [
            "/archive/%s/" % path.relative_to(archive_dir).parent.as_posix()
            for path in sorted(archive_dir.rglob("index.html"))
        ]
    partner_dir = OUT / "p"
    if partner_dir.is_dir():
        urls += ["/p/%s/" % path.parent.name for path in sorted(partner_dir.glob("*/index.html"))]
    team_dir = OUT / "team"
    if team_dir.is_dir():
        urls += ["/team/%s/" % path.parent.name for path in sorted(team_dir.glob("*/index.html"))]
    if (OUT / "rss.xml").exists():
        urls.append("/rss.xml")
    results_dir = OUT / "results"
    if results_dir.is_dir():
        urls += [
            "/results/%s/" % path.parent.name for path in sorted(results_dir.glob("*/index.html"))
        ]
    schedule_dir = OUT / "schedule"
    if schedule_dir.is_dir():
        urls += [
            "/schedule/%s/" % path.parent.name
            for path in sorted(schedule_dir.glob("*/index.html"))
            if path.parent.name not in ("today", "tomorrow")
        ]
    table_dir = OUT / "table"
    if table_dir.is_dir():
        urls += ["/table/%s/" % path.parent.name for path in sorted(table_dir.glob("*/index.html"))]
    urls += ["/match/%d/" % match["id"] for match, _ in prepared]
    # Прошедшие матчи в окне индексации: страница с прогнозом, результатом и
    # статистикой. Пополняется порциями (NEW_MATCH_PAGES_PER_RUN), поэтому
    # в карту попадают только те, чья страница уже собрана.
    urls += [
        "/match/%d/" % mid
        for mid in window_ids
        if (match_dir / str(mid) / "index.html").exists()
    ]
    sitemap = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    from datetime import datetime as _dt

    def _lastmod(url: str) -> str:
        """Дата изменения страницы по файлу — поисковик видит, что обновлять."""
        clean = url.strip("/")
        if url == "/":
            path = OUT / "index.html"
        elif url.endswith(".html"):
            path = OUT / url.lstrip("/")
        else:
            path = OUT / clean / "index.html"
        try:
            return _dt.fromtimestamp(path.stat().st_mtime).date().isoformat()
        except OSError:
            return _dt.now().date().isoformat()

    # lastmod только там, где дата действительно что-то значит.
    # У матчей, таблиц, команд и расписаний страницы пересобираются каждый час:
    # если писать им сегодняшнюю дату, для Google «обновляется всё и всегда»,
    # и доверие к карте падает.
    fresh_prefixes = ("/match/", "/table/", "/team/", "/results/", "/schedule/", "/live/")
    sitemap += [
        (
            "  <url><loc>%s%s</loc></url>" % (BASE_URL, url)
            if url.startswith(fresh_prefixes)
            else "  <url><loc>%s%s</loc><lastmod>%s</lastmod></url>"
            % (BASE_URL, url, _lastmod(url))
        )
        for url in urls
    ]
    sitemap.append("</urlset>")
    (OUT / "sitemap.xml").write_text("\n".join(sitemap) + "\n", encoding="utf-8")
    print(
        "матчей: %d | соревнований: %d | url в sitemap: %d" % (len(prepared), len(slugs), len(urls))
    )


if __name__ == "__main__":
    asyncio.run(build())
