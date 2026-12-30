"""Meridian Perps Momentum signal and sizing, as pure functions (no I/O).

Signal: cross-sectional momentum on hourly closes.
  r24  = close[-1] / close[-25]  - 1
  r72  = close[-1] / close[-73]  - 1
  r168 = close[-1] / close[-169] - 1
Each horizon is z-scored across the universe with the population standard
deviation (zero spread contributes 0), then blended:
  score = 0.25*z24 + 0.35*z72 + 0.40*z168
A base is traded only when abs(score) >= MIN_SCORE (0.25) and the score has
the same sign as its 168-hour return (the 7-day trend filter).
"""

from __future__ import annotations

import math
from typing import Mapping, Sequence

RET24_HOURS = 24
RET72_HOURS = 72
RET168_HOURS = 168
MIN_CLOSES = RET168_HOURS + 1  # 169 closes so close[-169] exists

WEIGHT_R24 = 0.25
WEIGHT_R72 = 0.35
WEIGHT_R168 = 0.40

MIN_SCORE = 0.25
GROSS_TARGET = 2.0
MAX_ASSET_WEIGHT = 0.25

_EPS = 1e-12


def _horizon_return(closes: Sequence[float], hours: int) -> float | None:
    if len(closes) <= hours:
        return None
    start = float(closes[-hours - 1])
    end = float(closes[-1])
    if not (math.isfinite(start) and math.isfinite(end)) or start <= 0.0:
        return None
    return end / start - 1.0


def _population_z(values: Mapping[str, float]) -> dict[str, float]:
    count = len(values)
    if count == 0:
        return {}
    mean = sum(values.values()) / count
    variance = sum((value - mean) ** 2 for value in values.values()) / count
    if variance <= _EPS * _EPS:
        return {key: 0.0 for key in values}
    stdev = math.sqrt(variance)
    return {key: (value - mean) / stdev for key, value in values.items()}


def _sign(value: float) -> int:
    if value > 0.0:
        return 1
    if value < 0.0:
        return -1
    return 0


def momentum_components(history: Mapping[str, Sequence[float]]) -> dict[str, dict[str, float]] | None:
    """Compute returns, z-scores and blended score per base.

    Returns ``None`` when the history is empty or any base has fewer than 169
    hourly closes (or a non-positive price).
    """
    if not history:
        return None
    bases = sorted(history)
    returns: dict[str, dict[str, float]] = {}
    for base in bases:
        closes = history.get(base)
        if closes is None or len(closes) < MIN_CLOSES:
            return None
        r24 = _horizon_return(closes, RET24_HOURS)
        r72 = _horizon_return(closes, RET72_HOURS)
        r168 = _horizon_return(closes, RET168_HOURS)
        if r24 is None or r72 is None or r168 is None:
            return None
        returns[base] = {"r24": r24, "r72": r72, "r168": r168}

    z24 = _population_z({base: returns[base]["r24"] for base in bases})
    z72 = _population_z({base: returns[base]["r72"] for base in bases})
    z168 = _population_z({base: returns[base]["r168"] for base in bases})

    components: dict[str, dict[str, float]] = {}
    for base in bases:
        score = (
            WEIGHT_R24 * z24[base]
            + WEIGHT_R72 * z72[base]
            + WEIGHT_R168 * z168[base]
        )
        components[base] = {
            "r24": returns[base]["r24"],
            "r72": returns[base]["r72"],
            "r168": returns[base]["r168"],
            "z24": z24[base],
            "z72": z72[base],
            "z168": z168[base],
            "score": score,
        }
    return components


def momentum_scores(history: Mapping[str, Sequence[float]]) -> dict[str, float] | None:
    """Return ``{base: score}`` or ``None`` when history is too short."""
    components = momentum_components(history)
    if components is None:
        return None
    return {base: row["score"] for base, row in components.items()}


def select_signals(
    history: Mapping[str, Sequence[float]],
    min_score: float = MIN_SCORE,
) -> dict[str, float]:
    """Keep bases that clear the score floor and the 7-day trend filter.

    A base is selected when ``abs(score) >= min_score`` AND the sign of the
    score equals the sign of its 168-hour return (``sign(score) == sign(r168)``).
    Returns ``{base: score}``; an empty dict means stay flat.
    """
    components = momentum_components(history)
    if not components:
        return {}
    selected: dict[str, float] = {}
    for base, row in components.items():
        score = row["score"]
        r168 = row["r168"]
        if score == 0.0 or abs(score) < min_score:
            continue
        if _sign(score) != _sign(r168):
            continue
        selected[base] = score
    return selected


def weights_from_scores(
    scores: Mapping[str, float],
    gross_target: float = GROSS_TARGET,
    max_asset_weight: float = MAX_ASSET_WEIGHT,
) -> dict[str, float]:
    """Turn signed scores into signed portfolio weights.

    Raw weights are ``score / sum(abs(scores)) * gross_target``; any weight
    above ``max_asset_weight`` is clamped and its excess is redistributed to
    the remaining uncapped assets in proportion to their absolute scores.
    The result always has ``sum(abs(w)) <= gross_target``.
    """
    if not scores or gross_target <= 0.0 or max_asset_weight <= 0.0:
        return {}

    free: dict[str, float] = {}
    for base, raw in scores.items():
        magnitude = abs(float(raw))
        if magnitude > 0.0 and math.isfinite(magnitude):
            free[base] = magnitude
    if not free:
        return {}

    capped: dict[str, float] = {}
    for _ in range(16):
        if not free:
            break
        remaining = gross_target - sum(abs(weight) for weight in capped.values())
        if remaining <= _EPS:
            break
        free_total = sum(free.values())
        if free_total <= 0.0:
            break
        proposed = {base: remaining * (magnitude / free_total) for base, magnitude in free.items()}
        over = {base: weight for base, weight in proposed.items() if weight > max_asset_weight + 1e-15}
        if not over:
            for base, weight in proposed.items():
                capped[base] = weight if float(scores[base]) >= 0.0 else -weight
            free = {}
            break
        for base in sorted(over):
            capped[base] = max_asset_weight if float(scores[base]) >= 0.0 else -max_asset_weight
            del free[base]

    gross = sum(abs(weight) for weight in capped.values())
    if gross > gross_target and gross > 0.0:
        scale = gross_target / gross
        capped = {base: weight * scale for base, weight in capped.items()}

    return {base: weight for base, weight in sorted(capped.items()) if abs(weight) > _EPS}


def target_weights(
    history: Mapping[str, Sequence[float]],
    gross_target: float = GROSS_TARGET,
    max_asset_weight: float = MAX_ASSET_WEIGHT,
    min_score: float = MIN_SCORE,
) -> dict[str, float]:
    """Signed target weights for the selected signals, capped per asset."""
    signals = select_signals(history, min_score=min_score)
    return weights_from_scores(signals, gross_target=gross_target, max_asset_weight=max_asset_weight)


def realized_vol(
    history: Mapping[str, Sequence[float]],
    weights: Mapping[str, float],
    lookback_hours: int = 168,
) -> float:
    """Sample stdev of the hourly portfolio return implied by constant weights.

    For telemetry only: each hour's portfolio return is the weighted sum of
    the bases' hourly simple returns over the last ``lookback_hours`` bars.
    """
    if not weights or lookback_hours < 2:
        return 0.0
    series: dict[str, list[float]] = {}
    for base, weight in weights.items():
        if weight == 0.0:
            continue
        closes = history.get(base)
        if closes is None or len(closes) < 2:
            continue
        series[base] = [float(value) for value in closes]
    if not series:
        return 0.0

    hours = min(int(lookback_hours), min(len(closes) - 1 for closes in series.values()))
    if hours < 2:
        return 0.0

    portfolio_returns: list[float] = []
    for offset in range(hours, 0, -1):
        hour_return = 0.0
        usable = True
        for base, closes in series.items():
            previous = closes[-offset - 1]
            current = closes[-offset]
            if previous <= 0.0:
                usable = False
                break
            hour_return += float(weights[base]) * (current / previous - 1.0)
        if usable:
            portfolio_returns.append(hour_return)

    if len(portfolio_returns) < 2:
        return 0.0
    mean = sum(portfolio_returns) / len(portfolio_returns)
    variance = sum((value - mean) ** 2 for value in portfolio_returns) / (len(portfolio_returns) - 1)
    return math.sqrt(max(variance, 0.0))
