"""Meridian Perps Momentum: cross-sectional momentum bot for predicted-perps-week-01.

Python 3.13 standard library only. Trades the 10 Hyperliquid perpetuals on
predicted.gg using Kraken public spot candles as the price feed (no Kraken key
needed). Every order is tagged with client_order_id "mf1.<commit8>.<seq>".

Environment variables (never commit keys):
  CT_API_KEY          predicted.gg API key (required unless DRY_RUN=1)
  RACE_COMMIT8        first 8 lowercase hex chars of the submitted commit
                       (required unless DRY_RUN=1, must match ^[0-9a-f]{8}$)
  PREDICTED_API_URL   base URL, default https://api.predicted.gg (CT_API_URL accepted)
  POLL_INTERVAL_SEC   seconds between cycles, default 60 (min 15)
  REBALANCE_SEC       seconds between book rebalances, default 900 (min 60)
  STATE_PATH           state JSON, default $HOME/.predicted/meridian_state.json
  GROSS_TARGET         total gross exposure, default 2.0
  MAX_ASSET_WEIGHT    per-asset weight cap, default 0.25
  MIN_SCORE            absolute score floor, default 0.25
  MAX_ORDER_FRAC      per-order cap as a fraction of equity, default 0.20
                       (never above the venue's 0.25 hard rule)
  MIN_ORDER_FRAC      ignore changes below this equity fraction, default 0.01
  STOP_LOSS_PCT       stop loss as a fraction of cost basis, default 0.08
  DRY_RUN=1            read-only: compute the plan from live Kraken data and
                       print it; never calls predicted.gg and needs no key
  ONCE=1               run one cycle and exit 0

Each action is printed as one JSON line on stdout:
  {"ts", "action", "symbol", "client_order_id", ["notional"|"qty"], "order_id", "status", ...}
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import threading
import time
from typing import Any, Mapping

import broker
import market_data
import risk
import strategy
import universe

ASSET_CLASS = "crypto"
ORDER_TYPE = "market"
TIME_IN_FORCE = "gtc"
HISTORY_HOURS = 720
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
DRY_RUN_EQUITY = 100000.0
_ERROR_LIMIT = 400


class ConfigError(RuntimeError):
    """Invalid or missing environment configuration."""


@dataclass
class BotConfig:
    api_key: str
    commit8: str
    base_url: str
    dry_run: bool
    once: bool
    poll_interval: int
    rebalance_sec: int
    state_path: Path
    gross_target: float
    max_asset_weight: float
    min_score: float
    max_order_frac: float
    min_order_frac: float
    stop_loss_pct: float


@dataclass
class PlannedOrder:
    action: str  # "open" | "close"
    symbol: str
    base: str
    side: str
    reason: str
    notional: str | None = None
    qty: str | None = None


def _env_float(
    name: str,
    default: float,
    *,
    minimum: float | None = None,
    strictly_positive: bool = False,
) -> float:
    raw = os.environ.get(name, "").strip()
    if raw == "":
        value = float(default)
    else:
        try:
            value = float(raw)
        except ValueError as exc:
            raise ConfigError(f"{name} must be a number, got {raw!r}") from exc
    if not math.isfinite(value):
        raise ConfigError(f"{name} must be finite")
    if strictly_positive and value <= 0.0:
        raise ConfigError(f"{name} must be > 0")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}")
    return value


def _env_int(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if raw == "":
        value = int(default)
    else:
        try:
            value = int(raw)
        except ValueError as exc:
            raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    return max(minimum, value)


def load_config() -> BotConfig:
    dry_run = os.environ.get("DRY_RUN", "").strip() == "1"
    once = os.environ.get("ONCE", "").strip() == "1"
    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8_raw = os.environ.get("RACE_COMMIT8", "").strip()

    if dry_run:
        # Never keep an API key around in read-only mode; never require one.
        api_key = ""
        commit8 = commit8_raw if COMMIT8_RE.fullmatch(commit8_raw) else "00000000"
    else:
        if not api_key:
            raise ConfigError("CT_API_KEY is required unless DRY_RUN=1")
        if not commit8_raw:
            raise ConfigError("RACE_COMMIT8 is required unless DRY_RUN=1")
        if not COMMIT8_RE.fullmatch(commit8_raw):
            raise ConfigError(
                "RACE_COMMIT8 must match ^[0-9a-f]{8}$ (first 8 hex chars of the submitted commit)"
            )
        commit8 = commit8_raw

    base_url = (
        os.environ.get("PREDICTED_API_URL", "").strip()
        or os.environ.get("CT_API_URL", "").strip()
        or broker.DEFAULT_API_URL
    )

    state_raw = os.environ.get("STATE_PATH", "").strip()
    if state_raw:
        state_path = Path(state_raw).expanduser()
    else:
        state_path = Path.home() / ".predicted" / "meridian_state.json"

    max_order_frac = _env_float("MAX_ORDER_FRAC", risk.MAX_ORDER_FRAC, strictly_positive=True)
    if max_order_frac > risk.VENUE_MAX_ORDER_FRAC:
        max_order_frac = risk.VENUE_MAX_ORDER_FRAC
    min_order_frac = _env_float("MIN_ORDER_FRAC", risk.MIN_ORDER_FRAC, minimum=0.0)
    if min_order_frac > max_order_frac:
        raise ConfigError("MIN_ORDER_FRAC must be <= MAX_ORDER_FRAC")

    max_asset_weight = _env_float("MAX_ASSET_WEIGHT", strategy.MAX_ASSET_WEIGHT, strictly_positive=True)
    if max_asset_weight > 1.0:
        raise ConfigError("MAX_ASSET_WEIGHT must be <= 1.0")

    return BotConfig(
        api_key=api_key,
        commit8=commit8,
        base_url=base_url,
        dry_run=dry_run,
        once=once,
        poll_interval=_env_int("POLL_INTERVAL_SEC", 60, 15),
        rebalance_sec=_env_int("REBALANCE_SEC", 900, 60),
        state_path=state_path,
        gross_target=_env_float("GROSS_TARGET", strategy.GROSS_TARGET, strictly_positive=True),
        max_asset_weight=max_asset_weight,
        min_score=_env_float("MIN_SCORE", strategy.MIN_SCORE, minimum=0.0),
        max_order_frac=max_order_frac,
        min_order_frac=min_order_frac,
        stop_loss_pct=_env_float("STOP_LOSS_PCT", risk.STOP_LOSS_PCT, strictly_positive=True),
    )


def fresh_state() -> dict[str, Any]:
    return {
        "seq": int(time.time()),
        "peak_equity": 0.0,
        "pause_until": 0.0,
        "last_rebalance_ts": 0.0,
    }


def load_state(path: Path) -> dict[str, Any]:
    state = fresh_state()
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except FileNotFoundError:
        return state
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"state file unreadable ({path}), starting fresh: {exc}", file=sys.stderr)
        return state
    if not isinstance(data, dict):
        return state
    seq = data.get("seq")
    if isinstance(seq, (int, float)) and not isinstance(seq, bool) and math.isfinite(float(seq)) and seq >= 0:
        state["seq"] = int(seq)
    for key in ("peak_equity", "pause_until", "last_rebalance_ts"):
        value = data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)):
            state[key] = float(value)
    return state


def save_state(path: Path, state: Mapping[str, Any]) -> None:
    """Atomically persist state: temp file in the same directory, then os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(dict(state), indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def emit(
    action: str,
    *,
    symbol: str | None = None,
    client_order_id: str | None = None,
    order_id: str | None = None,
    status: str | None = None,
    notional: str | None = None,
    qty: str | None = None,
    **extra: Any,
) -> None:
    """Print one JSON action line on stdout."""
    record: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "symbol": symbol,
        "client_order_id": client_order_id,
    }
    if notional is not None:
        record["notional"] = notional
    if qty is not None:
        record["qty"] = qty
    record["order_id"] = order_id
    record["status"] = status
    for key, value in extra.items():
        record[key] = value
    print(json.dumps(record, default=str), flush=True)


def _safe_error(exc: Exception, secret: str) -> str:
    message = str(exc)
    if secret:
        message = message.replace(secret, "***")
    return message[:_ERROR_LIMIT]


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def position_notional(item: Mapping[str, Any], fallback_price: float = 0.0) -> float:
    """Signed notional: market_value, or qty * mark_price when missing."""
    market_value = _to_float(item.get("market_value"))
    if market_value is not None:
        return market_value
    qty = _to_float(item.get("qty")) or 0.0
    mark = _to_float(item.get("mark_price"))
    if mark is None or mark <= 0.0:
        mark = float(fallback_price or 0.0)
    return qty * mark


def position_cost_basis(item: Mapping[str, Any]) -> float:
    cost_basis = _to_float(item.get("cost_basis"))
    if cost_basis is not None and abs(cost_basis) > 0.0:
        return abs(cost_basis)
    qty = _to_float(item.get("qty")) or 0.0
    avg_cost = _to_float(item.get("avg_cost")) or 0.0
    return abs(qty * avg_cost)


def position_unrealized(item: Mapping[str, Any]) -> float:
    unrealized = _to_float(item.get("unrealized_pnl"))
    if unrealized is not None:
        return unrealized
    qty = _to_float(item.get("qty")) or 0.0
    mark = _to_float(item.get("mark_price")) or 0.0
    avg_cost = _to_float(item.get("avg_cost")) or 0.0
    return (mark - avg_cost) * qty


def _planned_to_dict(order: PlannedOrder) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "action": order.action,
        "symbol": order.symbol,
        "side": order.side,
        "reason": order.reason,
    }
    if order.notional is not None:
        entry["notional"] = order.notional
    if order.qty is not None:
        entry["qty"] = order.qty
    return entry


def submit_order(
    config: BotConfig,
    state: dict[str, Any],
    broker_client: Any,
    planned: PlannedOrder,
) -> None:
    """Persist the incremented seq, then POST one order; log the outcome."""
    state["seq"] = int(state["seq"]) + 1
    client_id = broker.client_order_id(config.commit8, int(state["seq"]))

    payload: dict[str, Any] = {
        "client_order_id": client_id,
        "symbol": planned.symbol,
        "asset_class": ASSET_CLASS,
        "side": planned.side,
        "type": ORDER_TYPE,
        "time_in_force": TIME_IN_FORCE,
    }
    if planned.action == "close":
        payload["position_effect"] = "close"
        payload["qty"] = planned.qty
    else:
        payload["position_effect"] = "open"
        payload["notional"] = planned.notional

    # Persist before sending so a restart can never reuse this client_order_id.
    save_state(config.state_path, state)

    try:
        order, receipt = broker_client.place_order(payload)
    except Exception as exc:
        status = "broker_error"
        if isinstance(exc, broker.BrokerError) and exc.status is not None:
            status = f"http_{exc.status}"
        emit(
            "error",
            symbol=planned.symbol,
            client_order_id=client_id,
            order_id=None,
            status=status,
            notional=planned.notional,
            qty=planned.qty,
            side=planned.side,
            reason=planned.reason,
            error=_safe_error(exc, config.api_key),
        )
        return

    order_id = str((receipt or {}).get("order_id") or (order or {}).get("id") or "")
    order_status = str((order or {}).get("status") or "accepted")
    emit(
        planned.action,
        symbol=planned.symbol,
        client_order_id=client_id,
        order_id=order_id,
        status=order_status,
        notional=planned.notional,
        qty=planned.qty,
        side=planned.side,
        reason=planned.reason,
        replayed=bool(getattr(broker_client, "last_replayed", False)),
    )


def run_cycle(config: BotConfig, state: dict[str, Any], broker_client: Any) -> None:
    """One full cycle: read account/positions, price, signal, rebalance, log."""
    now = time.time()

    if config.dry_run:
        equity = DRY_RUN_EQUITY
        cash = DRY_RUN_EQUITY
        raw_positions: list[dict[str, Any]] = []
    else:
        account = broker_client.get_account()
        equity = float(account.get("equity") or 0.0)
        if not math.isfinite(equity) or equity <= 0.0:
            raise RuntimeError("Account equity unavailable or non-positive")
        cash = _to_float(account.get("cash")) or 0.0
        raw_positions = broker_client.get_positions()

    positions: dict[str, dict[str, Any]] = {}
    for item in raw_positions:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol") or "")
        if symbol not in universe.BY_SYMBOL:
            emit(
                "skip",
                symbol=symbol or None,
                order_id=None,
                status="outside_universe",
                qty=str(item.get("qty")) if item.get("qty") is not None else None,
                notional=str(item.get("market_value")) if item.get("market_value") is not None else None,
            )
            continue
        positions[symbol] = item

    history = market_data.build_history(list(universe.BASES), hours=HISTORY_HOURS)
    last_prices = market_data.fetch_last_prices(list(universe.BASES))

    components = strategy.momentum_components(history)
    if components is None:
        raise RuntimeError("Not enough hourly Kraken closes for momentum scores (need >= 169 per base)")

    peak = max(float(state.get("peak_equity") or 0.0), equity)
    state["peak_equity"] = peak
    brake = risk.drawdown_brake(
        equity=equity,
        peak_equity=peak,
        now=now,
        pause_until=float(state.get("pause_until") or 0.0),
    )
    state["pause_until"] = brake.pause_until if brake.pause_until > now else 0.0

    effective_gross = config.gross_target * brake.gross_multiplier
    if brake.action == "halt" or effective_gross <= 0.0:
        weights: dict[str, float] = {}
    else:
        weights = strategy.target_weights(
            history,
            gross_target=effective_gross,
            max_asset_weight=config.max_asset_weight,
            min_score=config.min_score,
        )
    signals = strategy.select_signals(history, min_score=config.min_score)
    vol = strategy.realized_vol(history, weights)

    last_rebalance = float(state.get("last_rebalance_ts") or 0.0)
    rebalance_due = (now - last_rebalance) >= float(config.rebalance_sec)

    targets: dict[str, float] = {
        instrument.symbol: weights.get(instrument.base, 0.0) * equity
        for instrument in universe.INSTRUMENTS
    }

    closes: list[PlannedOrder] = []
    opens: list[PlannedOrder] = []
    skips: list[dict[str, Any]] = []

    min_change = config.min_order_frac * equity

    for instrument in universe.INSTRUMENTS:
        symbol = instrument.symbol
        base = instrument.base
        item = positions.get(symbol)
        qty = (_to_float(item.get("qty")) or 0.0) if item is not None else 0.0
        current_notional = (
            position_notional(item, last_prices.get(base, 0.0)) if item is not None else 0.0
        )
        target_notional = targets.get(symbol, 0.0)

        has_position = item is not None and abs(qty) > 0.0

        # Stop-loss, sign flip and target-zero closes run every cycle.
        if has_position:
            assert item is not None
            unrealized = position_unrealized(item)
            cost_basis = position_cost_basis(item)
            close_reason = ""
            if risk.stop_loss_triggered(unrealized, cost_basis, config.stop_loss_pct):
                close_reason = "stop_loss"
            elif abs(target_notional) <= 1e-9:
                close_reason = "target_zero"
            elif (qty > 0.0 and target_notional < 0.0) or (qty < 0.0 and target_notional > 0.0):
                close_reason = "sign_flip"

            if close_reason:
                qty_text = risk.floor_qty(abs(qty))
                if float(qty_text) <= 0.0:
                    skips.append({"symbol": symbol, "reason": f"{close_reason}_qty_zero"})
                else:
                    closes.append(
                        PlannedOrder(
                            action="close",
                            symbol=symbol,
                            base=base,
                            side="sell" if qty > 0.0 else "buy",
                            reason=close_reason,
                            qty=qty_text,
                        )
                    )
                continue

        if not rebalance_due:
            continue

        delta = target_notional - current_notional
        if abs(delta) < min_change:
            reason = "no_signal" if abs(target_notional) <= 1e-9 and not has_position else "below_min_order"
            skips.append({"symbol": symbol, "reason": reason, "delta": delta})
            continue

        chunks = risk.order_chunks(delta, equity, config.max_order_frac, config.min_order_frac)
        if not chunks:
            skips.append({"symbol": symbol, "reason": "below_min_order", "delta": delta})
            continue
        for chunk in chunks:
            notional_text = f"{abs(chunk):.2f}"
            if float(notional_text) < 0.01:
                continue
            opens.append(
                PlannedOrder(
                    action="open",
                    symbol=symbol,
                    base=base,
                    side="buy" if chunk > 0.0 else "sell",
                    reason="rebalance",
                    notional=notional_text,
                )
            )

    if rebalance_due:
        emit(
            "rebalance",
            symbol=None,
            client_order_id=None,
            order_id=None,
            status="dry_run" if config.dry_run else "planned",
            equity=equity,
            cash=cash,
            gross_target=config.gross_target,
            effective_gross_target=effective_gross,
            realized_vol=vol,
            brake=brake.to_dict(),
            scores={base: row["score"] for base, row in components.items()},
            signals=signals,
            weights=weights,
            targets=targets,
            planned_closes=[_planned_to_dict(order) for order in closes],
            planned_opens=[_planned_to_dict(order) for order in opens],
            dry_run=config.dry_run,
        )

    if config.dry_run:
        for order in closes:
            emit(
                order.action,
                symbol=order.symbol,
                client_order_id=None,
                order_id=None,
                status="dry_run",
                qty=order.qty,
                side=order.side,
                reason=order.reason,
            )
        for order in opens:
            emit(
                order.action,
                symbol=order.symbol,
                client_order_id=None,
                order_id=None,
                status="dry_run",
                notional=order.notional,
                side=order.side,
                reason=order.reason,
            )
        for skip in skips:
            emit(
                "skip",
                symbol=skip.get("symbol"),
                client_order_id=None,
                order_id=None,
                status=skip.get("reason"),
                delta=skip.get("delta"),
            )
        return

    if rebalance_due:
        state["last_rebalance_ts"] = now

    # Closes first (stop losses, sign flips, target zero), then rebalance opens.
    for order in closes:
        submit_order(config, state, broker_client, order)
    for order in opens:
        submit_order(config, state, broker_client, order)
    if rebalance_due:
        for skip in skips:
            emit(
                "skip",
                symbol=skip.get("symbol"),
                client_order_id=None,
                order_id=None,
                status=skip.get("reason"),
                delta=skip.get("delta"),
            )

    save_state(config.state_path, state)


def main() -> int:
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 1

    if config.dry_run:
        # Read-only: never load or write state, never construct a broker.
        state = fresh_state()
        broker_client = None
    else:
        state = load_state(config.state_path)
        broker_client = broker.Broker(api_key=config.api_key, base_url=config.base_url)

    stop = threading.Event()

    def _handle_signal(signum: int, frame: Any) -> None:
        stop.set()

    try:
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)
    except ValueError:
        pass  # not running in the main thread (tests)

    while not stop.is_set():
        try:
            run_cycle(config, state, broker_client)
        except Exception as exc:
            emit(
                "error",
                symbol=None,
                client_order_id=None,
                order_id=None,
                status="cycle_error",
                error=_safe_error(exc, config.api_key),
            )
        if config.once:
            return 0
        stop.wait(config.poll_interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
