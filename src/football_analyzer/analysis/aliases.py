"""Сопоставление названий команд рынка и нашей базы.

Вынесено из scripts/build_aliases.py, чтобы покрыть тестами: ошибка
«Man United → Manchester City» стоила нам 11% покрытия и искажала
сравнение с рынком.
"""

from __future__ import annotations

import difflib
import re
import unicodedata

# Ниже этого покрытия алиасы считаются сломанными: цена ошибки —
# неверное сравнение с рынком на всех страницах.
MIN_COVERAGE = 0.95
MIN_SCORE = 0.75
MIN_MARGIN = 0.05

EXPAND = {
    "man": "manchester",
    "utd": "united",
    "nottm": "nottingham",
    "wolves": "wolverhampton",
    "spurs": "tottenham",
    "qpr": "queens park rangers",
    "wba": "west bromwich albion",
    "ath": "athletic",
    "ath madrid": "atletico madrid",
    "ath bilbao": "athletic club",
    "inter": "internazionale",
    "gladbach": "borussia monchengladbach",
    "mgladbach": "borussia monchengladbach",
    "hertha": "hertha berlin",
    "psg": "paris saint germain",
    "leipzig": "rb leipzig",
    "betis": "real betis",
    "sociedad": "real sociedad",
    "oviedo": "real oviedo",
    "vallecano": "rayo vallecano",
    "santander": "racing santander",
    "la coruna": "deportivo",
    "coruna": "deportivo",
    "celta": "celta vigo",
    "espanol": "espanyol",
    "verona": "hellas verona",
    "ssc": "napoli",
}

MANUAL = {
    ("eng-premier-league", "Man City"): "Manchester City",
    ("eng-premier-league", "Man United"): "Manchester United",
    ("eng-premier-league", "Nott'm Forest"): "Nottingham Forest",
    ("eng-premier-league", "Wolves"): "Wolverhampton Wanderers",
    ("eng-premier-league", "Tottenham"): "Tottenham Hotspur",
    ("eng-premier-league", "West Ham"): "West Ham United",
    ("eng-premier-league", "Newcastle"): "Newcastle United",
    ("eng-premier-league", "Bournemouth"): "AFC Bournemouth",
    ("eng-premier-league", "Brighton"): "Brighton & Hove Albion",
    ("eng-premier-league", "Coventry"): "Coventry City",
    ("eng-premier-league", "Hull"): "Hull City",
    ("eng-premier-league", "Ipswich"): "Ipswich Town",
    ("eng-premier-league", "Leeds"): "Leeds United",
    ("eng-premier-league", "Leicester"): "Leicester City",
    ("eng-championship", "QPR"): "Queens Park Rangers",
    ("eng-championship", "Sheffield Weds"): "Sheffield Wednesday",
    ("eng-championship", "Sheffield Utd"): "Sheffield United",
    ("eng-championship", "West Brom"): "West Bromwich Albion",
    ("eng-championship", "Stoke"): "Stoke City",
    ("eng-championship", "Swansea"): "Swansea City",
    ("eng-championship", "Cardiff"): "Cardiff City",
    ("eng-championship", "West Ham"): "West Ham United",
    ("eng-championship", "Wolves"): "Wolverhampton Wanderers",
    ("esp-la-liga", "La Coruna"): "Deportivo",
    ("esp-la-liga", "Ath Bilbao"): "Athletic Club",
    ("esp-la-liga", "Ath Madrid"): "Atlético Madrid",
    ("esp-la-liga", "Sociedad"): "Real Sociedad",
    ("esp-la-liga", "Betis"): "Real Betis",
    ("esp-la-liga", "Oviedo"): "Real Oviedo",
    ("esp-la-liga", "Vallecano"): "Rayo Vallecano",
    ("esp-la-liga", "Santander"): "Racing Santander",
    ("esp-la-liga", "Celta"): "Celta Vigo",
    ("esp-la-liga", "Espanol"): "Espanyol",
    ("esp-la-liga", "Valladolid"): "Real Valladolid",
    ("esp-segunda", "Sociedad B"): "Real Sociedad II",
    ("esp-segunda", "Celta B"): "RC Celta Fortuna",
    ("ita-serie-a", "Inter"): "Internazionale",
    ("ita-serie-a", "Milan"): "AC Milan",
    ("ita-serie-a", "Roma"): "AS Roma",
    ("ita-serie-a", "Verona"): "Hellas Verona",
    ("ger-bundesliga", "FC Koln"): "FC Cologne",
    ("ger-bundesliga", "M'gladbach"): "Borussia Mönchengladbach",
    ("ger-2-bundesliga", "FC Koln"): "FC Cologne",
    ("fra-ligue-1", "Le Havre"): "Le Havre AC",
    ("fra-ligue-1", "Paris SG"): "Paris Saint-Germain",
    ("fra-ligue-1", "Rennes"): "Stade Rennais",
    ("fra-ligue-2", "Pau FC"): "Pau",
    ("por-primeira-liga", "Sp Lisbon"): "Sporting CP",
    ("tur-super-lig", "Amedspor"): "Amed SFK",
    ("tur-super-lig", "Bodrumspor"): "Bodrum FK",
    ("tur-super-lig", "Buyuksehyr"): "Istanbul Basaksehir",
    ("tur-super-lig", "Erzurumspor"): "Erzurum BB",
}


def normalize(value: str) -> str:
    value = unicodedata.normalize("NFD", value)
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.lower().replace("&", " and ")
    value = re.sub(r"[^a-z0-9 ]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def tokens(value: str) -> set[str]:
    words = normalize(value).split()
    out: set[str] = {EXPAND.get(word, word) for word in words}
    joined = " ".join(words)
    if joined in EXPAND:
        out.add(EXPAND[joined])
    return out


def similarity(source: str, candidate: str) -> float:
    left, right = tokens(source), tokens(candidate)
    if not left or not right:
        return 0.0
    if left & right:
        return max(len(left & right) / len(left | right), 0.8)
    return difflib.SequenceMatcher(None, " ".join(sorted(left)), " ".join(sorted(right))).ratio()


def match_all(
    ours: dict[str, set[str]], theirs: dict[str, set[str]]
) -> tuple[list[tuple[str, str, str, float]], list[tuple[str, str]]]:
    rows: list[tuple[str, str, str, float]] = []
    unmatched: list[tuple[str, str]] = []
    for competition, names in sorted(theirs.items()):
        candidates = ours.get(competition, set())
        if not candidates:
            continue
        for name in sorted(names):
            manual = MANUAL.get((competition, name))
            if manual and manual in candidates:
                rows.append((competition, name, manual, 1.0))
                continue
            scored = sorted(((similarity(name, cand), cand) for cand in candidates), reverse=True)
            best_score, best = scored[0] if scored else (0.0, "")
            second = scored[1][0] if len(scored) > 1 else 0.0
            if best and best_score >= MIN_SCORE and best_score - second >= MIN_MARGIN:
                rows.append((competition, name, best, round(best_score, 3)))
            else:
                unmatched.append((competition, name))
    return rows, unmatched


def coverage_ok(value: float) -> bool:
    """Достаточно ли покрытие, чтобы публиковать сравнение с рынком."""
    return value >= MIN_COVERAGE
