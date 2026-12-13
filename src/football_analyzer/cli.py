"""Командная строка проекта: ручные проходы и проверки.

Запуск:
    python -m football_analyzer.cli fetch-schedule --days 3
    python -m football_analyzer.cli competitions

Здесь нет ничего платного: только бесплатные источники расписания.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import sys
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiohttp

from football_analyzer.analysis.bridge import build_cross_model
from football_analyzer.analysis.forecast import build_forecast, render_text
from football_analyzer.analysis.ratings import MatchRow, fit_rates
from football_analyzer.analysis.service import fit_all_models
from football_analyzer.analysis.weather import forecast_at, geocode
from football_analyzer.competitions import active_competitions
from football_analyzer.config import Settings, get_settings
from football_analyzer.datasources.espn import ScheduleFetch, fetch_schedule
from football_analyzer.datasources.espn_history import discover_season
from football_analyzer.datasources.espn_stats import (
    fetch_summary,
    has_any_statistics,
    parse_officials,
    parse_summary,
    parse_venue,
)
from football_analyzer.models import Competition
from football_analyzer.scheduler.delivery import deliver_due
from football_analyzer.storage import db

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_PROBLEM = 1
EXIT_EMPTY = 2


def cmd_competitions(args: argparse.Namespace) -> int:
    competitions = active_competitions()
    if args.json:
        print(json.dumps([c.model_dump() for c in competitions], ensure_ascii=False, indent=2))
        return EXIT_OK
    print("=" * 74)
    print("  СОРЕВНОВАНИЯ В РАБОТЕ: %d" % len(competitions))
    print("=" * 74)
    for competition in competitions:
        print(
            "  %-34s %-18s ESPN: %s"
            % (competition.name_ru[:34], competition.country[:18], competition.espn or "—")
        )
    print("=" * 74)
    return EXIT_OK


def cmd_fetch_schedule(args: argparse.Namespace) -> int:
    settings = get_settings()
    competitions = active_competitions()
    if args.competition:
        wanted = set(args.competition)
        competitions = [c for c in competitions if c.id in wanted]
        missing = wanted - {c.id for c in competitions}
        if missing:
            print(
                "ОШИБКА: неизвестные соревнования: %s" % ", ".join(sorted(missing)), file=sys.stderr
            )
            return EXIT_PROBLEM

    result = asyncio.run(
        fetch_schedule(
            competitions,
            days_ahead=args.days,
            days_back=args.back,
            timeout_seconds=settings.http_timeout_seconds,
        )
    )

    if args.json:
        print(
            json.dumps(
                {
                    "fixtures": [
                        {
                            **fixture.model_dump(mode="json"),
                        }
                        for fixture in result.fixtures
                    ],
                    "requests": result.requests,
                    "errors": result.errors,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print("=" * 96)
        print(
            "  РАСПИСАНИЕ: %d матчей, %d запросов к источнику"
            % (len(result.fixtures), result.requests)
        )
        print("=" * 96)
        for fixture in result.fixtures:
            print(
                "  %s UTC  %-30s %-28s — %-28s %s"
                % (
                    fixture.kickoff_utc.strftime("%Y-%m-%d %H:%M"),
                    fixture.competition_id[:30],
                    fixture.home_team[:28],
                    fixture.away_team[:28],
                    fixture.status,
                )
            )
        print("=" * 96)
        if result.errors:
            print("  НЕ ПОЛУЧЕНО (%d):" % len(result.errors))
            for error in result.errors[:20]:
                print("    %s" % error)
            if len(result.errors) > 20:
                print("    ... ещё %d" % (len(result.errors) - 20))
            print("=" * 96)

    if result.errors and not result.fixtures:
        return EXIT_PROBLEM
    if not result.fixtures:
        return EXIT_EMPTY
    if result.errors:
        return EXIT_PROBLEM
    return EXIT_OK


async def _migrate(dsn: str) -> list[str]:
    pool = await db.connect(dsn)
    try:
        await db.apply_schema(pool)
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
            )
        return [row["tablename"] for row in rows]
    finally:
        await pool.close()


def cmd_migrate(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        tables = asyncio.run(_migrate(settings.require_database_url()))
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА миграции: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    print("=" * 70)
    print("  СХЕМА ПРИМЕНЕНА (idempotent, повторный запуск безопасен)")
    print("=" * 70)
    for table in tables:
        print("  таблица: %s" % table)
    print("=" * 70)
    return EXIT_OK


async def _sync_schedule(
    settings: Settings, competitions: list[Competition], args: argparse.Namespace
) -> tuple[ScheduleFetch, int, int, int]:
    fetch_result = await fetch_schedule(
        competitions,
        days_ahead=args.days,
        days_back=args.back,
        timeout_seconds=settings.http_timeout_seconds,
    )
    pool = await db.connect(settings.require_database_url())
    try:
        await db.apply_schema(pool)
        await db.upsert_competitions(pool, competitions)
        run_id = await db.start_ingest_run(pool, "ESPN", None)
        new_count, updated_count = await db.upsert_fixtures(pool, fetch_result.fixtures)
        await db.finish_ingest_run(
            pool,
            run_id,
            status="ok" if not fetch_result.errors else "partial",
            seen=len(fetch_result.fixtures),
            new_count=new_count,
            updated_count=updated_count,
            error="; ".join(fetch_result.errors[:5]) or None,
        )
        total = await db.count_matches(pool, args.days)
    finally:
        await pool.close()
    return fetch_result, new_count, updated_count, total


def cmd_sync_schedule(args: argparse.Namespace) -> int:
    """Собрать расписание и записать в PostgreSQL."""
    settings = get_settings()
    competitions = active_competitions()
    if args.competition:
        wanted = set(args.competition)
        competitions = [c for c in competitions if c.id in wanted]
        missing = wanted - {c.id for c in competitions}
        if missing:
            print(
                "ОШИБКА: неизвестные соревнования: %s" % ", ".join(sorted(missing)),
                file=sys.stderr,
            )
            return EXIT_PROBLEM

    try:
        fetch_result, new_count, updated_count, total = asyncio.run(
            _sync_schedule(settings, competitions, args)
        )
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА записи в базу: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM

    print("=" * 78)
    print("  СИНХРОНИЗАЦИЯ РАСПИСАНИЯ → PostgreSQL")
    print("=" * 78)
    print(
        "  Получено матчей:        %d (запросов: %d)"
        % (len(fetch_result.fixtures), fetch_result.requests)
    )
    print("  Новых в базе:           %d" % new_count)
    print("  Обновлено:              %d" % updated_count)
    print("  Матчей в базе на окно:  %d (сейчас..+%d дней)" % (total, args.days))
    if fetch_result.errors:
        print("  Ошибок источника:       %d" % len(fetch_result.errors))
        for error in fetch_result.errors[:10]:
            print("    %s" % error)
    print("=" * 78)
    print("  Доказательство: строка в таблице matches, а не лог.")
    if fetch_result.errors and not fetch_result.fixtures:
        return EXIT_PROBLEM
    return EXIT_OK


async def _discover_history(
    dsn: str,
    competitions: list[Competition],
    seasons: list[str],
    pause: float,
    scan_days: bool = False,
) -> list[tuple[str, str, int, str]]:
    """Найти прошедшие матчи за сезоны и записать их в базу."""
    pool = await db.connect(dsn)
    rows: list[tuple[str, str, int, str]] = []
    try:
        await db.apply_schema(pool)
        await db.upsert_competitions(pool, competitions)
        async with aiohttp.ClientSession() as session:
            for competition in competitions:
                for season in seasons:
                    result = await discover_season(
                        session,
                        competition,
                        season,
                        pause_seconds=pause,
                        scan_days=scan_days,
                    )
                    if result.skipped:
                        rows.append((competition.id, season, 0, "пропущено: " + result.skipped))
                        continue
                    new_count, updated = await db.upsert_fixtures(pool, result.fixtures)
                    note = "новых %d, обновлено %d" % (new_count, updated)
                    if result.errors:
                        note += ", ошибок %d" % len(result.errors)
                    rows.append((competition.id, season, len(result.fixtures), note))
    finally:
        await pool.close()
    return rows


def cmd_discover_history(args: argparse.Namespace) -> int:
    settings = get_settings()
    competitions = active_competitions()
    if args.competition:
        wanted = set(args.competition)
        competitions = [c for c in competitions if c.id in wanted]
    try:
        rows = asyncio.run(
            _discover_history(
                settings.require_database_url(),
                competitions,
                args.season,
                args.pause,
                args.scan,
            )
        )
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    print("=" * 88)
    print("  ПОИСК ИСТОРИИ: %d соревнований × %d сезонов" % (len(competitions), len(args.season)))
    print("=" * 88)
    for competition_id, season, count, note in rows:
        print("  %-30s %-12s матчей: %-5d %s" % (competition_id[:30], season, count, note[:34]))
    print("=" * 88)
    return EXIT_OK


async def _sync_stats(dsn: str, limit: int, pause: float) -> tuple[int, int, dict[str, int]]:
    pool = await db.connect(dsn)
    done = failed = 0
    try:
        await db.apply_schema(pool)
        pending = await db.pending_stats(pool, limit)
        if pending:
            async with aiohttp.ClientSession() as session:
                for row in pending:
                    try:
                        data = await fetch_summary(
                            session, row["espn_slug"], str(row["source_game_id"])
                        )
                        stats = parse_summary(data, str(row["source_game_id"]))
                        # Арбитр приходит тем же ответом — второй запрос не нужен.
                        try:
                            await db.save_referee(pool, row["id"], parse_officials(data))
                        except Exception as exc:  # noqa: BLE001
                            log.warning("арбитр не записан: %s", exc)
                        if stats is not None and stats.is_empty:
                            # Источник отдал нули вместо статистики — повтор
                            # вернёт то же самое, поэтому помечаем как недоступное.
                            await db.mark_stats_unavailable(pool, row["id"], "источник отдал нули")
                            failed += 1
                        elif stats is None or not stats.has_corners_and_cards:
                            if has_any_statistics(data):
                                # Данные есть, но неполные — попробуем позже.
                                await db.mark_stats_error(
                                    pool, row["id"], "в summary нет углов или ЖК"
                                )
                            else:
                                # Источник вообще не хранит статистику матча:
                                # повтор запроса вернёт то же самое.
                                await db.mark_stats_unavailable(
                                    pool, row["id"], "источник не даёт статистику"
                                )
                            failed += 1
                        else:
                            await db.save_stats(pool, row["id"], stats)
                            done += 1
                    except Exception as exc:  # noqa: BLE001
                        await db.mark_stats_error(pool, row["id"], str(exc))
                        failed += 1
                    await asyncio.sleep(pause)
        progress = await db.stats_progress(pool)
    finally:
        await pool.close()
    return done, failed, progress


def cmd_sync_stats(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        done, failed, progress = asyncio.run(
            _sync_stats(settings.require_database_url(), args.limit, args.pause)
        )
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    print("=" * 70)
    print("  СТАТИСТИКА МАТЧЕЙ")
    print("=" * 70)
    print("  Записано сейчас:   %d" % done)
    print("  Неудач сейчас:     %d" % failed)
    print("  Всего матчей:      %d" % progress["total"])
    print("  С статистикой:     %d" % progress["done"])
    print("  Ждёт обработки:    %d" % progress["pending"])
    print("  Не удалось (3×):   %d" % progress["failed"])
    print("=" * 70)
    return EXIT_OK


def _optional(row: object, key: str) -> float | None:
    """Необязательное поле: старые запросы могут его не выбирать."""
    try:
        value = row[key]  # type: ignore[index]
    except (KeyError, IndexError, TypeError):
        return None
    # NUMERIC из базы приходит как Decimal — приводим к float для расчётов.
    return float(value) if value is not None else None


def to_match_row(row: object) -> MatchRow:
    return MatchRow(
        kickoff_utc=row["kickoff_utc"],  # type: ignore[index]
        home_team=row["home_team"],  # type: ignore[index]
        away_team=row["away_team"],  # type: ignore[index]
        home_goals=row["home_goals"],  # type: ignore[index]
        away_goals=row["away_goals"],  # type: ignore[index]
        home_goals_ht=row["home_goals_ht"],  # type: ignore[index]
        away_goals_ht=row["away_goals_ht"],  # type: ignore[index]
        home_corners=row["home_corners"],  # type: ignore[index]
        away_corners=row["away_corners"],  # type: ignore[index]
        home_yellow=row["home_yellow"],  # type: ignore[index]
        away_yellow=row["away_yellow"],  # type: ignore[index]
        home_xg=_optional(row, "home_xg"),
        away_xg=_optional(row, "away_xg"),
    )


async def _sync_venues(dsn: str, limit: int, pause: float) -> tuple[int, int, int]:
    pool = await db.connect(dsn)
    saved = geocoded = 0
    failed = 0
    try:
        await db.apply_schema(pool)
        rows = await db.teams_without_venue(pool, limit)
        async with aiohttp.ClientSession() as session:
            for row in rows:
                try:
                    data = await fetch_summary(session, row["slug"], str(row["source_game_id"]))
                    city, country = parse_venue(data)
                    lat = lon = None
                    if city:
                        coords = await geocode(session, city, country)
                        if coords:
                            lat, lon = coords
                            geocoded += 1
                    await db.upsert_venue(pool, row["team"], city, country, lat, lon)
                    saved += 1
                except Exception as exc:  # noqa: BLE001
                    log.warning("стадион не получен для %s: %s", row["team"], exc)
                    failed += 1
                await asyncio.sleep(pause)
    finally:
        await pool.close()
    return saved, geocoded, failed


def cmd_sync_venues(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        saved, geocoded, failed = asyncio.run(
            _sync_venues(settings.require_database_url(), args.limit, args.pause)
        )
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    print("=" * 60)
    print("  СТАДИОНЫ")
    print("=" * 60)
    print("  Обработано команд:   %d" % saved)
    print("  Координаты найдены:  %d" % geocoded)
    print("  Ошибок:              %d" % failed)
    print("=" * 60)
    return EXIT_OK


CUP_PREFIXES = ("uefa-", "int-")


async def _predict(
    dsn: str, days: int, limit: int, weather: bool, competitions: list[str] | None
) -> list[str]:
    """Прогнозы на ближайшие матчи.

    Для лиговых матчей используется модель своей лиги, для еврокубков — общая
    модель со «сшивкой» силы лиг (analysis/bridge.py): иначе силу команды из
    Сегунды нельзя сравнить с командой из АПЛ.
    """
    pool = await db.connect(dsn)
    texts: list[str] = []
    try:
        await db.apply_schema(pool)
        upcoming = await db.upcoming_matches(pool, days)
        if not upcoming:
            return texts

        cross = await fit_all_models(pool)

        async with aiohttp.ClientSession() as session:
            per_competition: dict[str, int] = defaultdict(int)
            for row in upcoming:
                competition_id = row["competition_id"]
                if competitions and competition_id not in competitions:
                    continue
                if per_competition[competition_id] >= limit:
                    continue

                if competition_id.startswith(CUP_PREFIXES):
                    model: object = cross
                else:
                    model = cross.league_rates.get(competition_id)
                if model is None:
                    continue

                home, away = row["home_team"], row["away_team"]
                factor, note = 1.0, None
                if weather:
                    coords = await db.venue_coords(pool, home)
                    if coords:
                        measured = await forecast_at(
                            session, coords[0], coords[1], row["kickoff_utc"]
                        )
                        if measured:
                            factor, note = measured.factor, measured.note

                forecast = build_forecast(
                    model,  # type: ignore[arg-type]
                    competition_id=competition_id,
                    home_team=home,
                    away_team=away,
                    kickoff_utc=row["kickoff_utc"],
                    weather_factor=factor,
                    weather_note=note,
                )
                texts.append(render_text(forecast, row["name_ru"]))
                per_competition[competition_id] += 1
    finally:
        await pool.close()
    return texts


def cmd_predict(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        texts = asyncio.run(
            _predict(
                settings.require_database_url(),
                args.days,
                args.limit,
                args.weather,
                args.competition,
            )
        )
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    if not texts:
        print("Нет матчей для прогноза в этом окне (или не хватает истории).")
        return EXIT_EMPTY
    print(("\n" + "-" * 60 + "\n").join(texts))
    return EXIT_OK


async def _backtest(dsn: str, before: datetime, min_train: int) -> list[dict]:
    pool = await db.connect(dsn)
    results: list[dict] = []
    try:
        await db.apply_schema(pool)
        for competition_id in await db.competition_ids(pool):
            rows = [to_match_row(r) for r in await db.finished_matches(pool, competition_id)]
            train = [m for m in rows if m.kickoff_utc < before]
            test = [m for m in rows if m.kickoff_utc >= before]
            if len(train) < min_train or len(test) < 20:
                continue
            rates = fit_rates(train, now=before)
            baseline = fit_rates([], now=before)
            baseline.league_home_goals = rates.league_home_goals
            baseline.league_away_goals = rates.league_away_goals

            def evaluate(
                model: object, _test: list = test, _cid: str = competition_id
            ) -> tuple[float, float, float]:
                hits = 0
                log_loss = 0.0
                brier = 0.0
                for match in _test:
                    forecast = build_forecast(
                        model,  # type: ignore[arg-type]
                        competition_id=_cid,
                        home_team=match.home_team,
                        away_team=match.away_team,
                        kickoff_utc=match.kickoff_utc,
                    )
                    probs = (forecast.p_home, forecast.p_draw, forecast.p_away)
                    actual = (
                        0
                        if match.home_goals > match.away_goals
                        else (1 if match.home_goals == match.away_goals else 2)
                    )
                    if probs.index(max(probs)) == actual:
                        hits += 1
                    log_loss -= math.log(max(probs[actual], 1e-9))
                    over = 1.0 if match.home_goals + match.away_goals > 2.5 else 0.0
                    brier += (forecast.total[2.5] - over) ** 2
                n = len(_test)
                return hits / n, log_loss / n, brier / n

            accuracy, loss, brier = evaluate(rates)
            base_accuracy, base_loss, base_brier = evaluate(baseline)
            results.append(
                {
                    "competition": competition_id,
                    "test": len(test),
                    "accuracy": accuracy,
                    "base_accuracy": base_accuracy,
                    "logloss": loss,
                    "base_logloss": base_loss,
                    "brier": brier,
                    "base_brier": base_brier,
                }
            )
    finally:
        await pool.close()
    return results


def cmd_backtest(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        before = datetime.fromisoformat(args.before).replace(tzinfo=UTC)
    except ValueError:
        print("ОШИБКА: --before в формате YYYY-MM-DD", file=sys.stderr)
        return EXIT_PROBLEM
    try:
        results = asyncio.run(_backtest(settings.require_database_url(), before, args.min_train))
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM

    print("=" * 96)
    print("  БЭКТЕСТ: обучение до %s, проверка после" % args.before)
    print("=" * 96)
    print(
        "  %-24s %6s %9s %9s %9s %9s %8s"
        % ("соревнование", "матчей", "точность", "база", "logloss", "база", "Brier")
    )
    total_test = 0
    for row in results:
        total_test += row["test"]
        print(
            "  %-24s %6d %8.1f%% %8.1f%% %9.4f %9.4f %8.4f"
            % (
                row["competition"][:24],
                row["test"],
                row["accuracy"] * 100,
                row["base_accuracy"] * 100,
                row["logloss"],
                row["base_logloss"],
                row["brier"],
            )
        )
    print("=" * 96)
    if total_test:
        mean_acc = sum(r["accuracy"] * r["test"] for r in results) / total_test
        base_acc = sum(r["base_accuracy"] * r["test"] for r in results) / total_test
        print(
            "  Итог по %d матчам: точность %.1f%% против базы %.1f%%"
            % (total_test, mean_acc * 100, base_acc * 100)
        )
    return EXIT_OK


async def _deliver(dsn: str, lead_hours: int, dry_run: bool) -> tuple[object, dict[str, int]]:
    pool = await db.connect(dsn)
    try:
        await db.apply_schema(pool)
        report = await deliver_due(pool, lead_hours=lead_hours, dry_run=dry_run)
        stats = await db.delivery_stats(pool)
    finally:
        await pool.close()
    return report, stats


def cmd_deliver(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        report, stats = asyncio.run(
            _deliver(settings.require_database_url(), args.lead_hours, not args.send)
        )
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM

    mode = "ПРОБНЫЙ ПРОГОН" if not args.send else "РЕАЛЬНАЯ ОТПРАВКА"
    print("=" * 70)
    print("  РАССЫЛКА ПРОГНОЗОВ (%s)" % mode)
    print("=" * 70)
    print("  Матчей в окне «за %d ч»: %d" % (args.lead_hours, report.due))  # type: ignore[attr-defined]
    print("  Записано в журнал:       %d" % report.dry_run)  # type: ignore[attr-defined]
    print("  Отправлено:              %d" % report.sent)  # type: ignore[attr-defined]
    print("  Пропущено (уже было):    %d" % report.skipped)  # type: ignore[attr-defined]
    print("  Ошибок:                  %d" % report.failed)  # type: ignore[attr-defined]
    print(
        "  Всего в журнале: отправлено %d, пробных %d, ошибок %d"
        % (stats["sent"], stats["dry_run"], stats["failed"])
    )
    print("=" * 70)
    for text in report.texts[:2]:  # type: ignore[attr-defined]
        print(text)
        print("-" * 70)
    return EXIT_OK


async def _backtest_cups(dsn: str, before: datetime, min_train: int) -> list[dict]:
    """Проверить углы и ЖК на еврокубках: калибровка важнее средней точности.

    Считаем Brier — насколько вероятности совпали с фактом (0 = идеально,
    0.25 = «всегда 50%»). Сравниваем с базовой моделью без сшивки лиг.
    """
    pool = await db.connect(dsn)
    rows: list[dict] = []
    try:
        await db.apply_schema(pool)
        competitions = await db.competition_ids(pool)
        league_ids = [c for c in competitions if not c.startswith(CUP_PREFIXES)]
        cup_ids = [c for c in competitions if c.startswith(CUP_PREFIXES)]

        league_matches = {
            cid: [to_match_row(r) for r in await db.finished_matches(pool, cid)]
            for cid in league_ids
        }
        cups = [to_match_row(r) for cid in cup_ids for r in await db.finished_matches(pool, cid)]
        await pool.close()

        train = [m for m in cups if m.kickoff_utc < before]
        test = [m for m in cups if m.kickoff_utc >= before]
        if len(train) < min_train or len(test) < 20:
            return rows

        model = build_cross_model(league_matches, train, now=before)

        lines = {
            "углы 8,5": ("corners", 8.5),
            "углы 9,5": ("corners", 9.5),
            "ЖК 3,5": ("yellow", 3.5),
            "ЖК 4,5": ("yellow", 4.5),
        }
        stats: dict[str, dict[str, float]] = {
            name: {"pred": 0.0, "actual": 0.0, "n": 0} for name in lines
        }
        for match in test:
            forecast = build_forecast(
                model,  # type: ignore[arg-type]
                competition_id="ucl",
                home_team=match.home_team,
                away_team=match.away_team,
                kickoff_utc=match.kickoff_utc,
            )
            corners_total = (match.home_corners or 0) + (match.away_corners or 0)
            yellow_total = (match.home_yellow or 0) + (match.away_yellow or 0)
            for name, (market, line) in lines.items():
                source = (
                    corners_total
                    if market == "corners" and match.home_corners is not None
                    else yellow_total
                    if market == "yellow" and match.home_yellow is not None
                    else None
                )
                if source is None:
                    continue
                probability = (
                    forecast.corners[line] if market == "corners" else forecast.yellow[line]
                )
                outcome = 1.0 if source > line else 0.0
                bucket = stats[name]
                bucket["pred"] += (probability - outcome) ** 2
                bucket["actual"] += (0.5 - outcome) ** 2  # база: «всегда 50%»
                bucket["n"] += 1

        for name, bucket in stats.items():
            if bucket["n"] == 0:
                continue
            rows.append(
                {
                    "market": name,
                    "matches": int(bucket["n"]),
                    "brier": bucket["pred"] / bucket["n"],
                    "baseline": bucket["actual"] / bucket["n"],
                }
            )
    finally:
        pass
    return rows


def cmd_backtest_cups(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        before = datetime.fromisoformat(args.before).replace(tzinfo=UTC)
    except ValueError:
        print("ОШИБКА: --before в формате YYYY-MM-DD", file=sys.stderr)
        return EXIT_PROBLEM
    try:
        rows = asyncio.run(_backtest_cups(settings.require_database_url(), before, args.min_train))
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM

    print("=" * 84)
    print("  БЭКТЕСТ УГЛОВ И ЖК В ЕВРОКУБКАХ (обучение до %s)" % args.before)
    print("=" * 84)
    print("  %-12s %8s %10s %12s %10s" % ("рынок", "матчей", "Brier", "база 50%", "лучше?"))
    for row in rows:
        better = "да" if row["brier"] < row["baseline"] else "нет"
        print(
            "  %-12s %8d %10.4f %12.4f %10s"
            % (row["market"], row["matches"], row["brier"], row["baseline"], better)
        )
    print("=" * 84)
    print("  Brier: меньше — лучше. 0.25 = «всегда 50%».")
    return EXIT_OK


async def _selftest_delivery(dsn: str, lead_hours: int) -> dict[str, int]:
    """Проверить, что два одновременных прохода рассылки не дают дублей.

    Идемпотентность — единственная защита от «прогноз пришёл дважды» после
    перезапуска. Проверяем не рассуждением, а двумя параллельными проходами.
    """
    pool = await db.connect(dsn)
    try:
        await db.apply_schema(pool)
        before = await db.delivery_stats(pool)
        first, second = await asyncio.gather(
            deliver_due(pool, lead_hours=lead_hours, dry_run=True, recipients=[0]),
            deliver_due(pool, lead_hours=lead_hours, dry_run=True, recipients=[0]),
        )
        after = await db.delivery_stats(pool)
        async with pool.acquire() as conn:
            duplicates = await conn.fetchval(
                """
                SELECT count(*) FROM (
                    SELECT match_id, chat_id FROM deliveries
                     GROUP BY 1, 2 HAVING count(*) > 1
                ) AS dupes
                """
            )
    finally:
        await pool.close()
    return {
        "first_written": first.dry_run,
        "second_written": second.dry_run,
        "first_skipped": first.skipped,
        "second_skipped": second.skipped,
        "before": before["dry_run"] + before["sent"],
        "after": after["dry_run"] + after["sent"],
        "duplicates": int(duplicates or 0),
        "due": first.due,
    }


def cmd_selftest_delivery(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        result = asyncio.run(_selftest_delivery(settings.require_database_url(), args.lead_hours))
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM

    print("=" * 70)
    print("  СТРЕСС-ТЕСТ РАССЫЛКИ: два прохода одновременно")
    print("=" * 70)
    print("  Матчей в окне:                 %d" % result["due"])
    print("  Записал первый проход:         %d" % result["first_written"])
    print("  Записал второй проход:         %d" % result["second_written"])
    print("  Пропущено первым (уже было):   %d" % result["first_skipped"])
    print("  Пропущено вторым:              %d" % result["second_skipped"])
    print("  Записей было / стало:          %d / %d" % (result["before"], result["after"]))
    print("  Дубликатов (матч+чат):         %d" % result["duplicates"])
    print("=" * 70)
    if result["duplicates"] == 0:
        print("  ИТОГ: дублей нет — защита работает.")
        return EXIT_OK
    print("  ИТОГ: ОБНАРУЖЕНЫ ДУБЛИ — рассылку включать нельзя.")
    return EXIT_PROBLEM


def load_posts(path: str) -> list[dict]:
    """Прочитать очередь постов. Синхронно — вызывается до работы с базой."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data.get("posts") or []


async def _seed_posts(dsn: str, path: str) -> tuple[int, int]:
    posts = load_posts(path)
    pool = await db.connect(dsn)
    try:
        await db.apply_schema(pool)
        added = await db.add_posts(pool, posts)
        pending = await db.pending_posts(pool)
    finally:
        await pool.close()
    return added, pending


def cmd_seed_posts(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        added, pending = asyncio.run(_seed_posts(settings.require_database_url(), args.file))
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    print("=" * 60)
    print("  ОЧЕРЕДЬ ПУБЛИКАЦИЙ")
    print("=" * 60)
    print("  Добавлено постов:   %d" % added)
    print("  Ждёт публикации:    %d" % pending)
    print("=" * 60)
    return EXIT_OK


async def _publish_now(dsn: str, channel_id: str) -> tuple[bool, str]:
    from aiogram import Bot
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ParseMode

    from football_analyzer.scheduler.publisher import publish_next

    settings = get_settings()
    bot = Bot(
        token=settings.require_bot_token(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    pool = await db.connect(dsn)
    try:
        published = await publish_next(bot, pool, channel_id)
        pending = await db.pending_posts(pool)
    finally:
        await pool.close()
        await bot.session.close()
    return published, str(pending)


def cmd_publish_now(args: argparse.Namespace) -> int:
    settings = get_settings()
    channel_id = args.channel or settings.channel_id
    if not channel_id:
        print("ОШИБКА: не задан CHANNEL_ID", file=sys.stderr)
        return EXIT_PROBLEM
    try:
        published, pending = asyncio.run(_publish_now(settings.require_database_url(), channel_id))
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    print("=" * 60)
    print("  ПУБЛИКАЦИЯ В КАНАЛ")
    print("=" * 60)
    print("  Опубликовано:      %s" % ("да" if published else "нет"))
    print("  Осталось в очереди: %s" % pending)
    print("=" * 60)
    return EXIT_OK


async def _funnel(dsn: str) -> list[tuple[str, int, int]]:
    pool = await db.connect(dsn)
    try:
        await db.apply_schema(pool)
        rows = await db.funnel(pool)
    finally:
        await pool.close()
    return [(row["name"], int(row["users"]), int(row["total"])) for row in rows]


def cmd_funnel(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        rows = asyncio.run(_funnel(settings.require_database_url()))
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM

    order = ["start", "consent", "tariff_view", "buy_click", "pay_click"]
    by_name = {name: (users, total) for name, users, total in rows}
    print("=" * 64)
    print("  ВОРОНКА: уникальные пользователи по шагам")
    print("=" * 64)
    previous: int | None = None
    for name in order:
        users, total = by_name.get(name, (0, 0))
        conversion = ""
        if previous:
            conversion = "  (%d%% от предыдущего)" % round(100 * users / previous)
        print("  %-12s %6d  событий: %d%s" % (name, users, total, conversion))
        previous = users or None
    other = [row for row in rows if row[0] not in order]
    if other:
        print("  —")
        for name, users, total in other:
            print("  %-12s %6d  событий: %d" % (name, users, total))
    print("=" * 64)
    return EXIT_OK


async def _pay_test(dsn: str, args) -> tuple[str, str]:
    """Создать платёж вручную и вернуть ссылку на оплату.

    Нужно для проверки на стейдже, где бот может быть выключен: платёж
    создаётся через API ЮKassa и записывается в ту же таблицу payments.
    """
    from football_analyzer.payments.yookassa import build_receipt, create_payment

    settings = get_settings()
    pool = await db.connect(dsn)
    try:
        await db.apply_schema(pool)
        row_id = await db.create_payment(pool, args.chat_id, args.days, args.amount)
        if args.email:
            await db.set_email(pool, args.chat_id, args.email)
        email = args.email or await db.email_for(pool, args.chat_id)
        receipt = (
            build_receipt(email, args.amount, args.days, settings.yookassa_tax_system)
            if email
            else None
        )
        try:
            async with aiohttp.ClientSession() as session:
                data = await create_payment(
                    session,
                    shop_id=settings.yookassa_shop_id or "",
                    secret_key=settings.yookassa_secret_key or "",
                    amount_rub=args.amount,
                    description="FOOTBALLINHO: подписка %d дней" % args.days,
                    return_url=settings.yookassa_return_url or "https://footballinho.ru/thanks.html",
                    chat_id=args.chat_id,
                    days=args.days,
                    receipt=receipt,
                )
        except Exception as exc:  # noqa: BLE001
            # Причина должна остаться в базе, а не только в выводе консоли.
            await db.fail_payment(pool, row_id, str(exc))
            raise
        if email:
            await db.set_payment_contact(pool, row_id, email)
        payment_id = str(data.get("id") or "")
        url = str((data.get("confirmation") or {}).get("confirmation_url") or "")
        await db.attach_payment_id(pool, row_id, payment_id)
    finally:
        await pool.close()
    return payment_id, url


def cmd_pay_test(args: argparse.Namespace) -> int:
    settings = get_settings()
    if not settings.yookassa_configured:
        print("ЮKassa не настроена: нет shop_id/secret", file=sys.stderr)
        return EXIT_PROBLEM
    try:
        payment_id, url = asyncio.run(_pay_test(settings.require_database_url(), args))
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    print("Платёж создан: %s" % payment_id)
    print("Ссылка для оплаты: %s" % url)
    print("После оплаты выполните: cli pay-poll")
    return EXIT_OK


async def _pay_poll(dsn: str) -> list[str]:
    from football_analyzer.payments.yookassa import fetch_payment

    settings = get_settings()
    pool = await db.connect(dsn)
    result: list[str] = []
    try:
        rows = await db.pending_payments(pool)
        if not rows:
            return ["незакрытых платежей нет"]
        async with aiohttp.ClientSession() as session:
            for row in rows:
                if not row["yookassa_id"]:
                    continue
                try:
                    data = await fetch_payment(
                        session,
                        shop_id=settings.yookassa_shop_id or "",
                        secret_key=settings.yookassa_secret_key or "",
                        payment_id=str(row["yookassa_id"]),
                    )
                except Exception as exc:  # noqa: BLE001
                    result.append("платёж %s: статус не получен (%s)" % (row["id"], exc))
                    continue
                status = str(data.get("status") or "")
                if status == "succeeded":
                    await db.close_payment(pool, row["id"], "succeeded")
                    until = await db.grant_days(pool, int(row["chat_id"]), int(row["days"]))
                    await db.log_event(pool, int(row["chat_id"]), "payment_succeeded")
                    result.append(
                        "платёж %s оплачен, подписка до %s"
                        % (row["id"], until.strftime("%d.%m.%Y"))
                    )
                elif status == "canceled":
                    await db.close_payment(pool, row["id"], "canceled")
                    result.append("платёж %s отменён" % row["id"])
                else:
                    result.append("платёж %s: статус %s" % (row["id"], status))
    finally:
        await pool.close()
    return result


def cmd_pay_poll(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        lines = asyncio.run(_pay_poll(settings.require_database_url()))
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    for line in lines:
        print(line)
    return EXIT_OK


async def _add_partner(dsn: str, args) -> str:
    pool = await db.connect(dsn)
    try:
        await db.apply_schema(pool)
        await db.add_partner(
            pool,
            slug=args.slug,
            name=args.name,
            channel_url=args.channel_url,
            audience=args.audience,
            brand_color=args.color,
        )
        return args.slug
    finally:
        await pool.close()


def cmd_add_partner(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        slug = asyncio.run(_add_partner(settings.require_database_url(), args))
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    print("Партнёр сохранён: %s" % slug)
    print("Ссылка для аудитории: https://max.ru/id021904477296_3_bot?start=ch_%s" % slug)
    return EXIT_OK


async def _add_promo(dsn: str, args) -> str:
    pool = await db.connect(dsn)
    try:
        await db.apply_schema(pool)
        await db.add_promo(
            pool,
            code=args.code,
            partner_slug=args.partner,
            days=args.days,
            max_uses=args.max_uses,
        )
        return args.code.upper()
    finally:
        await pool.close()


def cmd_add_promo(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        code = asyncio.run(_add_promo(settings.require_database_url(), args))
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    print("Промокод создан: %s (%d дней, лимит %d)" % (code, args.days, args.max_uses))
    return EXIT_OK


async def _partner_stats(dsn: str, slug: str | None) -> list[dict]:
    pool = await db.connect(dsn)
    try:
        partners = await db.partners_list(pool)
        result = []
        async with pool.acquire() as conn:
            for partner in partners:
                if slug and partner["slug"] != slug:
                    continue
                subs = await conn.fetchval(
                    "SELECT count(*) FROM subscribers WHERE source = $1", partner["slug"]
                )
                paid = await conn.fetchval(
                    "SELECT count(*) FROM subscribers WHERE source = $1 AND paid_until IS NOT NULL",
                    partner["slug"],
                )
                revenue = await conn.fetchval(
                    "SELECT coalesce(sum(p.amount), 0) FROM payments p"
                    " JOIN subscribers s ON s.chat_id = p.chat_id"
                    " WHERE s.source = $1 AND p.status = 'succeeded'",
                    partner["slug"],
                )
                promo = await conn.fetchval(
                    "SELECT coalesce(sum(used_count), 0) FROM promo_codes WHERE partner_slug = $1",
                    partner["slug"],
                )
                result.append(
                    {
                        "slug": partner["slug"],
                        "name": partner["name"],
                        "regs": int(subs or 0),
                        "paid": int(paid or 0),
                        "revenue": float(revenue or 0),
                        "promo": int(promo or 0),
                    }
                )
        return result
    finally:
        await pool.close()


def cmd_partner_stats(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        rows = asyncio.run(_partner_stats(settings.require_database_url(), args.slug))
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    if not rows:
        print("Партнёров пока нет.")
        return EXIT_OK
    print(
        "%-18s %-24s %6s %6s %10s %6s"
        % ("slug", "название", "регистр", "оплаты", "выручка", "промо")
    )
    for row in rows:
        print(
            "%-18s %-24s %6d %6d %10.0f %6d"
            % (
                row["slug"],
                row["name"][:24],
                row["regs"],
                row["paid"],
                row["revenue"],
                row["promo"],
            )
        )
    return EXIT_OK


async def _grant_days(dsn: str, chat_id: int, days: int) -> str:
    pool = await db.connect(dsn)
    try:
        await db.apply_schema(pool)
        paid_until = await db.grant_days(pool, chat_id, days)
    finally:
        await pool.close()
    return paid_until.strftime("%d.%m.%Y")


def cmd_grant_days(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        paid_until = asyncio.run(
            _grant_days(settings.require_database_url(), args.chat_id, args.days)
        )
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    print("Подписка для %d продлена: до %s" % (args.chat_id, paid_until))
    return EXIT_OK


async def _accuracy(dsn: str, days: int) -> dict:
    """Точность модели за последние N дней: обучение до окна, проверка внутри.

    Честный out-of-sample: проверочные матчи модель не видела. Считаем по всем
    прогнозам, а не только по «уверенным», — иначе выйдет цифра с отбором.
    """
    pool = await db.connect(dsn)
    try:
        await db.apply_schema(pool)
        competitions = await db.competition_ids(pool)
        league_ids = [c for c in competitions if not c.startswith(CUP_PREFIXES)]
        cup_ids = [c for c in competitions if c.startswith(CUP_PREFIXES)]
        league_rows = {
            cid: [to_match_row(r) for r in await db.finished_matches(pool, cid)]
            for cid in league_ids
        }
        cup_rows = [
            (cid, to_match_row(r)) for cid in cup_ids for r in await db.finished_matches(pool, cid)
        ]
    finally:
        await pool.close()

    now = datetime.now(tz=UTC)
    cutoff = now - timedelta(days=days)
    train_leagues = {
        cid: [m for m in rows if m.kickoff_utc < cutoff] for cid, rows in league_rows.items()
    }
    model = build_cross_model(
        train_leagues,
        [match for _, match in cup_rows if match.kickoff_utc < cutoff],
        now=cutoff,
    )

    test = [
        (cid, match)
        for cid, rows in league_rows.items()
        for match in rows
        if cutoff <= match.kickoff_utc <= now
    ] + [pair for pair in cup_rows if cutoff <= pair[1].kickoff_utc <= now]

    stats: dict[str, dict[str, int]] = {}
    confident: dict[str, dict[str, int]] = {}
    # Brier по лигам: сумма квадратов ошибок и число наблюдений.
    brier: dict[str, dict[str, list[float]]] = {}

    def add_brier(league: str, name: str, probability: float, outcome: float) -> None:
        bucket = brier.setdefault(league, {}).setdefault(name, [0.0, 0.0])
        bucket[0] += (probability - outcome) ** 2
        bucket[1] += 1.0

    def add_brier_multi(
        league: str, name: str, probabilities: tuple[float, ...], outcomes: tuple[float, ...]
    ) -> None:
        bucket = brier.setdefault(league, {}).setdefault(name, [0.0, 0.0])
        bucket[0] += sum(
            (probability - outcome) ** 2
            for probability, outcome in zip(probabilities, outcomes, strict=True)
        )
        bucket[1] += 1.0

    def add(bucket: dict, name: str, probability: float, hit: bool) -> None:
        row = bucket.setdefault(name, {"n": 0, "hits": 0})
        row["n"] += 1
        row["hits"] += 1 if hit else 0

    for cid, match in test:
        if match.home_goals is None or match.away_goals is None:
            continue
        rates = model if cid.startswith(CUP_PREFIXES) else model.league_rates.get(cid)
        if rates is None:
            continue
        if model.team_league.get(match.home_team) is None:
            continue
        if model.team_league.get(match.away_team) is None:
            continue
        forecast = build_forecast(
            rates,  # type: ignore[arg-type]
            competition_id=cid,
            home_team=match.home_team,
            away_team=match.away_team,
            kickoff_utc=match.kickoff_utc,
        )

        if match.home_goals > match.away_goals:
            actual_outcome = 0
        elif match.home_goals == match.away_goals:
            actual_outcome = 1
        else:
            actual_outcome = 2
        outcomes = (forecast.p_home, forecast.p_draw, forecast.p_away)
        pick = max(range(3), key=lambda index: outcomes[index])
        probability = outcomes[pick]
        hit = pick == actual_outcome
        add(stats, "исход", probability, hit)
        # Brier для исхода считается по всем трём классам, а не по выбранному:
        # иначе метрика не наказывает за уверенную ошибку.
        add_brier_multi(
            cid,
            "исход",
            outcomes,
            (1.0, 0.0, 0.0)
            if actual_outcome == 0
            else (0.0, 1.0, 0.0)
            if actual_outcome == 1
            else (0.0, 0.0, 1.0),
        )
        if probability >= 0.6:
            add(confident, "исход", probability, hit)

        total_goals = match.home_goals + match.away_goals
        probability = forecast.total[2.5]
        hit = (total_goals > 2.5) == (probability > 0.5)
        add(stats, "тотал 2,5", probability, hit)
        add_brier(cid, "тотал 2,5", probability, 1.0 if total_goals > 2.5 else 0.0)
        if probability >= 0.6 or probability <= 0.4:
            add(confident, "тотал 2,5", probability, hit)

        if match.home_corners is not None and match.away_corners is not None:
            corners = match.home_corners + match.away_corners
            probability = forecast.corners[9.5]
            hit = (corners > 9.5) == (probability > 0.5)
            add(stats, "углы 9,5", probability, hit)
            add_brier(cid, "углы 9,5", probability, 1.0 if corners > 9.5 else 0.0)
            if probability >= 0.6 or probability <= 0.4:
                add(confident, "углы 9,5", probability, hit)

        if match.home_yellow is not None and match.away_yellow is not None:
            cards = match.home_yellow + match.away_yellow
            probability = forecast.yellow[4.5]
            hit = (cards > 4.5) == (probability > 0.5)
            add(stats, "ЖК 4,5", probability, hit)
            add_brier(cid, "ЖК 4,5", probability, 1.0 if cards > 4.5 else 0.0)
            if probability >= 0.6 or probability <= 0.4:
                add(confident, "ЖК 4,5", probability, hit)

    def summarize(bucket: dict) -> dict:
        return {
            name: {
                "n": value["n"],
                "hits": value["hits"],
                "rate": round(value["hits"] / value["n"], 4) if value["n"] else 0.0,
            }
            for name, value in bucket.items()
        }

    return {
        "generated_at": now.isoformat(),
        "window_days": days,
        "markets": summarize(stats),
        "confident": summarize(confident),
        "by_league": {
            league: {
                name: {
                    "n": int(values[1]),
                    "brier": round(values[0] / values[1], 4) if values[1] else 0.0,
                }
                for name, values in sorted(markets.items())
            }
            for league, markets in sorted(brier.items())
        },
    }


def cmd_accuracy(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        report = asyncio.run(_accuracy(settings.require_database_url(), args.days))
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM

    print("=" * 70)
    print("  ТОЧНОСТЬ МОДЕЛИ за %d дней" % report["window_days"])
    print("=" * 70)
    print("  %-12s %8s %8s %10s" % ("рынок", "матчей", "попало", "доля"))
    for name, value in report["markets"].items():
        print("  %-12s %8d %8d %9.1f%%" % (name, value["n"], value["hits"], value["rate"] * 100))
    print("  — только уверенные (>=60% или <=40%):")
    for name, value in report["confident"].items():
        print("  %-12s %8d %8d %9.1f%%" % (name, value["n"], value["hits"], value["rate"] * 100))
    print("=" * 70)

    if args.by_league:
        print("  ПО ЛИГАМ (Brier по рынкам, меньше — лучше)")
        print("  %-26s %8s %8s %8s" % ("лига", "исход", "углы 9,5", "ЖК 4,5"))
        for league, markets in report["by_league"].items():
            parts = []
            for name in ("исход", "углы 9,5", "ЖК 4,5"):
                value = markets.get(name)
                parts.append("%.4f" % value["brier"] if value and value["n"] >= 30 else "   —   ")
            print("  %-26s %8s %8s %8s" % (league, parts[0], parts[1], parts[2]))
        print("=" * 70)

    if args.json:
        path = Path(args.json)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print("  записано в %s" % path)
    return EXIT_OK


async def _health(dsn: str) -> dict[str, object]:
    pool = await db.connect(dsn)
    try:
        await db.apply_schema(pool)
        summary = await db.ops_summary(pool)
        beat_age = await db.heartbeat_age(pool)
    finally:
        await pool.close()
    summary["heartbeat_age"] = beat_age
    return summary


def cmd_health(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        summary = asyncio.run(_health(settings.require_database_url()))
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM

    raw_age = summary.get("heartbeat_age")
    age = float(raw_age) if isinstance(raw_age, (int, float)) else None
    age_text = "нет" if age is None else "%.0f сек назад" % age
    problems = []
    if age is None or age > 1800:
        problems.append("бот не подаёт признаков жизни")
    if summary.get("pending_posts") == 0:
        problems.append("очередь постов пуста")

    print("=" * 64)
    print("  ЗДОРОВЬЕ СЕРВИСА")
    print("=" * 64)
    print("  Пульс бота:            %s" % age_text)
    print("  Последняя отправка:    %s" % summary.get("last_delivery"))
    print("  Матчей в окне 5 ч:     %s" % summary.get("due"))
    print("  Постов в очереди:      %s" % summary.get("pending_posts"))
    print("  Активных подписок:     %s" % summary.get("active"))
    print("=" * 64)
    if problems:
        print("  ВНИМАНИЕ: " + "; ".join(problems))
        return EXIT_PROBLEM
    print("  Всё в порядке.")
    return EXIT_OK


async def _sync_referees(dsn: str, limit: int, pause: float) -> tuple[int, int, dict]:
    pool = await db.connect(dsn)
    done = failed = 0
    try:
        await db.apply_schema(pool)
        pending = await db.matches_without_referee(pool, limit)
        if pending:
            async with aiohttp.ClientSession() as session:
                for row in pending:
                    try:
                        data = await fetch_summary(
                            session, row["espn_slug"], str(row["source_game_id"])
                        )
                        name = parse_officials(data)
                        await db.save_referee(pool, row["id"], name)
                        done += 1
                    except Exception as exc:  # noqa: BLE001
                        log.warning("арбитр не получен для матча %s: %s", row["id"], exc)
                        failed += 1
                    await asyncio.sleep(pause)
        progress = await db.referee_progress(pool)
    finally:
        await pool.close()
    return done, failed, progress


def cmd_sync_referees(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        done, failed, progress = asyncio.run(
            _sync_referees(settings.require_database_url(), args.limit, args.pause)
        )
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    print("=" * 70)
    print("  АРБИТРЫ МАТЧЕЙ")
    print("=" * 70)
    print("  Обработано сейчас:  %d" % done)
    print("  Ошибок:             %d" % failed)
    print("  Завершённых матчей: %d" % progress["finished"])
    print("  Проверено:          %d" % progress["checked"])
    print("  С арбитром:         %d" % progress["with_referee"])
    print("  Осталось:           %d" % (progress["finished"] - progress["checked"]))
    print("=" * 70)
    return EXIT_OK


async def _digest_preview(dsn: str) -> str | None:
    from football_analyzer.scheduler.digest import build_digest

    pool = await db.connect(dsn)
    try:
        await db.apply_schema(pool)
        return await build_digest(pool)
    finally:
        await pool.close()


def cmd_digest(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        text = asyncio.run(_digest_preview(settings.require_database_url()))
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    if text is None:
        print("Матчей на неделе нет — сводка не будет отправлена.")
        return EXIT_OK
    print("=" * 60)
    print("  ЕЖЕНЕДЕЛЬНАЯ СВОДКА (предпросмотр)")
    print("=" * 60)
    print(text)
    print("=" * 60)
    return EXIT_OK


async def _seed_blog(dsn: str, directory: str) -> tuple[int, int]:
    from football_analyzer.blog import load_posts

    posts = load_posts(Path(directory))
    items = [{"kind": "text", "body": post.telegram} for post in posts if post.telegram]
    pool = await db.connect(dsn)
    try:
        await db.apply_schema(pool)
        added = await db.add_posts(pool, items)
        pending = await db.pending_posts(pool)
    finally:
        await pool.close()
    return added, pending


def cmd_seed_blog(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        added, pending = asyncio.run(_seed_blog(settings.require_database_url(), args.dir))
    except Exception as exc:  # noqa: BLE001
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    print("=" * 60)
    print("  СТАТЬИ В ОЧЕРЕДЬ КАНАЛА")
    print("=" * 60)
    print("  Добавлено статей: %d" % added)
    print("  Ждёт публикации:  %d" % pending)
    print("=" * 60)
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="football-analyzer", description="Служебные команды")
    parser.add_argument("--log-level", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    p_competitions = sub.add_parser("competitions", help="список соревнований")
    p_competitions.add_argument("--json", action="store_true")
    p_competitions.set_defaults(func=cmd_competitions)

    p_schedule = sub.add_parser("fetch-schedule", help="получить расписание на окно дат")
    p_schedule.add_argument("--days", type=int, default=3, help="сколько дней вперёд")
    p_schedule.add_argument("--back", type=int, default=0, help="сколько дней назад")
    p_schedule.add_argument(
        "--competition",
        action="append",
        default=None,
        help="только это соревнование (можно несколько)",
    )
    p_schedule.add_argument("--json", action="store_true")
    p_schedule.set_defaults(func=cmd_fetch_schedule)

    p_migrate = sub.add_parser("migrate", help="применить схему БД (idempotent)")
    p_migrate.set_defaults(func=cmd_migrate)

    p_sync = sub.add_parser("sync-schedule", help="собрать расписание и записать в PostgreSQL")
    p_sync.add_argument("--days", type=int, default=3, help="сколько дней вперёд")
    p_sync.add_argument("--back", type=int, default=0, help="сколько дней назад")
    p_sync.add_argument(
        "--competition",
        action="append",
        default=None,
        help="только это соревнование (можно несколько)",
    )
    p_sync.set_defaults(func=cmd_sync_schedule)

    p_history = sub.add_parser("discover-history", help="найти прошедшие матчи за сезоны")
    p_history.add_argument(
        "--season", action="append", required=True, help="сезон, например 2024-2025"
    )
    p_history.add_argument(
        "--competition", action="append", default=None, help="только это соревнование"
    )
    p_history.add_argument("--pause", type=float, default=0.3, help="пауза между запросами")
    p_history.add_argument(
        "--scan", action="store_true", help="перебирать все дни сезона (для кубков)"
    )
    p_history.set_defaults(func=cmd_discover_history)

    p_stats = sub.add_parser("sync-stats", help="догрузить углы и ЖК по прошедшим матчам")
    p_stats.add_argument("--limit", type=int, default=2000, help="сколько матчей за проход")
    p_stats.add_argument("--pause", type=float, default=0.4, help="пауза между запросами")
    p_stats.set_defaults(func=cmd_sync_stats)

    p_venues = sub.add_parser("sync-venues", help="города и координаты стадионов")
    p_venues.add_argument("--limit", type=int, default=400)
    p_venues.add_argument("--pause", type=float, default=0.3)
    p_venues.set_defaults(func=cmd_sync_venues)

    p_predict = sub.add_parser("predict", help="прогноз в процентах на ближайшие матчи")
    p_predict.add_argument("--days", type=int, default=1)
    p_predict.add_argument("--limit", type=int, default=3, help="сколько матчей на лигу")
    p_predict.add_argument("--competition", action="append", default=None)
    p_predict.add_argument("--weather", action="store_true", help="учесть погоду")
    p_predict.set_defaults(func=cmd_predict)

    p_backtest = sub.add_parser("backtest", help="проверка модели на прошедших матчах")
    p_backtest.add_argument("--before", required=True, help="дата отсечки YYYY-MM-DD")
    p_backtest.add_argument("--min-train", type=int, default=300)
    p_backtest.set_defaults(func=cmd_backtest)

    p_deliver = sub.add_parser("deliver", help="разослать прогнозы за N часов до матча")
    p_deliver.add_argument("--lead-hours", type=int, default=5)
    p_deliver.add_argument(
        "--send",
        action="store_true",
        help="реально отправлять (по умолчанию пробный прогон)",
    )
    p_deliver.set_defaults(func=cmd_deliver)

    p_cups = sub.add_parser("backtest-cups", help="бэктест углов и ЖК в еврокубках")
    p_cups.add_argument("--before", required=True, help="дата отсечки YYYY-MM-DD")
    p_cups.add_argument("--min-train", type=int, default=300)
    p_cups.set_defaults(func=cmd_backtest_cups)

    p_selftest = sub.add_parser(
        "selftest-delivery", help="проверить, что два прохода рассылки не дают дублей"
    )
    p_selftest.add_argument("--lead-hours", type=int, default=72)
    p_selftest.set_defaults(func=cmd_selftest_delivery)

    p_seed = sub.add_parser("seed-posts", help="загрузить очередь постов в канал")
    p_seed.add_argument("--file", default="docs/marketing/posts.json")
    p_seed.set_defaults(func=cmd_seed_posts)

    p_publish = sub.add_parser("publish-now", help="опубликовать следующий пост вручную")
    p_publish.add_argument("--channel", default=None)
    p_publish.set_defaults(func=cmd_publish_now)

    p_funnel = sub.add_parser("funnel", help="воронка: шаги start → consent → оплата")
    p_funnel.set_defaults(func=cmd_funnel)

    p_paytest = sub.add_parser("pay-test", help="создать платёж вручную (для стейджа)")
    p_paytest.add_argument("--chat-id", type=int, required=True)
    p_paytest.add_argument("--days", type=int, default=7)
    p_paytest.add_argument("--amount", type=int, default=149)
    p_paytest.add_argument("--email", default=None, help="email для чека 54-ФЗ")
    p_paytest.set_defaults(func=cmd_pay_test)

    p_paypoll = sub.add_parser("pay-poll", help="проверить статусы платежей вручную")
    p_paypoll.set_defaults(func=cmd_pay_poll)

    p_partner = sub.add_parser("add-partner", help="зарегистрировать партнёра")
    p_partner.add_argument("--slug", required=True)
    p_partner.add_argument("--name", required=True)
    p_partner.add_argument("--channel-url", default=None)
    p_partner.add_argument("--audience", default=None)
    p_partner.add_argument("--color", default="#e5320f")
    p_partner.set_defaults(func=cmd_add_partner)

    p_promo = sub.add_parser("add-promo", help="создать промокод партнёра")
    p_promo.add_argument("--code", required=True)
    p_promo.add_argument("--partner", default=None)
    p_promo.add_argument("--days", type=int, default=7)
    p_promo.add_argument("--max-uses", type=int, default=50)
    p_promo.set_defaults(func=cmd_add_promo)

    p_pstats = sub.add_parser("partner-stats", help="статистика по партнёрам")
    p_pstats.add_argument("--slug", default=None)
    p_pstats.set_defaults(func=cmd_partner_stats)

    p_grant = sub.add_parser("grant-days", help="выдать или продлить подписку")
    p_grant.add_argument("--chat-id", type=int, required=True)
    p_grant.add_argument("--days", type=int, default=30)
    p_grant.set_defaults(func=cmd_grant_days)

    p_acc = sub.add_parser("accuracy", help="точность модели за последние N дней")
    p_acc.add_argument("--days", type=int, default=30)
    p_acc.add_argument("--json", default="docs/landing/accuracy.json")
    p_acc.add_argument("--by-league", action="store_true", help="разбивка по соревнованиям")
    p_acc.set_defaults(func=cmd_accuracy)

    p_health = sub.add_parser("health", help="проверить пульс, отправки и очередь")
    p_health.set_defaults(func=cmd_health)

    p_ref = sub.add_parser("sync-referees", help="собрать арбитров по матчам")
    p_ref.add_argument("--limit", type=int, default=200)
    p_ref.add_argument("--pause", type=float, default=0.1)
    p_ref.set_defaults(func=cmd_sync_referees)

    p_digest = sub.add_parser("digest", help="предпросмотр недельной сводки")
    p_digest.set_defaults(func=cmd_digest)

    p_blog = sub.add_parser("seed-blog", help="поставить статьи блога в очередь канала")
    p_blog.add_argument("--dir", default="docs/blog")
    p_blog.set_defaults(func=cmd_seed_blog)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, (args.log_level or "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
