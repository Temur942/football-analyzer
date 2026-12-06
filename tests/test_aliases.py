"""Тесты сопоставления названий: ошибка здесь искажает сравнение с рынком."""

from football_analyzer.analysis.aliases import MIN_COVERAGE, coverage_ok, match_all, similarity


def test_man_united_is_not_city():
    ours = {"epl": {"Manchester City", "Manchester United"}}
    theirs = {"epl": {"Man City", "Man United"}}
    rows, unmatched = match_all(ours, theirs)
    mapping = {name: our for _, name, our, _ in rows}
    assert mapping["Man United"] == "Manchester United"
    assert mapping["Man City"] == "Manchester City"
    assert not unmatched


def test_transliteration_differences():
    ours = {
        "esp-la-liga": {"Deportivo"},
        "por-primeira-liga": {"Sporting CP"},
        "fra-ligue-1": {"Paris Saint-Germain"},
    }
    theirs = {
        "esp-la-liga": {"La Coruna"},
        "por-primeira-liga": {"Sp Lisbon"},
        "fra-ligue-1": {"Paris SG"},
    }
    rows, _ = match_all(ours, theirs)
    mapping = {name: our for _, name, our, _ in rows}
    assert mapping["La Coruna"] == "Deportivo"
    assert mapping["Sp Lisbon"] == "Sporting CP"
    assert mapping["Paris SG"] == "Paris Saint-Germain"


def test_ambiguous_name_is_rejected():
    ours = {"x": {"Alpha FC", "Alphabet United"}}
    theirs = {"x": {"Alph"}}
    rows, unmatched = match_all(ours, theirs)
    assert not rows
    assert unmatched


def test_subset_names_match():
    assert similarity("Brighton", "Brighton & Hove Albion") >= 0.75
    assert similarity("Tottenham", "Tottenham Hotspur") >= 0.75


def test_coverage_threshold():
    assert coverage_ok(1.0)
    assert coverage_ok(MIN_COVERAGE)
    assert not coverage_ok(MIN_COVERAGE - 0.01)
    assert not coverage_ok(0.888)
