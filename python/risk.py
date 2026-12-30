"""Risk controls for Meridian Perps Momentum: stop loss, drawdown brake, order caps.

Pure functions plus a small decision dataclass; no network or file I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
import math
from typing import Any

STOP_LOSS_PCT = 0.08
MAX_ORDER_FRAC = 0.20
MIN_ORDER_FRAC = 0.01
# The venue's hard rule: one order may open or add at most 25% of equity.
VENUE_MAX_ORDER_FRAC = 0.25
DRAWDOWN_HALVE_AT = 0.90  # equity <= peak * 0.90 -> halve gross target
DRAWDOWN_HALT_AT = 0.85  # equity <= peak * 0.85 -> close all and pause 12h
HALT_SECONDS = 12 * 3600
QTY_DECIMALS = 8

_EPS = 1e-12


@dataclass
class BrakeDecision:
    """Drawdown-brake outcome for one cycle."""

    action: str  # "normal" | "halve" | "halt"
    gross_multiplier: float  # 1.0 | 0.5 | 0.0
    equity: float
    peak_equity: float
    drawdown: float  # fraction, 0.0 at the peak
    pause_until: float  # unix seconds; 0.0 when not paused
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "gross_multiplier": self.gross_multiplier,
            "equity": self.equity,
            "peak_equity": self.peak_equity,
            "drawdown": self.drawdown,
            "pause_until": self.pause_until,
            "reason": self.reason,
        }


def stop_loss_triggered(
    unrealized_pnl: float,
    cost_basis: float,
    stop_loss_pct: float = STOP_LOSS_PCT,
) -> bool:
    """True when unrealized PnL is at most -stop_loss_pct of the cost basis."""
    basis = abs(float(cost_basis))
    if not math.isfinite(basis) or basis <= 0.0:
        return False
    pnl = float(unrealized_pnl)
    if not math.isfinite(pnl):
        return False
    return pnl <= -abs(float(stop_loss_pct)) * basis


def drawdown_brake(
    equity: float,
    peak_equity: float,
    now: float,
    pause_until: float = 0.0,
    halve_at: float = DRAWDOWN_HALVE_AT,
    halt_at: float = DRAWDOWN_HALT_AT,
    halt_seconds: float = HALT_SECONDS,
) -> BrakeDecision:
    """Decide the drawdown response.

    - An active pause (pause_until > now) closes everything and opens nothing.
    - equity <= peak * 0.85: close everything, open nothing for 12 hours.
    - equity <= peak * 0.90: halve the gross target.
    - otherwise: normal.
    """
    eq = float(equity)
    if not math.isfinite(eq) or eq <= 0.0:
        raise ValueError("equity must be positive")
    peak = max(float(peak_equity or 0.0), eq)
    if not math.isfinite(peak) or peak <= 0.0:
        peak = eq
    drawdown = max(0.0, 1.0 - eq / peak)

    if pause_until and float(pause_until) > float(now):
        return BrakeDecision(
            action="halt",
            gross_multiplier=0.0,
            equity=eq,
            peak_equity=peak,
            drawdown=drawdown,
            pause_until=float(pause_until),
            reason="paused",
        )
    if eq <= peak * halt_at + 1e-12:
        return BrakeDecision(
            action="halt",
            gross_multiplier=0.0,
            equity=eq,
            peak_equity=peak,
            drawdown=drawdown,
            pause_until=float(now) + float(halt_seconds),
            reason="drawdown_halt",
        )
    if eq <= peak * halve_at + 1e-12:
        return BrakeDecision(
            action="halve",
            gross_multiplier=0.5,
            equity=eq,
            peak_equity=peak,
            drawdown=drawdown,
            pause_until=0.0,
            reason="drawdown_halve",
        )
    return BrakeDecision(
        action="normal",
        gross_multiplier=1.0,
        equity=eq,
        peak_equity=peak,
        drawdown=drawdown,
        pause_until=0.0,
        reason="normal",
    )


def floor_qty(qty: float, decimals: int = QTY_DECIMALS) -> str:
    """Round a positive quantity down to ``decimals`` places as a decimal string."""
    if qty is None:
        return f"{0.0:.{decimals}f}"
    value = float(qty)
    if not math.isfinite(value) or value <= 0.0:
        return f"{0.0:.{decimals}f}"
    quantum = Decimal(1).scaleb(-int(decimals))
    rounded = Decimal(repr(value)).quantize(quantum, rounding=ROUND_DOWN)
    if rounded <= 0:
        return f"{0.0:.{decimals}f}"
    return f"{rounded:.{decimals}f}"


def qty_for_notional(notional: float, price: float, decimals: int = QTY_DECIMALS) -> str:
    """Quantity (rounded down) worth ``notional`` at ``price``, as a string."""
    unit = float(price)
    if not math.isfinite(unit) or unit <= 0.0:
        return f"{0.0:.{decimals}f}"
    return floor_qty(abs(float(notional)) / unit, decimals=decimals)


def order_chunks(
    delta_notional: float,
    equity: float,
    max_order_frac: float = MAX_ORDER_FRAC,
    min_order_frac: float = MIN_ORDER_FRAC,
) -> list[float]:
    """Split a signed notional change into venue-safe order chunks.

    Every chunk has ``abs(chunk) <= min(max_order_frac, 0.25) * equity`` and
    the same sign as ``delta_notional``. Changes smaller than
    ``min_order_frac * equity`` are ignored (returns ``[]``); a tail smaller
    than that floor is dropped rather than sent.
    """
    equity_value = float(equity)
    if not math.isfinite(equity_value) or equity_value <= 0.0:
        return []
    frac = min(abs(float(max_order_frac)), VENUE_MAX_ORDER_FRAC)
    cap = frac * equity_value
    if cap <= 0.0:
        return []
    minimum = max(0.0, float(min_order_frac)) * equity_value
    delta = float(delta_notional)
    if not math.isfinite(delta) or abs(delta) <= _EPS:
        return []
    if abs(delta) < minimum - _EPS:
        return []

    sign = 1.0 if delta > 0.0 else -1.0
    remaining = abs(delta)
    chunks: list[float] = []
    guard = 0
    while remaining >= (minimum - _EPS) and remaining > _EPS and guard < 1000:
        guard += 1
        piece = min(remaining, cap)
        if piece < minimum - _EPS:
            break
        chunks.append(sign * piece)
        remaining -= piece
    return chunks
