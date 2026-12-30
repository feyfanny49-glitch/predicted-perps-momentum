"""Offline backtest for Meridian Perps Momentum on hourly Kraken candles.

Usage (from the repo root):
    python3 python/backtest.py

Fetches 720 hourly closes per base for the 10 perpetuals from Kraken's public
API, rebalances daily (every 24 hourly bars), charges a 0.045% taker fee per
side on turnover, and prints a table with mean daily return, daily stdev,
total return, max drawdown and annualized MPPM(gamma=10).
"""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass
from typing import Callable, Mapping, Sequence

import market_data
import strategy
import universe

HOURS = 720
REBALANCE_HOURS = 24
TAKER_FEE = 0.00045  # 0.045% per side
MPPM_GAMMA = 10.0
PERIODS_PER_YEAR = 365.0
MIN_CLOSES = strategy.MIN_CLOSES  # 169
MAX_ASSET_WEIGHT = 0.25
MIN_SCORE = 0.25


@dataclass
class Result:
    name: str
    mean_daily: float
    stdev_daily: float
    total_return: float
    max_drawdown: float
    mppm_g10: float
    days: int


def mppm(returns: Sequence[float], gamma: float = MPPM_GAMMA, periods_per_year: float = PERIODS_PER_YEAR) -> float:
    """Annualized Manipulation-Proof Performance Measure over the whole sample.

    MPPM(gamma) = (periods_per_year / (1 - gamma)) * ln(mean((1 + r) ** (1 - gamma)))
    A ruin period (1 + r <= 0) returns the -100 floor.
    """
    if not returns:
        return 0.0
    exponent = 1.0 - gamma
    total = 0.0
    for value in returns:
        growth = 1.0 + value
        if growth <= 0.0:
            return -100.0
        total += growth ** exponent
    mean_growth = total / len(returns)
    if mean_growth <= 0.0:
        return -100.0
    return (periods_per_year / (1.0 - gamma)) * math.log(mean_growth)


def portfolio_metrics(returns: Sequence[float]) -> tuple[float, float, float, float]:
    """Return (mean, sample stdev, total return, max drawdown) for daily returns."""
    count = len(returns)
    if count == 0:
        return 0.0, 0.0, 0.0, 0.0
    mean = sum(returns) / count
    if count > 1:
        variance = sum((value - mean) ** 2 for value in returns) / (count - 1)
    else:
        variance = 0.0
    stdev = math.sqrt(max(variance, 0.0))
    equity = 1.0
    peak = 1.0
    max_drawdown = 0.0
    for value in returns:
        equity *= 1.0 + value
        if equity > peak:
            peak = equity
        drawdown = 1.0 - equity / peak if peak > 0.0 else 0.0
        if drawdown > max_drawdown:
            max_drawdown = drawdown
    total_return = equity - 1.0
    return mean, stdev, total_return, max_drawdown


def momentum_weights(window: Mapping[str, Sequence[float]], gross: float) -> dict[str, float]:
    return strategy.target_weights(
        window,
        gross_target=gross,
        max_asset_weight=MAX_ASSET_WEIGHT,
        min_score=MIN_SCORE,
    )


def long_only_weights(window: Mapping[str, Sequence[float]], gross: float = 1.0) -> dict[str, float]:
    signals = strategy.select_signals(window, min_score=MIN_SCORE)
    long_scores = {base: score for base, score in signals.items() if score > 0.0}
    return strategy.weights_from_scores(
        long_scores,
        gross_target=gross,
        max_asset_weight=MAX_ASSET_WEIGHT,
    )


def simulate(
    history: Mapping[str, Sequence[float]],
    variants: Sequence[tuple[str, Callable[[Mapping[str, Sequence[float]]], dict[str, float]]]],
) -> list[Result]:
    """Run each variant on the shared history; daily rebalance, fee on turnover."""
    bases = sorted(history)
    if not bases:
        raise ValueError("empty history")
    length = min(len(history[base]) for base in bases)
    if length < MIN_CLOSES + REBALANCE_HOURS:
        raise ValueError("not enough hourly closes to backtest")

    starts = list(range(MIN_CLOSES - 1, length - REBALANCE_HOURS, REBALANCE_HOURS))
    per_variant: dict[str, list[float]] = {name: [] for name, _ in variants}
    previous_weights: dict[str, dict[str, float]] = {name: {} for name, _ in variants}

    for start in starts:
        window = {base: list(history[base][: start + 1]) for base in bases}
        forward_returns: dict[str, float] = {}
        for base in bases:
            entry = float(history[base][start])
            entry_next = float(history[base][start + REBALANCE_HOURS])
            forward_returns[base] = entry_next / entry - 1.0 if entry > 0.0 else 0.0

        for name, builder in variants:
            weights = builder(window)
            prev = previous_weights[name]
            turnover = 0.0
            for base in set(weights) | set(prev):
                turnover += abs(weights.get(base, 0.0) - prev.get(base, 0.0))
            fee = TAKER_FEE * turnover
            gross_return = sum(weights.get(base, 0.0) * forward_returns[base] for base in bases)
            per_variant[name].append(gross_return - fee)
            previous_weights[name] = weights

    results: list[Result] = []
    for name, _ in variants:
        returns = per_variant[name]
        mean, stdev, total_return, max_drawdown = portfolio_metrics(returns)
        results.append(
            Result(
                name=name,
                mean_daily=mean,
                stdev_daily=stdev,
                total_return=total_return,
                max_drawdown=max_drawdown,
                mppm_g10=mppm(returns),
                days=len(returns),
            )
        )
    return results


def _pct(value: float) -> str:
    return f"{value * 100.0:+.3f}%"


def format_table(results: Sequence[Result]) -> str:
    lines: list[str] = []
    header = f"{'variant':<24} {'mean_daily':>11} {'daily_stdev':>11} {'total_return':>13} {'max_drawdown':>13} {'MPPM(g=10)':>12}"
    lines.append(header)
    lines.append("-" * len(header))
    for result in results:
        lines.append(
            f"{result.name:<24} "
            f"{_pct(result.mean_daily):>11} "
            f"{_pct(result.stdev_daily):>11} "
            f"{_pct(result.total_return):>13} "
            f"{_pct(-result.max_drawdown):>13} "
            f"{result.mppm_g10:>12.4f}"
        )
    return "\n".join(lines)


def run(hours: int = HOURS) -> list[Result]:
    history = market_data.build_history(universe.BASES, hours=hours)
    variants: list[tuple[str, Callable[[Mapping[str, Sequence[float]]], dict[str, float]]]] = [
        ("momentum@gross=1.0", lambda window: momentum_weights(window, 1.0)),
        ("momentum@gross=2.0", lambda window: momentum_weights(window, 2.0)),
        ("long_only@gross=1.0", lambda window: long_only_weights(window, 1.0)),
    ]
    results = simulate(history, variants)
    first = results[0] if results else None
    days = first.days if first else 0
    print(
        f"Meridian Perps Momentum backtest: {len(universe.INSTRUMENTS)} perpetuals, "
        f"{hours} hourly Kraken closes, {days} daily rebalances, "
        f"taker fee {TAKER_FEE * 100:.3f}%/side, MPPM gamma={MPPM_GAMMA:g} annualized {PERIODS_PER_YEAR:g}/yr"
    )
    print(format_table(results))
    return results


def main() -> int:
    try:
        run()
    except Exception as exc:  # network or data problem
        print(f"backtest failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
