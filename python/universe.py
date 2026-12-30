"""Instrument universe for Meridian Perps Momentum.

Ten Hyperliquid perpetuals listed on predicted.gg, each mapped to the
Kraken spot pair used as the price feed for that base asset.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Instrument:
    symbol: str  # predicted.gg perpetual symbol
    kraken_pair: str  # Kraken spot pair
    base: str  # base asset code (matches the Kraken pair's first leg)


INSTRUMENTS: tuple[Instrument, ...] = (
    Instrument("ADA-PERP.HYPERLIQUID", "ADA/USD", "ADA"),
    Instrument("BTC-PERP.HYPERLIQUID", "BTC/USD", "BTC"),
    Instrument("DOGE-PERP.HYPERLIQUID", "DOGE/USD", "DOGE"),
    Instrument("ETH-PERP.HYPERLIQUID", "ETH/USD", "ETH"),
    Instrument("HYPE-PERP.HYPERLIQUID", "HYPE/USD", "HYPE"),
    Instrument("NEAR-PERP.HYPERLIQUID", "NEAR/USD", "NEAR"),
    Instrument("SOL-PERP.HYPERLIQUID", "SOL/USD", "SOL"),
    Instrument("UNI-PERP.HYPERLIQUID", "UNI/USD", "UNI"),
    Instrument("XRP-PERP.HYPERLIQUID", "XRP/USD", "XRP"),
    Instrument("ZEC-PERP.HYPERLIQUID", "ZEC/USD", "ZEC"),
)

BASES: tuple[str, ...] = tuple(item.base for item in INSTRUMENTS)
SYMBOLS: tuple[str, ...] = tuple(item.symbol for item in INSTRUMENTS)

BY_SYMBOL: dict[str, Instrument] = {item.symbol: item for item in INSTRUMENTS}
BY_BASE: dict[str, Instrument] = {item.base: item for item in INSTRUMENTS}
SYMBOL_BY_BASE: dict[str, str] = {item.base: item.symbol for item in INSTRUMENTS}
BASE_BY_SYMBOL: dict[str, str] = {item.symbol: item.base for item in INSTRUMENTS}


def symbol_for(base: str) -> str:
    """Return the predicted.gg symbol for a base asset, or raise KeyError."""
    return BY_BASE[base.strip().upper()].symbol


def base_for(symbol: str) -> str:
    """Return the base asset for a predicted.gg symbol, or raise KeyError."""
    return BY_SYMBOL[symbol].base


def is_universe_symbol(symbol: str) -> bool:
    return symbol in BY_SYMBOL
