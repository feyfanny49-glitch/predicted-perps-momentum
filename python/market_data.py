"""Kraken public market data client for Meridian Perps Momentum.

Standard library only, no API key, no private endpoints. Every request goes to
https://api.kraken.com/0/public/... with the User-Agent Kraken requires.
"""

from __future__ import annotations

import json
import math
import time
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

KRAKEN_PUBLIC_URL = "https://api.kraken.com/0/public"
USER_AGENT = "predicted-perps-week-01-meridian"
TIMEOUT_SEC = 20
OHLC_INTERVAL_MINUTES = 60

# Attempt schedule: first try immediately, then back off on transport errors or
# Kraken's rate-limit response before giving up with MarketDataError.
_RETRY_DELAYS: tuple[float, ...] = (0.0, 0.75, 2.0)


class MarketDataError(RuntimeError):
    """Raised on any Kraken HTTP, JSON or payload problem."""


def _kraken_get(endpoint: str, params: dict[str, str]) -> dict[str, Any]:
    """GET one public Kraken endpoint and return its ``result`` object."""
    query = urlencode(params, safe="/,")
    url = f"{KRAKEN_PUBLIC_URL}/{endpoint}?{query}"
    last_exc: Exception | None = None

    for attempt, delay in enumerate(_RETRY_DELAYS):
        if delay > 0.0:
            time.sleep(delay)
        request = Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            method="GET",
        )
        try:
            with urlopen(request, timeout=TIMEOUT_SEC) as response:
                raw = response.read()
            document = json.loads(raw.decode("utf-8"))
        except HTTPError as exc:
            last_exc = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < len(_RETRY_DELAYS):
                continue
            raise MarketDataError(f"Kraken {endpoint} request failed: HTTP {exc.code} {exc.reason}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt + 1 < len(_RETRY_DELAYS):
                continue
            raise MarketDataError(f"Kraken {endpoint} request failed: {exc}") from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MarketDataError(f"Kraken {endpoint} returned invalid JSON: {exc}") from exc

        if not isinstance(document, dict):
            raise MarketDataError(f"Kraken {endpoint} returned a non-object JSON document")

        errors = document.get("error")
        if errors:
            message = ", ".join(str(item) for item in errors)
            if "rate limit" in message.lower() and attempt + 1 < len(_RETRY_DELAYS):
                last_exc = MarketDataError(message)
                continue
            raise MarketDataError(f"Kraken {endpoint} returned error: {message}")

        result = document.get("result")
        if not isinstance(result, dict):
            raise MarketDataError(f"Kraken {endpoint} returned no result object")
        return result

    raise MarketDataError(f"Kraken {endpoint} request failed: {last_exc}")


def fetch_hourly_closes(base: str, hours: int = 720) -> list[float]:
    """Return the last ``hours`` hourly closes for ``<base>/USD``, oldest first.

    Kraken's OHLC result is a mapping with the pair key holding a list of
    ``[time, open, high, low, close, vwap, volume, count]`` rows, plus a
    non-list ``last`` entry which is skipped.
    """
    base_code = str(base).strip().upper()
    if not base_code:
        raise MarketDataError("empty base currency")
    pair = f"{base_code}/USD"
    result = _kraken_get(
        "OHLC",
        {
            "assetVersion": "1",
            "interval": str(OHLC_INTERVAL_MINUTES),
            "pair": pair,
        },
    )

    rows: Any = result.get(pair)
    if not isinstance(rows, list):
        # Kraken may answer under a legacy alias (e.g. XXBT/USD); take the first
        # list value and never the non-list "last" entry.
        for candidate in result.values():
            if isinstance(candidate, list):
                rows = candidate
                break
    if not isinstance(rows, list):
        raise MarketDataError(f"Kraken OHLC returned no rows for {pair}")

    parsed: list[tuple[int, float]] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 5:
            continue
        try:
            timestamp = int(row[0])
            close = float(row[4])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(close) or close <= 0.0:
            continue
        parsed.append((timestamp, close))

    parsed.sort(key=lambda item: item[0])
    closes = [close for _, close in parsed]
    if hours is not None and hours >= 0:
        closes = closes[-int(hours):] if int(hours) > 0 else []
    if not closes:
        raise MarketDataError(f"Kraken OHLC returned no usable closes for {pair}")
    return closes


def fetch_last_prices(bases: Iterable[str]) -> dict[str, float]:
    """Return ``{base: last_price}`` for every base in one Kraken Ticker request."""
    clean: list[str] = []
    for raw in bases:
        base = str(raw).strip().upper()
        if base and base not in clean:
            clean.append(base)
    if not clean:
        return {}

    pairs = ",".join(f"{base}/USD" for base in clean)
    result = _kraken_get("Ticker", {"assetVersion": "1", "pair": pairs})

    prices: dict[str, float] = {}
    for base in clean:
        ticker = result.get(f"{base}/USD")
        if not isinstance(ticker, dict):
            continue
        try:
            last = float(ticker["c"][0])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if math.isfinite(last) and last > 0.0:
            prices[base] = last

    if not prices:
        raise MarketDataError("Kraken Ticker returned no usable prices")
    return prices


def build_history(bases: Iterable[str], hours: int = 720) -> dict[str, list[float]]:
    """Return ``{base: [hourly closes]}`` for every requested base."""
    history: dict[str, list[float]] = {}
    for raw in bases:
        base = str(raw).strip().upper()
        if not base:
            continue
        history[base] = fetch_hourly_closes(base, hours=hours)
    return history
