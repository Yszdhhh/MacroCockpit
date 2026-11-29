"""Point-in-time freeze and local replay of professional opinion overlays."""
from __future__ import annotations

import hashlib
import json
from bisect import bisect_left
from copy import deepcopy
from datetime import date, datetime
from pathlib import Path
from statistics import mean
from typing import Any

from backend.opinion_evidence import (
    aggregate_symbol_opinion_layer,
    observation_at,
    observed_forum_as_of,
    observed_post_as_of,
    summarize_ordinary_heat_context,
)
from backend.runtime import BJT, file_lock, is_finite
from backend.signal_advisor import ASSET_CATEGORY_MAP, TRACK_FOR_SYMBOL, detect_day_setup

_SCHEMES = (
    "tech_only",
    "tech_plus_equal_pro",
    "tech_plus_platform_calibrated",
    "tech_plus_calibrated_resonance",
)
_HORIZONS = (5, 20)


def freeze_decision_snapshot(
    as_of_iso: str,
    *,
    symbols: list[str],
    raw_posts: list[dict[str, Any]],
    roster: dict[str, Any],
    market_bars: dict[str, tuple[list[str], list[float]]],
    forum_sentiment: dict[str, Any] | None = None,
    output_dir: Path | None = None,
    rules_version: str = "shadow-v1",
) -> dict[str, Any]:
    """Freeze closed bars and visible inputs. Pass an output directory to persist a copy."""
    cutoff = observation_at(as_of_iso)
    if cutoff is None:
        raise ValueError("Invalid snapshot cutoff")
    cutoff_date = date.fromisoformat(as_of_iso[:10]).isoformat()
    symbols = sorted(set(symbols))
    closed = {}
    for symbol in symbols:
        dates, closes = market_bars.get(symbol, ([], []))
        if len(dates) != len(closes):
            raise ValueError(f"Mismatched bar dates and closes for {symbol}")
        bars = sorted((day, close) for day, close in zip(dates, closes) if day <= cutoff_date)
        closed[symbol] = ([day for day, _ in bars], [close for _, close in bars])
    visible_roster = {
        **roster,
        "authors": [
            row for row in roster.get("authors", []) if isinstance(row, dict)
            and (reviewed := observation_at(row.get("last_reviewed_at"))) and reviewed <= cutoff
            and (effective := observation_at(row.get("effective_from"))) and effective <= cutoff
        ],
    }
    snapshot = deepcopy({
        "as_of_iso": as_of_iso, "symbols": symbols, "rules_version": rules_version,
        "raw_posts": [
            post for raw in raw_posts
            if isinstance(raw, dict) and (post := observed_post_as_of(raw, cutoff)) is not None
        ],
        "roster": visible_roster, "market_bars": closed,
        "forum_sentiment": observed_forum_as_of(forum_sentiment, cutoff),
    })
    encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, allow_nan=False)
    snapshot["data_version"] = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    if output_dir is not None:
        path = Path(output_dir) / "shadow_snapshots.jsonl"
        line = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
        with file_lock(path), path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(line)
    return snapshot


def split_chronological_with_embargo(
    records: list[dict[str, Any]],
    *,
    train_ratio: float = 0.6,
    embargo_bars: int = 20,
    trading_calendar: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Keep entire signal dates together and purge in-sample labels touching the test period."""
    if not 0 <= train_ratio <= 1 or type(embargo_bars) is not int or embargo_bars < 0:
        raise ValueError("Invalid train ratio or embargo")
    ordered = sorted(records, key=lambda row: row["signal_date"])
    signal_dates = sorted({row["signal_date"] for row in ordered})
    split_idx = int(len(signal_dates) * train_ratio)
    boundary = signal_dates[split_idx] if split_idx < len(signal_dates) else None
    if boundary is None:
        train, test = ordered, []
    else:
        calendar = sorted(set(trading_calendar or ()) | set(signal_dates))
        by_date = {day: idx for idx, day in enumerate(calendar)}
        boundary_bar = by_date[boundary]
        train, test = [], []
        for row in ordered:
            day = row["signal_date"]
            if day >= boundary:
                test.append(row)
            elif by_date[day] + embargo_bars < boundary_bar and (row.get("label_end_date") or day) < boundary:
                train.append(row)
    return train, test, {
        "split_date": boundary, "embargo_bars": embargo_bars, "train_n": len(train),
        "test_n": len(test), "purged_n": len(ordered) - len(train) - len(test),
    }


def _replay_candidates(inputs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(
        inputs, key=lambda row: observation_at(
            row.get("as_of_iso") or row.get("as_of") or row.get("signal_date"),
        ) or datetime.min.replace(tzinfo=BJT),
    )
    seen: set[tuple[str, str, int]] = set()
    candidates = []
    for row in ordered:
        as_of = observation_at(row.get("as_of_iso") or row.get("as_of"))
        bars = row.get("market_bars")
        if isinstance(bars, dict):
            if as_of is None:
                continue
            last_date = str(row.get("as_of_iso") or row.get("as_of"))[:10]
            plans = []
            for symbol in row.get("symbols", []):
                dates, closes = bars.get(symbol, ([], []))
                idx = bisect_left(dates, last_date)
                if idx == len(dates) or dates[idx] != last_date:
                    idx -= 1
                if idx < 0 or len(dates) != len(closes) or any(
                    not is_finite(px) or px <= 0 for px in closes[:idx + 1]
                ):
                    continue
                setup = detect_day_setup(symbol, dates, closes, idx)
                if setup:
                    plans.append({**setup, "symbol": symbol, "signal_date": dates[idx]})
        else:
            plans = [row]
        for plan in plans:
            symbol, day, sign = plan.get("symbol"), plan.get("signal_date"), plan.get("stance_sign")
            if not isinstance(symbol, str) or not isinstance(day, str) or type(sign) is not int or sign not in (-1, 1):
                continue
            cutoff = as_of or observation_at(f"{day}T23:59:59.999999+08:00")
            key = (symbol, day, sign)
            if cutoff and key not in seen:
                seen.add(key)
                candidates.append({**plan, "cutoff": cutoff, "input": row})
    return candidates


def _opinion_decisions(candidate: dict[str, Any], default_roster: dict[str, Any]) -> tuple[list[float], str]:
    source = candidate["input"]
    symbol = candidate["symbol"]
    domain = candidate.get("category") or ASSET_CATEGORY_MAP.get(symbol, "equities")
    cutoff = candidate["cutoff"]
    posts = source.get("raw_posts") or []
    roster = source.get("roster", default_roster)
    context = observed_forum_as_of(source.get("forum_sentiment"), cutoff)
    heat = summarize_ordinary_heat_context(symbol, TRACK_FOR_SYMBOL.get(symbol, ""), context)["heat_tag"]
    if not posts:
        return [1.0, 0.0, 0.0, 0.0], heat
    reliability = source.get("platform_reliability")
    calibrated_at = observation_at(source.get("platform_reliability_as_of"))
    kwargs = {
        "roster": roster, "as_of_iso": cutoff.isoformat(),
        "platform_reliability": reliability if isinstance(reliability, dict) and calibrated_at and calibrated_at <= cutoff else None,
    }
    layer = aggregate_symbol_opinion_layer(symbol, domain, posts, **kwargs)
    resonant = aggregate_symbol_opinion_layer(symbol, domain, posts, **kwargs, enable_resonance=True)
    sign = candidate["stance_sign"]
    return [
        1.0,
        sign * (layer["bull_count"] - layer["bear_count"]),
        sign * layer["capped_net_score"],
        sign * resonant["capped_net_score"],
    ], heat


def _sample_metrics(rows: list[dict[str, Any]], scheme: str) -> dict[str, Any]:
    decisions = [(row["decisions"][scheme], row["outcomes"]) for row in rows]
    result: dict[str, Any] = {
        "n": len(rows),
        "effective_coverage": sum(abs(score) > 1e-12 for score, _ in decisions) / len(rows) if rows else 0.0,
        "selected_n": sum(score >= -1e-12 for score, _ in decisions),
    }
    for horizon in _HORIZONS:
        values = [
            outcomes[horizon] if score >= -1e-12 else (0.0, 0.0)
            for score, outcomes in decisions if horizon in outcomes
        ]
        result.update({
            f"n_{horizon}d": len(values),
            f"mean_dir_return_{horizon}d": mean(ret for ret, _ in values) if values else None,
            f"mae_{horizon}d": mean(mae for _, mae in values) if values else None,
            f"hit_rate_{horizon}d": mean(ret > 0 for ret, _ in values) if values else None,
        })
    return result


def _scheme_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        scheme: {
            "all_sample": _sample_metrics(rows, scheme),
            "covered_subset": _sample_metrics(
                [row for row in rows if abs(row["decisions"][scheme]) > 1e-12], scheme,
            ),
        }
        for scheme in _SCHEMES
    }


def evaluate_shadow_schemes(
    snapshots_or_plans: list[dict[str, Any]],
    price_series: dict[str, tuple[list[str], list[float]]],
    *,
    roster: dict[str, Any],
    embargo_bars: int = 20,
) -> dict[str, Any]:
    """Replay one fixed candidate set; opposition abstains and missing evidence uses the technical baseline."""
    rows = []
    for candidate in _replay_candidates(snapshots_or_plans):
        symbol, day, sign = candidate["symbol"], candidate["signal_date"], candidate["stance_sign"]
        dates, closes = price_series.get(symbol, ([], []))
        idx = bisect_left(dates, day)
        if idx == len(dates) or dates[idx] != day or len(dates) != len(closes):
            continue
        entry = candidate.get("entry_price", closes[idx])
        if not is_finite(entry) or float(entry) <= 0:
            continue
        outcomes = {}
        for horizon in _HORIZONS:
            window = closes[idx + 1:idx + horizon + 1]
            if len(window) == horizon and all(is_finite(px) and float(px) > 0 for px in window):
                returns = [100 * sign * (float(px) / float(entry) - 1.0) for px in window]
                outcomes[horizon] = (returns[-1], max(0.0, -min(returns)))
        decisions, heat = _opinion_decisions(candidate, roster)
        label_end = idx + max(embargo_bars, *_HORIZONS)
        rows.append({
            "symbol": symbol, "signal_date": day, "outcomes": outcomes, "heat_tag": heat,
            "decisions": dict(zip(_SCHEMES, decisions)),
            "label_end_date": dates[label_end] if label_end < len(dates) else "9999-12-31",
        })
    calendar = sorted({day for dates, _ in price_series.values() for day in dates})
    _, test, split = split_chronological_with_embargo(
        rows, embargo_bars=max(embargo_bars, *_HORIZONS), trading_calendar=calendar,
    )
    return {
        "schemes": _scheme_metrics(rows),
        "out_of_sample": _scheme_metrics(test),
        "split": split,
        "ordinary_heat_background": {
            tag: _sample_metrics([row for row in rows if row["heat_tag"] == tag], "tech_only")
            for tag in sorted({row["heat_tag"] for row in rows})
        },
    }
