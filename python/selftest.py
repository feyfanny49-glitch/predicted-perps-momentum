"""Offline unit tests for Meridian Perps Momentum (no network, no external data).

Run from the repo root:
    python3 python/selftest.py

Optional live Kraken smoke test (skipped unless MERIDIAN_LIVE_TESTS=1):
    MERIDIAN_LIVE_TESTS=1 python3 python/selftest.py
"""

from __future__ import annotations

from contextlib import redirect_stdout
import inspect
import io
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from urllib.error import HTTPError

PYTHON_DIR = Path(__file__).resolve().parent
if str(PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PYTHON_DIR))

import backtest  # noqa: E402
import broker  # noqa: E402
import main as bot_main  # noqa: E402
import market_data  # noqa: E402
import risk  # noqa: E402
import strategy  # noqa: E402
import universe  # noqa: E402


def monotonic_history(length: int = 720, bases: list[str] | None = None) -> dict[str, list[float]]:
    """Deterministic positive prices whose growth increases with the base index."""
    chosen = list(universe.BASES if bases is None else bases)
    history: dict[str, list[float]] = {}
    for idx, base in enumerate(chosen):
        growth = 1.001 + 0.0001 * idx
        history[base] = [100.0 * (growth ** t) for t in range(length)]
    return history


class FakeResponse:
    def __init__(self, status: int, body, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._body

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class RecordingBroker:
    """Fake predicted.gg client for live-cycle tests; never touches the network."""

    def __init__(self, account=None, positions=None) -> None:
        self.account = account or {
            "equity": 100000.0,
            "cash": 100000.0,
            "buying_power": 200000.0,
            "currency": "USD",
        }
        self.positions = list(positions or [])
        self.orders: list[dict] = []
        self.last_replayed = False
        self.error: Exception | None = None

    def get_account(self):
        return self.account

    def get_positions(self):
        return self.positions

    def place_order(self, payload):
        if self.error is not None:
            raise self.error
        self.orders.append(payload)
        index = len(self.orders)
        return {"id": f"ord_{index}", "status": "accepted"}, {"order_id": f"ord_{index}"}


class UniverseTests(unittest.TestCase):
    def test_ten_instruments_and_mapping(self):
        self.assertEqual(len(universe.INSTRUMENTS), 10)
        self.assertEqual(len(set(universe.SYMBOLS)), 10)
        self.assertEqual(len(set(universe.BASES)), 10)
        for instrument in universe.INSTRUMENTS:
            self.assertEqual(instrument.symbol, f"{instrument.base}-PERP.HYPERLIQUID")
            self.assertEqual(instrument.kraken_pair, f"{instrument.base}/USD")
        self.assertEqual(
            sorted(universe.BASES),
            ["ADA", "BTC", "DOGE", "ETH", "HYPE", "NEAR", "SOL", "UNI", "XRP", "ZEC"],
        )

    def test_symbol_base_lookup(self):
        self.assertEqual(universe.symbol_for("btc"), "BTC-PERP.HYPERLIQUID")
        self.assertEqual(universe.base_for("BTC-PERP.HYPERLIQUID"), "BTC")
        self.assertTrue(universe.is_universe_symbol("ETH-PERP.HYPERLIQUID"))
        self.assertFalse(universe.is_universe_symbol("BTC-USD"))


class StrategyTests(unittest.TestCase):
    def test_momentum_envelope_and_none(self):
        closes = [1.0] * 168 + [2.0]
        self.assertEqual(len(closes), 169)
        self.assertIsNone(strategy.momentum_components({"A": closes[:168]}))
        self.assertIsNone(strategy.momentum_scores({"A": closes[:168]}))
        self.assertEqual(strategy.select_signals({"A": closes[:168]}), {})
        self.assertEqual(strategy.target_weights({"A": closes[:168]}), {})
        self.assertIsNotNone(strategy.momentum_components({"A": closes}))

    def test_score_blend_matches_hand_computed_z(self):
        history = {
            "A": [1.0] * 168 + [2.0],  # r = +1.0
            "B": [1.0] * 168 + [1.1],  # r = +0.1
            "C": [1.0] * 168 + [0.5],  # r = -0.5
        }
        components = strategy.momentum_components(history)
        self.assertIsNotNone(components)
        sd = math.sqrt(0.38)  # population stdev of [1.0, 0.1, -0.5]
        expected = {"A": 0.8 / sd, "B": -0.1 / sd, "C": -0.7 / sd}
        raw = {"A": 1.0, "B": 0.1, "C": -0.5}
        for base, exp_score in expected.items():
            row = components[base]
            self.assertAlmostEqual(row["r24"], raw[base], places=12)
            self.assertAlmostEqual(row["r72"], raw[base], places=12)
            self.assertAlmostEqual(row["r168"], raw[base], places=12)
            self.assertAlmostEqual(row["score"], exp_score, places=10)
            self.assertAlmostEqual(
                row["score"],
                0.25 * row["z24"] + 0.35 * row["z72"] + 0.40 * row["z168"],
                places=12,
            )
        scores = strategy.momentum_scores(history)
        self.assertAlmostEqual(scores["A"], expected["A"], places=10)
        self.assertAlmostEqual(scores["B"], expected["B"], places=10)
        self.assertAlmostEqual(scores["C"], expected["C"], places=10)

    def test_zero_spread_horizon_contributes_zero(self):
        history = {base: [100.0] * 169 for base in universe.BASES}
        components = strategy.momentum_components(history)
        self.assertTrue(all(row["score"] == 0.0 for row in components.values()))
        self.assertTrue(all(row["z168"] == 0.0 for row in components.values()))
        self.assertEqual(strategy.select_signals(history), {})
        self.assertEqual(strategy.target_weights(history), {})

    def test_select_signals_trend_filter(self):
        history = monotonic_history(200)
        # BTC: strong recent bounce (+20% over 24h and 72h) but still down 40% on 168h.
        btc = [200.0] * 31
        for j in range(31, 127):
            frac = (j - 31) / (126 - 31)
            btc.append(200.0 - 100.0 * frac)
        btc.extend([100.0] * 48)
        for j in range(175, 200):
            frac = (j - 175) / (199 - 175)
            btc.append(100.0 + 20.0 * frac)
        self.assertEqual(len(btc), 200)
        history["BTC"] = btc

        components = strategy.momentum_components(history)
        self.assertGreater(components["BTC"]["score"], 0.25)
        self.assertLess(components["BTC"]["r168"], 0.0)
        selected = strategy.select_signals(history, min_score=0.25)
        self.assertNotIn("BTC", selected)
        for base, score in selected.items():
            self.assertEqual(math.copysign(1, score), math.copysign(1, components[base]["r168"]))

    def test_select_signals_min_score_default_and_floor(self):
        self.assertEqual(strategy.MIN_SCORE, 0.25)
        params = inspect.signature(strategy.select_signals).parameters
        self.assertEqual(params["min_score"].default, 0.25)
        params_tw = inspect.signature(strategy.target_weights).parameters
        self.assertEqual(params_tw["min_score"].default, 0.25)

        history = monotonic_history(720)
        selected = strategy.select_signals(history)
        self.assertTrue(selected)
        components = strategy.momentum_components(history)
        for base, score in selected.items():
            self.assertGreaterEqual(abs(score), 0.25)
            self.assertEqual(math.copysign(1, score), math.copysign(1, components[base]["r168"]))
        self.assertEqual(strategy.select_signals(history, min_score=99.0), {})

        small = {
            "A": [1.0] * 168 + [2.0],
            "B": [1.0] * 168 + [1.1],
            "C": [1.0] * 168 + [0.5],
        }
        self.assertLess(abs(strategy.momentum_scores(small)["B"]), 0.25)
        self.assertEqual(set(strategy.select_signals(small)), {"A", "C"})
        self.assertEqual(set(strategy.select_signals(small, min_score=1.2)), {"A"})

    def test_weights_normalisation_and_cap(self):
        equal_scores = {f"B{i}": 1.0 for i in range(11)}
        weights = strategy.weights_from_scores(equal_scores, gross_target=2.0, max_asset_weight=0.25)
        self.assertAlmostEqual(sum(abs(w) for w in weights.values()), 2.0, places=10)
        self.assertTrue(all(abs(w) <= 0.25 + 1e-12 for w in weights.values()))
        self.assertTrue(all(abs(w - 2.0 / 11.0) < 1e-12 for w in weights.values()))

        skewed = {"BIG": 100.0, **{f"S{i}": 1.0 for i in range(10)}}
        weights = strategy.weights_from_scores(skewed, gross_target=2.0, max_asset_weight=0.25)
        self.assertAlmostEqual(weights["BIG"], 0.25, places=12)
        self.assertAlmostEqual(sum(abs(w) for w in weights.values()), 2.0, places=10)
        self.assertTrue(all(abs(w) <= 0.25 + 1e-12 for w in weights.values()))
        for i in range(10):
            self.assertAlmostEqual(weights[f"S{i}"], 1.75 / 10.0, places=12)

    def test_weights_all_capped_respects_gross(self):
        weights = strategy.weights_from_scores({"A": 1.0, "B": -1.0}, gross_target=2.0, max_asset_weight=0.25)
        self.assertEqual(weights, {"A": 0.25, "B": -0.25})
        self.assertLessEqual(sum(abs(w) for w in weights.values()), 2.0)
        mixed = strategy.weights_from_scores({"A": 5.0, "B": -5.0, "C": 1.0}, 2.0, 0.25)
        self.assertTrue(all(abs(w) <= 0.25 + 1e-12 for w in mixed.values()))
        self.assertLessEqual(sum(abs(w) for w in mixed.values()), 2.0 + 1e-12)
        self.assertGreater(mixed["A"], 0.0)
        self.assertLess(mixed["B"], 0.0)
        self.assertGreater(mixed["C"], 0.0)

    def test_target_weights_from_history(self):
        history = monotonic_history(720)
        weights = strategy.target_weights(history, gross_target=2.0, max_asset_weight=0.25)
        self.assertTrue(weights)
        self.assertLessEqual(sum(abs(w) for w in weights.values()), 2.0 + 1e-9)
        self.assertTrue(all(abs(w) <= 0.25 + 1e-12 for w in weights.values()))
        components = strategy.momentum_components(history)
        for base, weight in weights.items():
            self.assertEqual(math.copysign(1, weight), math.copysign(1, components[base]["r168"]))

    def test_empty_signals_returns_empty(self):
        self.assertEqual(strategy.weights_from_scores({}), {})
        self.assertEqual(strategy.target_weights({}), {})
        self.assertEqual(strategy.target_weights({"A": [1.0] * 169}), {})

    def test_realized_vol(self):
        self.assertEqual(
            strategy.realized_vol({"A": [100.0, 110.0, 121.0]}, {"A": 1.0}, lookback_hours=2),
            0.0,
        )
        vol = strategy.realized_vol({"A": [100.0, 110.0, 99.0]}, {"A": 1.0}, lookback_hours=2)
        self.assertAlmostEqual(vol, math.sqrt(0.02), places=12)
        vol_two = strategy.realized_vol(
            {"A": [100.0, 110.0, 99.0], "B": [100.0, 90.0, 99.0]},
            {"A": 0.5, "B": 0.5},
            lookback_hours=2,
        )
        self.assertAlmostEqual(vol_two, 0.0, places=12)
        self.assertEqual(strategy.realized_vol({}, {}, lookback_hours=168), 0.0)
        self.assertEqual(strategy.realized_vol({"A": [100.0, 110.0, 99.0]}, {}, lookback_hours=2), 0.0)


class RiskTests(unittest.TestCase):
    def test_stop_loss_threshold(self):
        self.assertTrue(risk.stop_loss_triggered(-80.0, 1000.0, 0.08))
        self.assertTrue(risk.stop_loss_triggered(-90.0, 1000.0, 0.08))
        self.assertFalse(risk.stop_loss_triggered(-79.99, 1000.0, 0.08))
        self.assertFalse(risk.stop_loss_triggered(0.0, 1000.0, 0.08))
        self.assertFalse(risk.stop_loss_triggered(-100.0, 0.0, 0.08))
        self.assertTrue(risk.stop_loss_triggered(-80.0, -1000.0, 0.08))

    def test_drawdown_brake_thresholds(self):
        now = 1_000_000.0
        decision = risk.drawdown_brake(100.0, 100.0, now)
        self.assertEqual((decision.action, decision.gross_multiplier, decision.reason), ("normal", 1.0, "normal"))
        self.assertEqual(decision.peak_equity, 100.0)
        self.assertEqual(decision.pause_until, 0.0)

        decision = risk.drawdown_brake(90.0, 100.0, now)
        self.assertEqual((decision.action, decision.gross_multiplier), ("halve", 0.5))
        decision = risk.drawdown_brake(89.99, 100.0, now)
        self.assertEqual((decision.action, decision.gross_multiplier), ("halve", 0.5))
        decision = risk.drawdown_brake(85.0, 100.0, now)
        self.assertEqual((decision.action, decision.gross_multiplier), ("halt", 0.0))
        self.assertAlmostEqual(decision.pause_until, now + 12 * 3600)
        decision = risk.drawdown_brake(84.0, 100.0, now)
        self.assertEqual((decision.action, decision.gross_multiplier), ("halt", 0.0))
        self.assertAlmostEqual(decision.pause_until, now + 12 * 3600)

        decision = risk.drawdown_brake(110.0, 100.0, now)
        self.assertEqual((decision.action, decision.peak_equity), ("normal", 110.0))

    def test_drawdown_brake_pause(self):
        now = 1_000_000.0
        decision = risk.drawdown_brake(100.0, 100.0, now, pause_until=now + 100.0)
        self.assertEqual((decision.action, decision.gross_multiplier), ("halt", 0.0))
        self.assertEqual(decision.reason, "paused")
        self.assertEqual(decision.pause_until, now + 100.0)
        decision = risk.drawdown_brake(100.0, 100.0, now, pause_until=now - 1.0)
        self.assertEqual((decision.action, decision.pause_until), ("normal", 0.0))

    def test_order_chunks_per_order_cap(self):
        equity = 100000.0
        self.assertEqual(risk.order_chunks(25000.0, equity), [20000.0, 5000.0])
        self.assertEqual(risk.order_chunks(-25000.0, equity), [-20000.0, -5000.0])
        self.assertEqual(risk.order_chunks(100000.0, equity), [20000.0] * 5)
        self.assertEqual(risk.order_chunks(500.0, equity), [])
        self.assertEqual(risk.order_chunks(-15000.0, equity), [-15000.0])
        self.assertEqual(risk.order_chunks(20500.0, equity), [20000.0])
        self.assertEqual(risk.order_chunks(20000.0, equity), [20000.0])
        self.assertEqual(risk.order_chunks(1000.0, equity), [1000.0])
        self.assertEqual(risk.order_chunks(999.99, equity), [])
        self.assertEqual(risk.order_chunks(1000.0001, equity), [1000.0001])
        # MAX_ORDER_FRAC above the venue's 25% hard rule is clamped.
        self.assertEqual(risk.order_chunks(30000.0, equity, max_order_frac=0.5), [25000.0, 5000.0])
        self.assertEqual(risk.order_chunks(100.0, 0.0), [])
        for chunk in risk.order_chunks(99000.0, equity):
            self.assertLessEqual(abs(chunk), 0.20 * equity + 1e-9)

    def test_floor_qty_and_qty_for_notional(self):
        self.assertEqual(risk.floor_qty(1.234567899), "1.23456789")
        self.assertEqual(risk.floor_qty(2.999999999), "2.99999999")
        self.assertEqual(risk.floor_qty(0.000000019), "0.00000001")
        self.assertEqual(risk.floor_qty(0.000000001), "0.00000000")
        self.assertEqual(risk.floor_qty(-1.0), "0.00000000")
        self.assertEqual(risk.floor_qty(0.0), "0.00000000")
        self.assertEqual(len(risk.floor_qty(1.5).split(".")[1]), 8)
        self.assertEqual(risk.qty_for_notional(1000.0, 3.0), "333.33333333")
        self.assertEqual(risk.qty_for_notional(1000.0, 0.0), "0.00000000")


class BrokerTests(unittest.TestCase):
    def test_client_order_id_format(self):
        self.assertEqual(broker.client_order_id("deadbeef", 1), "mf1.deadbeef.1")
        self.assertEqual(broker.client_order_id("0123abcd", 0), "mf1.0123abcd.0")
        for bad in ("DEADBEEF", "deadbee", "deadbeef0", "zzzzzzzz", ""):
            with self.assertRaises(ValueError):
                broker.client_order_id(bad, 1)
        with self.assertRaises(ValueError):
            broker.client_order_id("deadbeef", -1)
        with self.assertRaises(ValueError):
            broker.client_order_id("deadbeef", 1.5)

    def test_resolve_api_url(self):
        with mock.patch.dict(os.environ, {"PREDICTED_API_URL": "https://a.example", "CT_API_URL": "https://b.example"}, clear=True):
            self.assertEqual(broker.resolve_api_url(), "https://a.example")
        with mock.patch.dict(os.environ, {"CT_API_URL": "https://b.example"}, clear=True):
            self.assertEqual(broker.resolve_api_url(), "https://b.example")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(broker.resolve_api_url(), "https://api.predicted.gg")

    def test_get_account_request_and_headers(self):
        captured = {}

        def fake_urlopen(request, timeout=None):
            captured["url"] = request.full_url
            captured["method"] = request.get_method()
            captured["headers"] = {k.lower(): v for k, v in request.header_items()}
            captured["timeout"] = timeout
            return FakeResponse(
                200,
                '{"equity": 1000, "cash": 500, "buying_power": 2000, "currency": "USD"}',
            )

        client = broker.Broker("unit-test-key", base_url="https://example.invalid")
        with mock.patch.object(broker, "urlopen", side_effect=fake_urlopen):
            account = client.get_account()
        self.assertEqual(account["equity"], 1000)
        self.assertEqual(captured["url"], "https://example.invalid/v1/account")
        self.assertEqual(captured["method"], "GET")
        self.assertEqual(captured["headers"]["authorization"], "Bearer unit-test-key")
        self.assertEqual(captured["headers"]["accept"], "application/json")
        self.assertEqual(captured["headers"]["user-agent"], broker.USER_AGENT)
        self.assertNotIn("content-type", captured["headers"])
        self.assertEqual(captured["timeout"], broker.TIMEOUT_SEC)

    def test_get_positions_and_orders(self):
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append(request.full_url)
            if request.full_url.endswith("/v1/positions"):
                return FakeResponse(200, '{"items": [{"symbol": "BTC-PERP.HYPERLIQUID", "qty": "-0.5"}]}')
            return FakeResponse(200, '{"items": [{"id": "ord_1"}]}')

        client = broker.Broker("unit-test-key", base_url="https://example.invalid")
        with mock.patch.object(broker, "urlopen", side_effect=fake_urlopen):
            positions = client.get_positions()
            orders = client.get_orders(status="all", limit=5)
        self.assertEqual(positions[0]["symbol"], "BTC-PERP.HYPERLIQUID")
        self.assertEqual(orders, [{"id": "ord_1"}])
        self.assertEqual(calls[1], "https://example.invalid/v1/orders?status=all&limit=5")

    def test_place_order_202_and_replay(self):
        captured = {}

        def fake_urlopen(request, timeout=None):
            captured["url"] = request.full_url
            captured["method"] = request.get_method()
            captured["headers"] = {k.lower(): v for k, v in request.header_items()}
            captured["body"] = json.loads(request.data.decode("utf-8"))
            return FakeResponse(
                202,
                '{"order": {"id": "ord_1", "status": "accepted"}, "receipt": {"order_id": "ord_1"}}',
                headers={"Idempotent-Replayed": "true"},
            )

        client = broker.Broker("unit-test-key", base_url="https://example.invalid")
        with mock.patch.object(broker, "urlopen", side_effect=fake_urlopen):
            order, receipt = client.place_order({"symbol": "BTC-PERP.HYPERLIQUID"})
        self.assertEqual(order["id"], "ord_1")
        self.assertEqual(receipt["order_id"], "ord_1")
        self.assertTrue(client.last_replayed)
        self.assertEqual(captured["url"], "https://example.invalid/v1/orders")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["headers"]["content-type"], "application/json")
        self.assertEqual(captured["body"], {"symbol": "BTC-PERP.HYPERLIQUID"})

        def fake_ok(request, timeout=None):
            return FakeResponse(202, '{"order": {"id": "ord_2", "status": "filled"}, "receipt": {"order_id": "ord_2"}}')

        with mock.patch.object(broker, "urlopen", side_effect=fake_ok):
            order2, receipt2 = client.place_order({"symbol": "BTC-PERP.HYPERLIQUID"})
        self.assertFalse(client.last_replayed)
        self.assertEqual(order2["status"], "filled")
        self.assertEqual(receipt2["order_id"], "ord_2")

    def test_place_order_http_errors(self):
        for code in (409, 422, 429, 503):
            def raise_http(request, timeout=None, code=code):
                raise HTTPError(
                    request.full_url,
                    code,
                    "Rejected",
                    {},
                    io.BytesIO(b'{"detail": "order rejected"}'),
                )

            client = broker.Broker("unit-test-key", base_url="https://example.invalid")
            with mock.patch.object(broker, "urlopen", side_effect=raise_http):
                with self.assertRaises(broker.BrokerError) as ctx:
                    client.place_order({"symbol": "BTC-PERP.HYPERLIQUID"})
            self.assertEqual(ctx.exception.status, code)
            self.assertIn("order rejected", ctx.exception.body)
            self.assertIn("order rejected", str(ctx.exception))
            self.assertNotIn("unit-test-key", str(ctx.exception))

    def test_error_never_contains_api_key(self):
        def fake_http(request, timeout=None):
            raise HTTPError(request.full_url, 503, "Unavailable", {}, io.BytesIO(b'{"message": "busy"}'))

        client = broker.Broker("super-secret-key", base_url="https://example.invalid")
        with mock.patch.object(broker, "urlopen", side_effect=fake_http):
            with self.assertRaises(broker.BrokerError) as ctx:
                client.get_account()
        self.assertEqual(ctx.exception.status, 503)
        self.assertNotIn("super-secret-key", str(ctx.exception))


class MarketDataTests(unittest.TestCase):
    def test_fetch_hourly_closes_parses_and_skips_last(self):
        captured = {}
        rows = [
            [1700000000, "1", "2", "0.5", "10.0", "1", "1", 1],
            [1700003600, "1", "2", "0.5", "11.0", "1", "1", 1],
            [1700007200, "1", "2", "0.5", "12.0", "1", "1", 1],
        ]
        doc = {"error": [], "result": {"BTC/USD": rows, "last": 1700007200}}

        def fake_urlopen(request, timeout=None):
            captured["url"] = request.full_url
            captured["headers"] = {k.lower(): v for k, v in request.header_items()}
            captured["timeout"] = timeout
            return FakeResponse(200, json.dumps(doc))

        with mock.patch.object(market_data, "urlopen", side_effect=fake_urlopen):
            closes = market_data.fetch_hourly_closes("BTC", hours=2)
        self.assertEqual(closes, [11.0, 12.0])
        self.assertIn("assetVersion=1", captured["url"])
        self.assertIn("interval=60", captured["url"])
        self.assertIn("pair=BTC/USD", captured["url"])
        self.assertEqual(captured["headers"]["user-agent"], "predicted-perps-week-01-meridian")
        self.assertEqual(captured["headers"]["accept"], "application/json")
        self.assertEqual(captured["timeout"], 20)

    def test_fetch_hourly_closes_sorts_oldest_first(self):
        rows = [
            [1700007200, "1", "2", "0.5", "12.0", "1", "1", 1],
            [1700000000, "1", "2", "0.5", "10.0", "1", "1", 1],
        ]
        doc = {"error": [], "result": {"BTC/USD": rows, "last": 1700007200}}
        with mock.patch.object(market_data, "urlopen", return_value=FakeResponse(200, json.dumps(doc))):
            closes = market_data.fetch_hourly_closes("BTC", hours=10)
        self.assertEqual(closes, [10.0, 12.0])

    def test_fetch_last_prices_batches_pairs(self):
        captured = {}
        doc = {
            "error": [],
            "result": {"BTC/USD": {"c": ["45000.5", "1"]}, "ETH/USD": {"c": ["3000.0", "1"]}},
        }

        def fake_urlopen(request, timeout=None):
            captured["url"] = request.full_url
            return FakeResponse(200, json.dumps(doc))

        with mock.patch.object(market_data, "urlopen", side_effect=fake_urlopen):
            prices = market_data.fetch_last_prices(["BTC", "ETH"])
        self.assertEqual(prices, {"BTC": 45000.5, "ETH": 3000.0})
        self.assertEqual(captured["url"].count("pair="), 1)
        self.assertIn("BTC/USD", captured["url"])
        self.assertIn("ETH/USD", captured["url"])

    def test_market_data_errors(self):
        with mock.patch.object(
            market_data,
            "urlopen",
            return_value=FakeResponse(200, '{"error": ["EAPI:Invalid key"], "result": {}}'),
        ):
            with self.assertRaises(market_data.MarketDataError):
                market_data.fetch_hourly_closes("BTC", hours=1)

        def raise_http(request, timeout=None):
            raise HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(b"bad"))

        with mock.patch.object(market_data, "urlopen", side_effect=raise_http):
            with self.assertRaises(market_data.MarketDataError):
                market_data.fetch_hourly_closes("BTC", hours=1)

        with mock.patch.object(market_data, "urlopen", return_value=FakeResponse(200, "not-json")):
            with self.assertRaises(market_data.MarketDataError):
                market_data.fetch_hourly_closes("BTC", hours=1)

        with mock.patch.object(
            market_data,
            "urlopen",
            return_value=FakeResponse(200, '{"error": [], "result": {"BTC/USD": [], "last": 1}}'),
        ):
            with self.assertRaises(market_data.MarketDataError):
                market_data.fetch_hourly_closes("BTC", hours=1)

        with mock.patch.object(
            market_data,
            "urlopen",
            return_value=FakeResponse(200, '{"error": [], "result": {}}'),
        ):
            with self.assertRaises(market_data.MarketDataError):
                market_data.fetch_last_prices(["BTC"])


class MainTests(unittest.TestCase):
    def _patch_market(self, history):
        prices = {base: closes[-1] for base, closes in history.items()}
        return (
            mock.patch.object(market_data, "build_history", return_value=history),
            mock.patch.object(market_data, "fetch_last_prices", return_value=prices),
        )

    def _run_dry(self, tmp_path: Path):
        history = monotonic_history(720)
        patch_history, patch_prices = self._patch_market(history)
        env = {
            "DRY_RUN": "1",
            "ONCE": "1",
            "HOME": str(tmp_path),
            "STATE_PATH": str(tmp_path / "state.json"),
        }
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), patch_history, patch_prices, \
                mock.patch.object(bot_main.signal, "signal"), \
                mock.patch.object(broker, "Broker", side_effect=AssertionError("Broker must not be built")):
            with redirect_stdout(out):
                rc = bot_main.main()
        return rc, out.getvalue()

    def test_load_config_dry_run_no_env(self):
        with mock.patch.dict(os.environ, {"DRY_RUN": "1", "ONCE": "1"}, clear=True):
            config = bot_main.load_config()
        self.assertTrue(config.dry_run)
        self.assertTrue(config.once)
        self.assertEqual(config.api_key, "")
        self.assertEqual(config.base_url, "https://api.predicted.gg")
        self.assertEqual(config.poll_interval, 60)
        self.assertEqual(config.rebalance_sec, 900)
        self.assertEqual(config.gross_target, 2.0)
        self.assertEqual(config.max_asset_weight, 0.25)
        self.assertEqual(config.min_score, 0.25)
        self.assertEqual(config.max_order_frac, 0.20)
        self.assertEqual(config.min_order_frac, 0.01)
        self.assertEqual(config.stop_loss_pct, 0.08)
        self.assertEqual(config.state_path, Path.home() / ".predicted" / "meridian_state.json")

    def test_load_config_live_requires_key_and_commit(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(bot_main.ConfigError):
                bot_main.load_config()
        with mock.patch.dict(os.environ, {"CT_API_KEY": "k"}, clear=True):
            with self.assertRaises(bot_main.ConfigError):
                bot_main.load_config()
        with mock.patch.dict(os.environ, {"CT_API_KEY": "k", "RACE_COMMIT8": "DEADBEEF"}, clear=True):
            with self.assertRaises(bot_main.ConfigError):
                bot_main.load_config()
        with mock.patch.dict(os.environ, {"CT_API_KEY": "k", "RACE_COMMIT8": "deadbee"}, clear=True):
            with self.assertRaises(bot_main.ConfigError):
                bot_main.load_config()
        with mock.patch.dict(os.environ, {"CT_API_KEY": "k", "RACE_COMMIT8": "deadbeef"}, clear=True):
            config = bot_main.load_config()
        self.assertEqual(config.commit8, "deadbeef")
        self.assertFalse(config.dry_run)

    def test_load_config_clamps_and_caps(self):
        env = {
            "DRY_RUN": "1",
            "HOME": "/tmp/meridian-home",
            "STATE_PATH": "~/state.json",
            "POLL_INTERVAL_SEC": "1",
            "REBALANCE_SEC": "5",
            "MAX_ORDER_FRAC": "0.9",
            "GROSS_TARGET": "1.5",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            config = bot_main.load_config()
        self.assertEqual(config.poll_interval, 15)
        self.assertEqual(config.rebalance_sec, 60)
        self.assertEqual(config.max_order_frac, 0.25)
        self.assertEqual(config.gross_target, 1.5)
        self.assertEqual(config.state_path, Path("/tmp/meridian-home/state.json"))

    def test_state_roundtrip_atomic(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "meridian_state.json"
            state = {"seq": 123, "peak_equity": 100000.0, "pause_until": 0.0, "last_rebalance_ts": 42.0}
            bot_main.save_state(path, state)
            loaded = bot_main.load_state(path)
            self.assertEqual(loaded, state)
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
            self.assertEqual([p.name for p in path.parent.iterdir()], ["meridian_state.json"])
            fresh = bot_main.load_state(Path(tmp) / "missing.json")
            self.assertGreater(fresh["seq"], 1700000000)
            self.assertEqual(fresh["peak_equity"], 0.0)

    def test_dry_run_once_mocked_broker_never_constructed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rc, output = self._run_dry(tmp_path)
            self.assertEqual(rc, 0)
            lines = [json.loads(line) for line in output.splitlines() if line.strip()]
            self.assertTrue(lines)
            for record in lines:
                for key in ("ts", "action", "symbol", "client_order_id", "order_id", "status"):
                    self.assertIn(key, record)
            rebalance = [record for record in lines if record["action"] == "rebalance"]
            self.assertEqual(len(rebalance), 1)
            self.assertEqual(rebalance[0]["status"], "dry_run")
            self.assertTrue(rebalance[0]["dry_run"])
            self.assertTrue(rebalance[0]["planned_opens"])
            self.assertEqual(rebalance[0]["brake"]["action"], "normal")
            self.assertFalse(any(record["action"] == "error" for record in lines))
            self.assertFalse((tmp_path / "state.json").exists())
            self.assertFalse((tmp_path / ".predicted").exists())

    def test_dry_run_cli_subprocess_with_stub_market_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            for name in ("main.py", "universe.py", "strategy.py", "risk.py", "broker.py"):
                shutil.copyfile(PYTHON_DIR / name, tmp_path / name)
            stub = (
                '"""Offline stub market_data for the DRY_RUN selftest."""\n'
                'BASES = ["ADA", "BTC", "DOGE", "ETH", "HYPE", "NEAR", "SOL", "UNI", "XRP", "ZEC"]\n'
                "\n"
                "def _closes(base):\n"
                "    idx = BASES.index(base)\n"
                "    growth = 1.001 + 0.0001 * idx\n"
                "    return [100.0 * (growth ** t) for t in range(720)]\n"
                "\n"
                "def build_history(bases, hours=720):\n"
                "    return {b: _closes(b)[-int(hours):] for b in bases}\n"
                "\n"
                "def fetch_last_prices(bases):\n"
                "    return {b: _closes(b)[-1] for b in bases}\n"
            )
            (tmp_path / "market_data.py").write_text(stub, encoding="utf-8")
            env = {
                "DRY_RUN": "1",
                "ONCE": "1",
                "HOME": str(tmp_path),
                "PATH": os.environ.get("PATH", ""),
            }
            proc = subprocess.run(
                [sys.executable, str(tmp_path / "main.py")],
                cwd=str(tmp_path),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
            self.assertTrue(any(r["action"] == "rebalance" and r["status"] == "dry_run" for r in lines))
            self.assertFalse(any(r["action"] == "error" for r in lines))
            self.assertFalse((tmp_path / ".predicted").exists())
            self.assertFalse((tmp_path / "state.json").exists())

    def test_live_cycle_stop_loss_close_and_order_tagging(self):
        history = monotonic_history(720)
        patch_history, patch_prices = self._patch_market(history)
        positions = [
            {
                "symbol": "BTC-PERP.HYPERLIQUID",
                "asset_class": "crypto",
                "qty": "1.0",
                "avg_cost": "100.0",
                "cost_basis": "100.0",
                "market_value": "80.0",
                "mark_price": "80.0",
                "unrealized_pnl": "-20.0",
                "weight": 0.01,
            },
            {
                "symbol": "PEPE-USD",
                "asset_class": "crypto",
                "qty": "100",
                "avg_cost": "0.1",
                "cost_basis": "10.0",
                "market_value": "10.0",
                "mark_price": "0.1",
                "unrealized_pnl": "0.0",
                "weight": 0.0,
            },
        ]
        fake = RecordingBroker(positions=positions)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = {
                "CT_API_KEY": "unit-test-key",
                "RACE_COMMIT8": "deadbeef",
                "STATE_PATH": str(tmp_path / "meridian_state.json"),
                "HOME": str(tmp_path),
            }
            out = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), patch_history, patch_prices:
                config = bot_main.load_config()
                state = bot_main.fresh_state()
                state["seq"] = 100
                state["peak_equity"] = 100000.0
                state["last_rebalance_ts"] = 0.0
                with redirect_stdout(out):
                    bot_main.run_cycle(config, state, fake)
            self.assertTrue(fake.orders)
            close_order = fake.orders[0]
            self.assertEqual(close_order["symbol"], "BTC-PERP.HYPERLIQUID")
            self.assertEqual(close_order["position_effect"], "close")
            self.assertEqual(close_order["side"], "sell")
            self.assertEqual(close_order["qty"], "1.00000000")
            self.assertNotIn("notional", close_order)
            self.assertEqual(close_order["client_order_id"], "mf1.deadbeef.101")
            for payload in fake.orders[1:]:
                self.assertEqual(payload["position_effect"], "open")
                self.assertEqual(payload["asset_class"], "crypto")
                self.assertEqual(payload["type"], "market")
                self.assertEqual(payload["time_in_force"], "gtc")
                self.assertIn(payload["symbol"], universe.SYMBOLS)
                self.assertIn(payload["side"], ("buy", "sell"))
                self.assertLessEqual(float(payload["notional"]), 0.20 * 100000.0 + 1e-9)
                self.assertEqual(len(payload["notional"].split(".")[1]), 2)
            ids = [payload["client_order_id"] for payload in fake.orders]
            self.assertEqual(len(ids), len(set(ids)))
            self.assertEqual(state["seq"], 100 + len(fake.orders))
            saved = bot_main.load_state(tmp_path / "meridian_state.json")
            self.assertEqual(saved["seq"], state["seq"])
            self.assertEqual(saved["last_rebalance_ts"], state["last_rebalance_ts"])
            self.assertEqual([p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")], [])
            lines = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
            self.assertTrue(
                any(r["action"] == "skip" and r["symbol"] == "PEPE-USD" and r["status"] == "outside_universe" for r in lines)
            )
            self.assertTrue(any(r["action"] == "rebalance" for r in lines))
            self.assertTrue(
                any(r["action"] == "close" and r["client_order_id"] == "mf1.deadbeef.101" for r in lines)
            )
            self.assertFalse(any(r["action"] == "error" for r in lines))

    def test_live_cycle_sign_flip_close_runs_off_rebalance(self):
        history = monotonic_history(720)
        patch_history, patch_prices = self._patch_market(history)
        positions = [
            {
                "symbol": "ZEC-PERP.HYPERLIQUID",
                "asset_class": "crypto",
                "qty": "-2.0",
                "avg_cost": "100.0",
                "cost_basis": "200.0",
                "market_value": "-200.0",
                "mark_price": "100.0",
                "unrealized_pnl": "0.0",
                "weight": -0.002,
            }
        ]
        fake = RecordingBroker(positions=positions)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = {
                "CT_API_KEY": "unit-test-key",
                "RACE_COMMIT8": "deadbeef",
                "STATE_PATH": str(tmp_path / "state.json"),
                "HOME": str(tmp_path),
            }
            out = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), patch_history, patch_prices:
                config = bot_main.load_config()
                state = bot_main.fresh_state()
                state["seq"] = 500
                state["peak_equity"] = 100000.0
                state["last_rebalance_ts"] = time.time()
                with redirect_stdout(out):
                    bot_main.run_cycle(config, state, fake)
        self.assertEqual(len(fake.orders), 1)
        payload = fake.orders[0]
        self.assertEqual(payload["symbol"], "ZEC-PERP.HYPERLIQUID")
        self.assertEqual(payload["position_effect"], "close")
        self.assertEqual(payload["side"], "buy")
        self.assertEqual(payload["qty"], "2.00000000")
        self.assertEqual(payload["client_order_id"], "mf1.deadbeef.501")
        lines = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual([r["action"] for r in lines], ["close"])

    def test_off_rebalance_no_positions_is_quiet(self):
        history = monotonic_history(720)
        patch_history, patch_prices = self._patch_market(history)
        fake = RecordingBroker(positions=[])
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = {
                "CT_API_KEY": "unit-test-key",
                "RACE_COMMIT8": "deadbeef",
                "STATE_PATH": str(tmp_path / "state.json"),
                "HOME": str(tmp_path),
            }
            out = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), patch_history, patch_prices:
                config = bot_main.load_config()
                state = bot_main.fresh_state()
                state["seq"] = 700
                state["peak_equity"] = 100000.0
                state["last_rebalance_ts"] = time.time()
                with redirect_stdout(out):
                    bot_main.run_cycle(config, state, fake)
        self.assertEqual(fake.orders, [])
        self.assertEqual(out.getvalue().strip(), "")

    def test_submit_order_broker_error_logs_and_keeps_seq(self):
        history = monotonic_history(720)
        patch_history, patch_prices = self._patch_market(history)
        fake = RecordingBroker(positions=[])
        fake.error = broker.BrokerError(
            "HTTP 409 POST /v1/orders: duplicate client_order_id",
            status=409,
            body="duplicate client_order_id",
            path="/v1/orders",
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = {
                "CT_API_KEY": "unit-test-key",
                "RACE_COMMIT8": "deadbeef",
                "STATE_PATH": str(tmp_path / "state.json"),
                "HOME": str(tmp_path),
            }
            out = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), patch_history, patch_prices:
                config = bot_main.load_config()
                state = bot_main.fresh_state()
                state["seq"] = 200
                state["peak_equity"] = 100000.0
                state["last_rebalance_ts"] = 0.0
                with redirect_stdout(out):
                    bot_main.run_cycle(config, state, fake)
            lines = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
            errors = [record for record in lines if record["action"] == "error"]
            self.assertTrue(errors)
            self.assertTrue(all(record["status"] == "http_409" for record in errors))
            self.assertTrue(all("unit-test-key" not in json.dumps(record) for record in lines))
            self.assertEqual(errors[0]["client_order_id"], "mf1.deadbeef.201")
            self.assertEqual(state["seq"], 200 + len(errors))
            saved = bot_main.load_state(tmp_path / "state.json")
            self.assertEqual(saved["seq"], state["seq"])


class BacktestTests(unittest.TestCase):
    def test_mppm_formula_and_floor(self):
        expected = 365.0 * math.log(1.001)
        self.assertAlmostEqual(backtest.mppm([0.001, 0.001, 0.001]), expected, places=12)
        self.assertEqual(backtest.mppm([0.0, 0.0, 0.0]), 0.0)
        self.assertEqual(backtest.mppm([-1.0]), -100.0)
        self.assertEqual(backtest.mppm([]), 0.0)

    def test_portfolio_metrics(self):
        mean, stdev, total, max_dd = backtest.portfolio_metrics([0.1, -0.2])
        self.assertAlmostEqual(mean, -0.05, places=12)
        self.assertAlmostEqual(stdev, math.sqrt(0.045), places=12)
        self.assertAlmostEqual(total, -0.12, places=12)
        self.assertAlmostEqual(max_dd, 0.2, places=12)

    def test_simulate_daily_rebalance(self):
        history = monotonic_history(720)
        variants = [
            ("momentum@gross=1.0", lambda window: backtest.momentum_weights(window, 1.0)),
            ("momentum@gross=2.0", lambda window: backtest.momentum_weights(window, 2.0)),
            ("long_only@gross=1.0", lambda window: backtest.long_only_weights(window, 1.0)),
        ]
        results = backtest.simulate(history, variants)
        self.assertEqual([r.name for r in results], [v[0] for v in variants])
        for result in results:
            self.assertEqual(result.days, 22)
            self.assertTrue(math.isfinite(result.mean_daily))
            self.assertTrue(math.isfinite(result.stdev_daily))
            self.assertTrue(math.isfinite(result.total_return))
            self.assertTrue(0.0 <= result.max_drawdown < 1.0)
            self.assertTrue(math.isfinite(result.mppm_g10))
        by_name = {r.name: r for r in results}
        self.assertGreater(by_name["momentum@gross=1.0"].total_return, 0.0)
        self.assertGreater(by_name["momentum@gross=2.0"].total_return, 0.0)

    def test_format_table(self):
        results = [backtest.Result("momentum@gross=1.0", 0.001, 0.01, 0.05, 0.02, 0.5, 22)]
        table = backtest.format_table(results)
        for token in (
            "variant",
            "mean_daily",
            "daily_stdev",
            "total_return",
            "max_drawdown",
            "MPPM(g=10)",
            "momentum@gross=1.0",
        ):
            self.assertIn(token, table)


@unittest.skipUnless(
    os.environ.get("MERIDIAN_LIVE_TESTS") == "1",
    "live Kraken smoke test is opt-in via MERIDIAN_LIVE_TESTS=1",
)
class LiveKrakenTests(unittest.TestCase):
    def test_kraken_ohlc_and_ticker(self):
        try:
            closes = market_data.fetch_hourly_closes("BTC", hours=10)
            prices = market_data.fetch_last_prices(["BTC", "ETH"])
        except market_data.MarketDataError as exc:
            self.skipTest(f"Kraken unreachable: {exc}")
        self.assertEqual(len(closes), 10)
        self.assertIn("BTC", prices)
        self.assertGreater(prices["BTC"], 0.0)


def run_all() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    runner = unittest.TextTestRunner(verbosity=2, stream=sys.stdout)
    result = runner.run(suite)
    print(
        f"{result.testsRun} tests run, {len(result.failures)} failures, "
        f"{len(result.errors)} errors, {len(result.skipped)} skipped"
    )
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(run_all())
