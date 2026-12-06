"""Текстовый разбор матча без языковых моделей.

Legalbet берёт интервью, составы и травмы — таких источников у нас нет.
Зато есть база: форма, серии, домашние и гостевые серии, очные встречи,
ожидаемые голы, углы, карточки, место в таблице и средние по турниру.
Из этих чисел собирается связный разбор.

Правило: каждое утверждение опирается на число из базы.
"""

from __future__ import annotations

import re
from datetime import datetime

from football_analyzer.analysis.forecast import Forecast
from football_analyzer.analysis.poisson import score_matrix

RESULT_FORMS = {
    "В": ("победа", "победы", "побед"),
    "Н": ("ничья", "ничьи", "ничьих"),
    "П": ("поражение", "поражения", "поражений"),
}

# После «из N» нужен родительный падеж: «из 4 поражений», «из 2 побед».
RESULT_GENITIVE = {
    "В": ("победы", "побед", "побед"),
    "Н": ("ничьей", "ничьих", "ничьих"),
    "П": ("поражения", "поражений", "поражений"),
}

OUTCOMES = ["победа хозяев", "ничья", "победа гостей"]


def _plural(number: int, one: str, few: str, many: str) -> str:
    if number % 10 == 1 and number % 100 != 11:
        return one
    if 2 <= number % 10 <= 4 and not 12 <= number % 100 <= 14:
        return few
    return many


def _points_word(number: int) -> str:
    return _plural(number, "процентный пункт", "процентных пункта", "процентных пунктов")


def _result(goals_for: int, goals_against: int) -> str:
    if goals_for > goals_against:
        return "В"
    if goals_for == goals_against:
        return "Н"
    return "П"


def _scores(matches: list, team_key: str) -> list[tuple[int, int]]:
    out = []
    for match in matches:
        is_home = match["home_team"] == team_key
        goals_for = int(match["home_goals"]) if is_home else int(match["away_goals"])
        goals_against = int(match["away_goals"]) if is_home else int(match["home_goals"])
        out.append((goals_for, goals_against))
    return out


def _summary(matches: list, team_key: str) -> dict:
    scores = _scores(matches, team_key)
    results = [_result(gf, ga) for gf, ga in scores]
    wins = results.count("В")
    draws = results.count("Н")
    losses = results.count("П")
    scored = sum(gf for gf, _ in scores)
    conceded = sum(ga for _, ga in scores)
    streak = ""
    if results:
        first = results[0]
        length = 0
        for item in results:
            if item == first:
                length += 1
            else:
                break
        if length >= 2:
            streak = "серия из %d %s подряд" % (length, _plural(length, *RESULT_GENITIVE[first]))
    return {
        "results": results,
        "wins": wins,
        "draws": draws,
        "losses": losses,
        "scored": scored,
        "conceded": conceded,
        "streak": streak,
        "played": len(results),
        "points": wins * 3 + draws,
    }


def _form_section(team_ru: str, team_key: str, matches: list, lam: float | None) -> tuple[str, str]:
    overall = matches[:10]
    home = [m for m in matches if m["home_team"] == team_key][:10]
    away = [m for m in matches if m["away_team"] == team_key][:10]
    if not overall:
        return (
            "«%s»: форма" % team_ru,
            "<p>В нашей базе нет завершённых матчей этой команды — форма не оценивается.</p>",
        )

    data = _summary(overall, team_key)
    parts = [
        "В последних %d %s: <b>%d В · %d Н · %d П</b>, мячи %d:%d."
        % (
            data["played"],
            _plural(data["played"], "матче", "матчах", "матчах"),
            data["wins"],
            data["draws"],
            data["losses"],
            data["scored"],
            data["conceded"],
        ),
        "Последовательность: %s." % " ".join(data["results"]),
    ]
    if data["streak"]:
        parts.append("Сейчас у команды %s." % data["streak"])
    average = "В среднем %.2f забитых и %.2f пропущенных за матч." % (
        data["scored"] / data["played"],
        data["conceded"] / data["played"],
    )
    if lam is not None:
        average += " Модель ждёт <b>%.2f</b> гола." % lam
    parts.append(average)

    for label, subset in (("Дома", home), ("В гостях", away)):
        if len(subset) < 3:
            continue
        sub = _summary(subset, team_key)
        parts.append(
            "%s: %d В · %d Н · %d П, мячи %d:%d в последних %d %s."
            % (
                label,
                sub["wins"],
                sub["draws"],
                sub["losses"],
                sub["scored"],
                sub["conceded"],
                sub["played"],
                _plural(sub["played"], "матче", "матчах", "матчах"),
            )
        )
        if sub["losses"] == 0:
            parts.append("Без поражений в этой серии.")
        elif sub["wins"] == 0:
            parts.append("Ни одной победы в этой серии.")

    if len(overall) >= 8:
        parts.append(
            "Очки на отрезках: %d в последних 5 и %d в последних %d."
            % (
                _summary(overall[:5], team_key)["points"],
                _summary(overall[:15], team_key)["points"],
                len(overall[:15]),
            )
        )

    corners = [
        (m["home_corners"] or 0) + (m["away_corners"] or 0)
        for m in overall
        if m["home_corners"] is not None and m["away_corners"] is not None
    ]
    cards = [
        (m["home_yellow"] or 0) + (m["away_yellow"] or 0)
        for m in overall
        if m["home_yellow"] is not None and m["away_yellow"] is not None
    ]
    if len(corners) >= 3:
        parts.append(
            "По факту в этих матчах в среднем %.1f угла и %.1f ЖК."
            % (sum(corners) / len(corners), sum(cards) / len(cards) if cards else 0.0)
        )

    scored_matches = sum(1 for gf, _ in _scores(overall, team_key) if gf > 0)
    if scored_matches >= 7:
        parts.append("Забивала в %d из %d матчей." % (scored_matches, data["played"]))
    elif scored_matches <= 3:
        parts.append("Забивала лишь в %d из %d матчей." % (scored_matches, data["played"]))

    return ("«%s»: форма" % team_ru, "<p>%s</p>" % " ".join(parts))


def _last_matches_section(team_ru: str, team_key: str, matches: list, name_of) -> tuple[str, str]:
    rows = []
    for match in matches[:5]:
        kickoff = match["kickoff_utc"]
        is_home = match["home_team"] == team_key
        opponent = match["away_team"] if is_home else match["home_team"]
        goals_for = int(match["home_goals"]) if is_home else int(match["away_goals"])
        goals_against = int(match["away_goals"]) if is_home else int(match["home_goals"])
        rows.append(
            "<tr><td>%s</td><td>%s</td><td>%s</td><td>%d:%d</td><td>%s</td></tr>"
            % (
                kickoff.strftime("%d.%m"),
                "дома" if is_home else "в гостях",
                name_of(opponent),
                goals_for,
                goals_against,
                _result(goals_for, goals_against),
            )
        )
    if not rows:
        return ("«%s»: последние матчи" % team_ru, "<p>Нет данных.</p>")
    return (
        "«%s»: последние матчи" % team_ru,
        "<table><thead><tr><th>Дата</th><th>Поле</th><th>Соперник</th><th>Счёт</th>"
        "<th>Итог</th></tr></thead><tbody>%s</tbody></table>" % "".join(rows),
    )


def _h2h_section(home_key: str, away_key: str, home_ru: str, away_ru: str, h2h: list, name_of):
    if not h2h:
        return (
            "Очные встречи",
            "<p>За три сезона нашей базы команды не встречались. Опираемся на форму "
            "и общие показатели в турнире.</p>",
        )
    wins = draws = losses = 0
    goals_for = goals_against = 0
    for match in h2h[:8]:
        home_is_first = match["home_team"] == home_key
        first = int(match["home_goals"]) if home_is_first else int(match["away_goals"])
        second = int(match["away_goals"]) if home_is_first else int(match["home_goals"])
        goals_for += first
        goals_against += second
        if first > second:
            wins += 1
        elif first == second:
            draws += 1
        else:
            losses += 1
    sample = h2h[:8]
    rows = "".join(
        "<tr><td>%s</td><td>%s — %s</td><td>%d:%d</td></tr>"
        % (
            match["kickoff_utc"].strftime("%d.%m.%Y"),
            name_of(match["home_team"]),
            name_of(match["away_team"]),
            int(match["home_goals"]),
            int(match["away_goals"]),
        )
        for match in sample
    )
    return (
        "Очные встречи",
        "<p>В базе %d %s: «%s» выиграла %d, %d %s вничью, «%s» — %d. "
        "Общий счёт %d:%d.</p>"
        "<table><thead><tr><th>Дата</th><th>Матч</th><th>Счёт</th></tr></thead>"
        "<tbody>%s</tbody></table>"
        % (
            len(sample),
            _plural(len(sample), "встреча", "встречи", "встреч"),
            home_ru,
            wins,
            draws,
            _plural(draws, "закончилась", "закончились", "закончились"),
            away_ru,
            losses,
            goals_for,
            goals_against,
            rows,
        ),
    )


def _standing_section(team_ru: str, position) -> tuple[str, str]:
    if not position:
        return ("Место в таблице", "<p>Таблицу на этот момент не считаем.</p>")
    place, points, gap = position
    text = "«%s» идёт <b>%d-м</b> с %d %s." % (
        team_ru,
        place,
        points,
        _plural(points, "очком", "очками", "очками"),
    )
    if gap and gap > 0:
        text += " Отставание от лидера — %d %s." % (gap, _plural(gap, "очко", "очка", "очков"))
    return ("Место в таблице", "<p>%s</p>" % text)


def _league_section(competition_name: str, averages: dict, forecast: Forecast) -> tuple[str, str]:
    corners = averages.get("corners") or 0.0
    cards = averages.get("cards") or 0.0
    if corners <= 0 and cards <= 0:
        return ("Средние по турниру", "<p>Данных по турниру пока мало.</p>")
    model_corners = forecast.lam_corners_home + forecast.lam_corners_away
    model_cards = forecast.lam_yellow_home + forecast.lam_yellow_away
    compare = "выше" if model_corners > corners else "ниже"
    return (
        "Средние по турниру",
        "<p>В турнире в среднем %.1f углов и %.1f ЖК за матч. "
        "Модель ждёт %.1f угла и %.1f ЖК — по углам это %s среднего.</p>"
        % (corners, cards, model_corners, model_cards, compare),
    )


def _market_section(
    prediction: dict | None, market: dict | None, home_goals: int, away_goals: int
) -> tuple[str, str]:
    """Что говорила модель, что рынок и что случилось — исход и тотал."""
    actual = (
        OUTCOMES[0]
        if home_goals > away_goals
        else OUTCOMES[1]
        if home_goals == away_goals
        else OUTCOMES[2]
    )
    total_goals = home_goals + away_goals
    over_actual = total_goals > 2.5

    model_lines: list[str] = []
    verdicts: list[str] = []
    if prediction:
        probs = [
            float(prediction.get("p_home", 0)),
            float(prediction.get("p_draw", 0)),
            float(prediction.get("p_away", 0)),
        ]
        pick = OUTCOMES[probs.index(max(probs))]
        short = {"победа хозяев": "хозяев", "ничья": "ничью", "победа гостей": "гостей"}[pick]
        model_lines.append("П1 %.0f%% · Х %.0f%% · П2 %.0f%%." % tuple(p * 100 for p in probs))
        verdicts.append(
            "исход — модель ставила на %s, %s" % (short, "верно" if pick == actual else "ошиблась")
        )
        totals = prediction.get("total") or {}
        if "2.5" in totals:
            model_over = float(totals["2.5"])
            model_lines.append("Тотал 2,5 больше — %.0f%%." % (model_over * 100))
            verdicts.append(
                "тотал — модель ждала %s, %s"
                % (
                    "больше" if model_over > 0.5 else "меньше",
                    "верно" if (model_over > 0.5) == over_actual else "ошиблась",
                )
            )

    market_lines: list[str] = []
    if market:
        h, d, a = market["1x2"]
        market_lines.append("П1 %.0f%% · Х %.0f%% · П2 %.0f%%" % (h * 100, d * 100, a * 100))
        if "over25" in market:
            market_lines.append("тотал 2,5 больше — %.0f%%" % (market["over25"] * 100))

    if not model_lines and not market_lines:
        return ("Модель и рынок", "<p>Прогноз и коэффициенты на этот матч не сохранились.</p>")

    parts = []
    if model_lines:
        parts.append("Модель: %s" % " ".join(model_lines))
    if market_lines:
        parts.append("Рынок: %s (без маржи)." % "; ".join(market_lines))
    text = "<p>%s</p>" % " ".join(parts)
    if verdicts:
        text += "<p>По факту (%d:%d, %s): %s.</p>" % (
            home_goals,
            away_goals,
            "больше 2,5" if over_actual else "меньше 2,5",
            "; ".join(verdicts),
        )
    return ("Модель и рынок", text)


def _russian_decimals(sections: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Русская десятичная запятая; в таблицах есть даты — их не трогаем."""
    return [
        (heading, re.sub(r"(\d)\.(\d)", r"\1,\2", body) if "<table" not in body else body)
        for heading, body in sections
    ]


def build_narrative(
    forecast: Forecast,
    *,
    home_key: str,
    away_key: str,
    home_ru: str,
    away_ru: str,
    kickoff: datetime,
    home_matches: list,
    away_matches: list,
    h2h: list,
    rho: float,
    name_of=None,
    positions: dict | None = None,
    league_averages: dict | None = None,
) -> list[tuple[str, str]]:
    """Разбор предстоящего матча."""
    name_of = name_of or (lambda name: name)
    sections: list[tuple[str, str]] = []

    if positions:
        sections.append(_standing_section(home_ru, positions.get(home_key)))
        sections.append(_standing_section(away_ru, positions.get(away_key)))

    sections.append(_form_section(home_ru, home_key, home_matches, forecast.lam_home))
    sections.append(_form_section(away_ru, away_key, away_matches, forecast.lam_away))
    sections.append(_last_matches_section(home_ru, home_key, home_matches, name_of))
    sections.append(_last_matches_section(away_ru, away_key, away_matches, name_of))
    sections.append(_h2h_section(home_key, away_key, home_ru, away_ru, h2h, name_of))

    favourite_home = forecast.p_home > forecast.p_away
    gap = round(abs(forecast.p_home - forecast.p_away) * 100)
    if gap < 8:
        verdict = "Матч близок к равному: разница между победами — всего %d %s." % (
            gap,
            _points_word(gap),
        )
    elif favourite_home:
        verdict = "Модель отдаёт предпочтение хозяевам: перевес %d %s." % (gap, _points_word(gap))
    else:
        verdict = "Модель отдаёт предпочтение гостям: перевес %d %s." % (gap, _points_word(gap))
    sections.append(
        (
            "Почему такой фаворит",
            "<p>%s Ожидаемые голы: «%s» — %.2f, «%s» — %.2f, суммарно %.2f. "
            "Домашнее преимущество уже внутри этих чисел.</p>"
            % (
                verdict,
                home_ru,
                forecast.lam_home,
                away_ru,
                forecast.lam_away,
                forecast.lam_home + forecast.lam_away,
            ),
        )
    )

    dc = [
        ("1Х", forecast.p_home + forecast.p_draw),
        ("12", forecast.p_home + forecast.p_away),
        ("Х2", forecast.p_draw + forecast.p_away),
    ]
    best = max(dc, key=lambda item: item[1])
    sections.append(
        (
            "Шансы команд",
            "<p>Победа «%s» — <b>%.0f%%</b>, ничья — <b>%.0f%%</b>, победа «%s» — "
            "<b>%.0f%%</b>.</p><p>Двойной шанс: 1Х — %.0f%%, 12 — %.0f%%, Х2 — %.0f%%. "
            "Самый вероятный вариант страховки — <b>%s</b> (%.0f%%).</p>"
            % (
                home_ru,
                forecast.p_home * 100,
                forecast.p_draw * 100,
                away_ru,
                forecast.p_away * 100,
                dc[0][1] * 100,
                dc[1][1] * 100,
                dc[2][1] * 100,
                best[0],
                best[1] * 100,
            ),
        )
    )

    totals = [
        "больше %s — <b>%.0f%%</b>" % (str(line).replace(".", ","), forecast.total[line] * 100)
        for line in (1.5, 2.5, 3.5)
        if line in forecast.total
    ]
    if totals:
        sections.append(
            (
                "Тотал матча",
                "<p>Ожидаемая результативность — %.2f %s. %s.</p>"
                % (
                    forecast.lam_home + forecast.lam_away,
                    _plural(
                        int(round(forecast.lam_home + forecast.lam_away)),
                        "гол",
                        "гола",
                        "голов",
                    ),
                    "; ".join(totals),
                ),
            )
        )

    matrix = score_matrix(forecast.lam_home, forecast.lam_away, rho)
    both = sum(matrix[h][a] for h in range(1, len(matrix)) for a in range(1, len(matrix[h])))
    individual = [
        "%s больше %s — %.0f%%" % (label, str(line).replace(".", ","), values[line] * 100)
        for label, values in ((home_ru, forecast.home_goals), (away_ru, forecast.away_goals))
        for line in (1.5, 2.5)
        if line in values
    ]
    sections.append(
        (
            "Обе забьют и индивидуальные тоталы",
            "<p>Обе команды забьют — <b>%.0f%%</b>.</p><p>%s.</p>"
            % (both * 100, "; ".join(individual) if individual else "Данных мало"),
        )
    )

    win_by_two = sum(
        matrix[h][a] for h in range(len(matrix)) for a in range(len(matrix[h])) if h - a >= 2
    )
    sections.append(
        (
            "Фора",
            "<p>Победа «%s» с разницей в два мяча и больше — <b>%.0f%%</b>. "
            "«%s» не проиграет (фора +1) — <b>%.0f%%</b>.</p>"
            % (home_ru, win_by_two * 100, away_ru, (forecast.p_draw + forecast.p_away) * 100),
        )
    )

    corners = ", ".join(
        "больше %s — %.0f%%" % (str(line).replace(".", ","), forecast.corners[line] * 100)
        for line in (8.5, 9.5, 10.5)
        if line in forecast.corners
    )
    cards = ", ".join(
        "больше %s — %.0f%%" % (str(line).replace(".", ","), forecast.yellow[line] * 100)
        for line in (3.5, 4.5, 5.5)
        if line in forecast.yellow
    )
    sections.append(
        (
            "Углы и карточки",
            "<p>Ожидаемые углы — %.1f (у «%s» %.1f, у «%s» %.1f): %s.</p>"
            "<p>Ожидаемые жёлтые — %.1f (у «%s» %.1f, у «%s» %.1f): %s.</p>"
            % (
                forecast.lam_corners_home + forecast.lam_corners_away,
                home_ru,
                forecast.lam_corners_home,
                away_ru,
                forecast.lam_corners_away,
                corners,
                forecast.lam_yellow_home + forecast.lam_yellow_away,
                home_ru,
                forecast.lam_yellow_home,
                away_ru,
                forecast.lam_yellow_away,
                cards,
            ),
        )
    )

    if league_averages:
        sections.append(_league_section("", league_averages, forecast))

    sections.append(
        (
            "Чего модель не знает",
            "<p>Расчёт не учитывает травмы, дисквалификации, ротацию под еврокубки, "
            "погоду и мотивацию в конце сезона. Это вероятности по истории, а не гарантия "
            "результата. 18+</p>",
        )
    )
    return _russian_decimals(sections)


def build_facts(
    *,
    home_key: str,
    away_key: str,
    home_ru: str,
    away_ru: str,
    kickoff: datetime,
    home_matches: list,
    away_matches: list,
    h2h: list,
    result_text: str,
    home_goals: int,
    away_goals: int,
    name_of=None,
    referee: str | None = None,
    prediction: dict | None = None,
    market: dict | None = None,
) -> list[tuple[str, str]]:
    """Разбор прошедшего матча: форма перед игрой, очные, итог, арбитр."""
    name_of = name_of or (lambda name: name)
    before_home = [m for m in home_matches if m["kickoff_utc"] < kickoff][:10]
    before_away = [m for m in away_matches if m["kickoff_utc"] < kickoff][:10]
    before_h2h = [m for m in h2h if m["kickoff_utc"] < kickoff][:8]
    sections = [
        ("Итог", "<p>%s</p>" % result_text),
        _market_section(prediction, market, home_goals, away_goals),
        _form_section(home_ru, home_key, before_home, None),
        _form_section(away_ru, away_key, before_away, None),
        _h2h_section(home_key, away_key, home_ru, away_ru, before_h2h, name_of),
    ]
    if referee:
        sections.append(("Арбитр", "<p>Матч обслуживал %s.</p>" % referee))
    return _russian_decimals(sections)
