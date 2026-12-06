"""Текстовый разбор матча без языковых моделей.

Legalbet берёт интервью, составы и травмы — у нас таких источников нет.
Зато есть база: форма, серии, очные, ожидаемые голы, углы, карточки.
Из этих чисел собирается связный разбор на 2–4 тысячи знаков, который
поисковик считает текстом, а человек — объяснением, откуда взялись проценты.

Правило: каждое утверждение опирается на число из базы. Никаких «может быть».
"""

from __future__ import annotations

from datetime import datetime

from football_analyzer.analysis.forecast import Forecast
from football_analyzer.analysis.poisson import score_matrix

RESULT_WORD = {"В": "победа", "Н": "ничья", "П": "поражение"}


def _plural(number: int, one: str, few: str, many: str) -> str:
    if number % 10 == 1 and number % 100 != 11:
        return one
    if 2 <= number % 10 <= 4 and not 12 <= number % 100 <= 14:
        return few
    return many


def _result(goals_for: int, goals_against: int) -> str:
    if goals_for > goals_against:
        return "В"
    if goals_for == goals_against:
        return "Н"
    return "П"


def _form_line(results: list[str]) -> str:
    return " ".join(results) if results else "—"


def _streak(results: list[str]) -> str:
    if not results:
        return ""
    first = results[0]
    length = 0
    for item in results:
        if item == first:
            length += 1
        else:
            break
    if length < 2:
        return ""
    return "серия из %d %s подряд" % (
        length,
        _plural(length, RESULT_WORD[first], RESULT_WORD[first] + "х", RESULT_WORD[first] + "й"),
    )


def _form_block(
    team_ru: str, matches: list, venue: str | None = None
) -> tuple[int, int, int, int, int, list[str]]:
    wins = draws = losses = scored = conceded = 0
    results: list[str] = []
    for match in matches:
        is_home = match["home_team"] == team_ru or match.get("team") == team_ru
        goals_for = int(match["home_goals"]) if is_home else int(match["away_goals"])
        goals_against = int(match["away_goals"]) if is_home else int(match["home_goals"])
        outcome = _result(goals_for, goals_against)
        results.append(outcome)
        scored += goals_for
        conceded += goals_against
        if outcome == "В":
            wins += 1
        elif outcome == "Н":
            draws += 1
        else:
            losses += 1
    return wins, draws, losses, scored, conceded, results


def build_narrative(
    forecast: Forecast,
    *,
    competition_name: str = "",
    home_key: str,
    away_key: str,
    home_ru: str,
    away_ru: str,
    kickoff: datetime,
    home_matches: list,
    away_matches: list,
    h2h: list,
    rho: float,
) -> list[tuple[str, str]]:
    """Собрать разделы разбора: (заголовок, HTML-абзац)."""
    sections: list[tuple[str, str]] = []

    pairs = [
        (home_ru, home_key, forecast.lam_home, home_matches),
        (away_ru, away_key, forecast.lam_away, away_matches),
    ]

    # 1. Форма
    for team_ru, team_key, lam, matches in pairs:
        matches = [m for m in matches if m["home_goals"] is not None][:10]
        if not matches:
            sections.append(
                (
                    "Форма «%s»" % team_ru,
                    "<p>В нашей базе пока нет завершённых матчей "
                    "этой команды — форма не оценивается.</p>",
                )
            )
            continue
        wins, draws, losses, scored, conceded, results = _form_block(team_key, matches)
        played = len(matches)
        streak = _streak(results)
        # Домашняя и гостевая серии — по тем же матчам
        texts = [
            "«%s» в последних %d %s: <b>%d В · %d Н · %d П</b>, мячи %d:%d."
            % (
                team_ru,
                played,
                _plural(played, "матче", "матчах", "матчах"),
                wins,
                draws,
                losses,
                scored,
                conceded,
            ),
            "Форма: %s." % _form_line(results),
        ]
        if streak:
            texts.append("Сейчас у команды %s." % streak)
        texts.append(
            "Средняя результативность — %.2f забитых и %.2f пропущенных за матч, "
            "ожидаемые голы модели на этот матч — <b>%.2f</b>."
            % (scored / played, conceded / played, lam)
        )
        sections.append(("Форма «%s»" % team_ru, "<p>%s</p>" % " ".join(texts)))

    # 2. Очные встречи
    if h2h:
        wins = draws = losses = 0
        goals_for = goals_against = 0
        for match in h2h[:8]:
            home_is_first = match["home_team"] == home_key
            first_goals = int(match["home_goals"]) if home_is_first else int(match["away_goals"])
            second_goals = int(match["away_goals"]) if home_is_first else int(match["home_goals"])
            goals_for += first_goals
            goals_against += second_goals
            if first_goals > second_goals:
                wins += 1
            elif first_goals == second_goals:
                draws += 1
            else:
                losses += 1
        sections.append(
            (
                "Очные встречи",
                "<p>В нашей базе %d %s. «%s» выиграла %d, %d %s вничью, "
                "%d %s «%s». Общий счёт очных — %d:%d.</p>"
                % (
                    len(h2h[:8]),
                    _plural(len(h2h[:8]), "встреча", "встречи", "встреч"),
                    home_ru,
                    wins,
                    draws,
                    _plural(draws, "закончилась", "закончились", "закончились"),
                    losses,
                    _plural(losses, "проиграла", "проиграла", "проиграла"),
                    away_ru,
                    goals_for,
                    goals_against,
                ),
            )
        )
    else:
        sections.append(
            (
                "Очные встречи",
                "<p>За время нашей истории (три сезона) эти команды не встречались. "
                "Опираемся только на текущую форму и общие показатели в турнире.</p>",
            )
        )

    # 3. Почему такой фаворит
    favourite = home_ru if forecast.p_home > forecast.p_away else away_ru
    gap = abs(forecast.p_home - forecast.p_away) * 100
    if gap < 8:
        verdict = (
            "Модель считает матч близким к равному: разница между победами — "
            "всего %.0f процентных пункта." % gap
        )
    else:
        verdict = (
            "Модель отдаёт предпочтение «%s»: разница между победами — %.0f процентных пунктов."
            % (favourite, gap)
        )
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

    # 4. Шансы и двойной шанс
    double_chance = [
        ("1Х", forecast.p_home + forecast.p_draw),
        ("12", forecast.p_home + forecast.p_away),
        ("Х2", forecast.p_draw + forecast.p_away),
    ]
    best_dc = max(double_chance, key=lambda item: item[1])
    sections.append(
        (
            "Шансы команд",
            "<p>Победа «%s» — <b>%.0f%%</b>, ничья — <b>%.0f%%</b>, победа «%s» — <b>%.0f%%</b>. "
            "</p><p>Двойной шанс: 1Х — %.0f%%, 12 — %.0f%%, Х2 — %.0f%%. "
            "Самый вероятный исход страховки — <b>%s</b> (%.0f%%).</p>"
            % (
                home_ru,
                forecast.p_home * 100,
                forecast.p_draw * 100,
                away_ru,
                forecast.p_away * 100,
                double_chance[0][1] * 100,
                double_chance[1][1] * 100,
                double_chance[2][1] * 100,
                best_dc[0],
                best_dc[1] * 100,
            ),
        )
    )

    # 5. Тоталы
    totals_text = []
    for line in (1.5, 2.5, 3.5):
        if line in forecast.total:
            totals_text.append(
                "больше %s — <b>%.0f%%</b>"
                % (str(line).replace(".", ","), forecast.total[line] * 100)
            )
    if totals_text:
        sections.append(
            (
                "Тотал матча",
                "<p>Ожидаемая результативность — %.2f %s. "
                "%s. При такой оценке %s.</p>"
                % (
                    forecast.lam_home + forecast.lam_away,
                    _plural(
                        int(round(forecast.lam_home + forecast.lam_away)),
                        "гол",
                        "гола",
                        "голов",
                    ),
                    ", ".join(totals_text),
                    "верхний тотал выглядит вероятнее нижнего"
                    if forecast.total.get(2.5, 0) > 0.5
                    else "низовой сценарий вероятнее",
                ),
            )
        )

    # 6. Обе забьют и индивидуальные тоталы
    matrix = score_matrix(forecast.lam_home, forecast.lam_away, rho)
    both = sum(matrix[h][a] for h in range(1, len(matrix)) for a in range(1, len(matrix[h])))
    individual = []
    for label, values in (
        (home_ru, forecast.home_goals),
        (away_ru, forecast.away_goals),
    ):
        for line in (1.5, 2.5):
            if line in values:
                individual.append(
                    "%s больше %s — %.0f%%"
                    % (label, str(line).replace(".", ","), values[line] * 100)
                )
    sections.append(
        (
            "Обе забьют и индивидуальные тоталы",
            "<p>Обе команды забьют — <b>%.0f%%</b>. %s.</p>"
            % (both * 100, "; ".join(individual) if individual else ""),
        )
    )

    # 7. Фора
    win_by_two = sum(
        matrix[h][a] for h in range(len(matrix)) for a in range(len(matrix[h])) if h - a >= 2
    )
    away_not_lose = forecast.p_draw + forecast.p_away
    sections.append(
        (
            "Фора",
            "<p>Победа «%s» с разницей в два мяча и больше — <b>%.0f%%</b>. "
            "«%s» не проиграет (фора +1) — <b>%.0f%%</b>.</p>"
            % (home_ru, win_by_two * 100, away_ru, away_not_lose * 100),
        )
    )

    # 8. Углы и карточки
    corners_text = ", ".join(
        "больше %s — %.0f%%" % (str(line).replace(".", ","), forecast.corners[line] * 100)
        for line in (8.5, 9.5, 10.5)
        if line in forecast.corners
    )
    cards_text = ", ".join(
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
                corners_text,
                forecast.lam_yellow_home + forecast.lam_yellow_away,
                home_ru,
                forecast.lam_yellow_home,
                away_ru,
                forecast.lam_yellow_away,
                cards_text,
            ),
        )
    )

    # 9. Честная оговорка
    sections.append(
        (
            "Чего модель не знает",
            "<p>Расчёт не учитывает травмы, дисквалификации, ротацию под еврокубки, "
            "погоду и мотивацию в конце сезона. Это вероятности по истории, а не гарантия "
            "результата. 18+</p>",
        )
    )
    return sections
