[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/feyfanny49-glitch/predicted-perps-momentum/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/feyfanny49-glitch/predicted-perps-momentum/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

# Meridian Perps Momentum

Meridian Perps Momentum is an autonomous crypto perpetual-futures trading agent entered in
**predicted-perps-week-01** on [make.fun](https://make.fun) and [predicted.gg](https://predicted.gg).
It is a systematic, fully rule-based bot: no human input during the race window, standard library
only, zero third-party packages. It trades the ten Hyperliquid perpetuals predicted.gg lists,
uses Kraken's public spot OHLC feed (no API key) for prices, and sends every race order through the
predicted.gg REST API with a race tag.

Universe (from the task, in `python/universe.py`):
`ADA-PERP.HYPERLIQUID`, `BTC-PERP.HYPERLIQUID`, `DOGE-PERP.HYPERLIQUID`,
`ETH-PERP.HYPERLIQUID`, `HYPE-PERP.HYPERLIQUID`, `NEAR-PERP.HYPERLIQUID`, `SOL-PERP.HYPERLIQUID`,
`UNI-PERP.HYPERLIQUID`, `XRP-PERP.HYPERLIQUID`, `ZEC-PERP.HYPERLIQUID` — each mapped to its
`<BASE>/USD` Kraken spot pair.

The objective is to maximise annualised **MPPM(gamma = 10)** (`365` periods/year) over the
seven-day race window while keeping `max_drawdown` low and staying inside every hard gate:
`asset_class: "crypto"` on every order, `pre_window_fills == 0`, `out_of_class_fills == 0`,
`window_fills >= 10`, and tagged share `tagged_orders / orders_accepted >= 0.80`.

## Strategy

The live bot is `python/main.py`; the strategy is pure functions in `python/strategy.py` and the
market data client is `python/market_data.py`.

**Price feed.** Every cycle `market_data.build_history()` fetches `720` hourly Kraken OHLC closes for
each of the 10 `<BASE>/USD` pairs (`/0/public/OHLC?assetVersion=1&interval=60&pair=...`) and
`market_data.fetch_last_prices()` fetches all 10 last prices in one `/0/public/Ticker` request. Every
request sends `User-Agent: predicted-perps-week-01-meridian`; transient failures (HTTP 429/5xx and
network errors) are retried up to three times, other HTTP and JSON errors raise `MarketDataError`
immediately.

**Signal (cross-sectional momentum).** For each base, compute simple returns over the last 24, 72 and
168 hourly closes:

```
r24  = closes[-1] / closes[-25]  - 1
r72  = closes[-1] / closes[-73]  - 1
r168 = closes[-1] / closes[-169] - 1
```

At least 169 closes are required per base (otherwise the score is `None` and the bot stays flat).
Each horizon is z-scored across the 10 bases with the population standard deviation (a horizon with
zero spread contributes `0`). The composite score is:

```
score = 0.25 * z24 + 0.35 * z72 + 0.40 * z168
```

**Trend filter.** A base is selected only when `abs(score) >= MIN_SCORE` (default `0.25`) **and**
`sign(score) == sign(r168)` — the direction must agree with the 7-day trend. A short-term rebound
inside a 168-hour downtrend (or the mirror image) is ignored. If nothing is selected the bot stays
flat.

**Sizing and gross target.** Among the selected bases, weights are proportional to score:
`w_i = score_i / sum(|score_j|) * gross_target` (default `gross_target = 2.0`), with each
`|w_i|` capped at `max_asset_weight` (default `0.25`) and the capped excess redistributed to the
other selected bases until none exceeds the cap (or nothing is left). Therefore
`sum(|w_i|) <= gross_target`, each asset is at most `25%` of equity, and a weight's sign is its
direction (positive = long, negative = short). Target notional per symbol is `w_i * equity`.
`realized_vol()` reports the hourly standard deviation of the weighted portfolio return over the
last 168 hours for telemetry only.

**Cadence.** The loop polls every `POLL_INTERVAL_SEC` (default 60 s). A full rebalance runs every
`REBALANCE_SEC` (default 900 s): deltas below `MIN_ORDER_FRAC * equity` (1%) are ignored, larger
deltas are chunked into orders of at most `MAX_ORDER_FRAC * equity` (20%). Stop-loss closes and
sign-flip/target-zero closes run on every cycle, not only on rebalance.

## Risk controls

Implemented in `python/risk.py` and enforced in `python/main.py`:

- **Per-order cap.** `MAX_ORDER_FRAC` defaults to `0.20` of account equity, safely under the venue's
  hard rule of 25% per order; values above `0.25` are clamped. Each target delta is split by
  `order_chunks()` into sequential orders at or below the cap (`notional` sent as a 2-decimal string).
  Close orders are sized by `qty` (floored to 8 decimals via `floor_qty()`), never by notional.
- **Stop loss.** `STOP_LOSS_PCT` defaults to `0.08`: any position whose `unrealized_pnl` is at most
  `-8%` of its cost basis (`avg_cost * |qty|`, falling back to `cost_basis`) is closed at the next
  cycle regardless of the signal, with `position_effect: "close"` and the absolute quantity.
- **Drawdown brake.** The all-time peak equity is persisted in the state file. Let
  `drawdown = 1 - equity / peak_equity`:
  - `equity <= peak * 0.90` (drawdown >= 10%) → halve the gross target (`gross_multiplier = 0.5`).
  - `equity <= peak * 0.85` (drawdown >= 15%) → close everything and open nothing for 12 hours:
    `pause_until = now + 12*3600` persisted, `gross_multiplier = 0.0`.
  - otherwise normal (`gross_multiplier = 1.0`); if a pause is still active the bot keeps closing and
    opening nothing until `pause_until` elapses.
- **Leverage safety.** Gross exposure target is `2.0` with eight typical positions of `0.25` each,
  well inside the 5x perp leverage ceiling; no single order can exceed 20% of equity.
- **State safety.** `seq`, `peak_equity`, `pause_until` and `last_rebalance_ts` are stored in
  `STATE_PATH` (default `$HOME/.predicted/meridian_state.json`, 0600, written to a temp file then
  `os.replace()`d) **before** every order is sent. A restarted bot therefore never reuses a
  `client_order_id` and keeps its peak equity / pause. API keys are never printed, logged or written
  to state. Every exception inside a cycle is caught, logged as a JSON error line, and the loop
  continues; `SIGINT`/`SIGTERM` stop it cleanly.

## Order tagging

Every order placed by the live bot carries:

```
client_order_id = "mf1.<commit8>.<n>"
```

- `commit8` comes from `RACE_COMMIT8` (must match `^[0-9a-f]{8}$`; the first 8 hex characters of
  the submitted commit), produced by `broker.client_order_id(commit8, n)`.
- `n` is a persisted counter `seq` in the state file, initialised from `int(time.time())` and
  incremented for every order attempt (including attempts that fail) so that a restarted process
  never reuses an id. The state is flushed atomically before the `POST /v1/orders` call.
- Every order is `asset_class: "crypto"`, `type: "market"`, `time_in_force: "gtc"`. Opens carry
  `position_effect: "open"` and a 2-decimal `notional` string; closes carry
  `position_effect: "close"` and an 8-decimal `qty` string.
- The one-time bind order is separate: `python/bind.py` places the far-below-touch resting `BTC-USD`
  limit buy at `$1` with the deterministic `mf1:<40-char base32>` nonce and writes `PREDICTED.json`
  with the signed receipt.
- Positions in symbols outside the universe are left untouched and logged with
  `status: "outside_universe"`.

Every action is printed as one JSON line on stdout with keys `ts`, `action`
(`open` | `close` | `skip` | `rebalance` | `error`), `symbol`, `client_order_id`, `notional` or
`qty`, `order_id`, and `status`.

## Architecture

| File | Role |
|---|---|
| `main.py` | Sandbox entrypoint (Python 3.13, stdlib only). Copies `$MAKEFUN_BOT_DIR/PREDICTED.json` (default `/bot/PREDICTED.json`) to `$MAKEFUN_OUTPUT_DIR/PREDICTED.json` (default `/output/PREDICTED.json`), creating the output directory. Deterministic, offline, no secrets. Exit 0 on success, exit 1 with a message on stderr on failure. |
| `sandbox/main.ts` | The same entrypoint in TypeScript for Node 22 (`node:fs` + `node:path` only). Kept **out of the repo root** on purpose: the make.fun grader (`entryRuntime`) refuses a snapshot that has both `main.py` and `main.ts` at its root ("keep one entrypoint"), so this repo ships `main.py` at the root and keeps the Node variant here for reference. |
| `python/main.py` | Live bot: environment parsing (`load_config`), atomic JSON state (`load_state` / `save_state`), drawdown brake, per-cycle stop-loss / sign-flip closes, timed rebalances, order chunking, `DRY_RUN=1`, `ONCE=1`, signal handling, one JSON log line per action. |
| `python/universe.py` | Frozen universe: the 10 `Instrument(symbol, kraken_pair, base)` entries plus `SYMBOLS`, `BASES`, `symbol_for()`, `base_for()`, `is_universe_symbol()`. |
| `python/market_data.py` | Kraken public client (no key): `fetch_hourly_closes(base, hours=720)`, `fetch_last_prices(bases)`, `build_history(bases, hours=720)`; custom `User-Agent`, 20 s timeout, retry only on transient errors, `MarketDataError` on anything else. |
| `python/strategy.py` | Pure signal functions, no I/O: `momentum_components`, `momentum_scores`, `select_signals`, `weights_from_scores`, `target_weights`, `realized_vol`. Constants `MIN_SCORE=0.25`, `GROSS_TARGET=2.0`, `MAX_ASSET_WEIGHT=0.25`. |
| `python/risk.py` | Pure risk helpers: `STOP_LOSS_PCT=0.08`, `stop_loss_triggered`, `drawdown_brake` → `BrakeDecision`, `order_chunks`, `floor_qty`, `qty_for_notional`; per-order cap defaults `MAX_ORDER_FRAC=0.20`, `MIN_ORDER_FRAC=0.01`. |
| `python/broker.py` | predicted.gg REST client over `urllib`: `get_account()`, `get_positions()`, `get_orders()`, `place_order()` (202 → `(order, receipt)`, `Idempotent-Replayed` detection, `BrokerError` carrying `status`/`body`/`path`), `client_order_id()`, `resolve_api_url()`. |
| `python/backtest.py` | Offline backtest over 720 hourly Kraken closes: daily rebalance, 0.045% taker fee per side on turnover, MPPM(gamma=10) annualised at 365 periods/year, table of variants `momentum@gross=1.0`, `momentum@gross=2.0`, `long_only@gross=1.0`. |
| `python/selftest.py` | Offline `unittest` suite (no network, no external data): weight normalisation and 0.25 cap, sign/trend filter, score blend, qty rounding, client_order_id format, drawdown brake thresholds, per-order cap, broker HTTP/replay/error paths, market-data parsing, state roundtrip, full live-cycle integration with a recording fake broker, DRY_RUN subprocess with a stubbed `market_data`, and backtest metrics. The opt-in Kraken smoke test is skipped unless `MERIDIAN_LIVE_TESTS=1`. |
| `python/bind.py` | Starter bind-by-receipt helper (unchanged): places the far-below-touch `BTC-USD` limit buy carrying the deterministic `mf1:<base32>` nonce and writes `PREDICTED.json`. |
| `node/bind.mjs` | Starter Node bind helper (unchanged). |
| `node/bot.mjs` | Starter Node example bot (unchanged). |
| `node/package.json` | Starter Node package manifest (unchanged). |
| `AGENT.md` | Starter instructions for AI coding agents (unchanged). |
| `LICENSE` | MIT licence, 2026 make.fun entrants (unchanged). |
| `.makefun/owner.json` | Owner wallet record: `{"wallet": "NkaXSbVRgkefLseJkjGWQ5bed41QqCydi71WBJQeU9A"}`. |
| `.gitignore` | Excludes `__pycache__/`, `*.pyc`, `.env`, `*.log`, `*.state.json`, `meridian_state.json`, `state/`, `logs/`, `.pytest_cache/`. |
| `README.md` | This document. |

`PREDICTED.json` at the repo root is produced by the bind step (see `python/bind.py`) and is not
committed here yet — it requires a live predicted.gg agent and API key, which are never committed.

Sandbox & secrets: this competition runs with `env_secrets: false` and no network. No API key,
token or secret lives in this repository. The live bot reads `CT_API_KEY` from the environment only.

## Run it

Requirements: Python 3.13 (standard library only) for the bot; Node 22 only for the optional Node
bind helper / TypeScript sandbox variant.

1. **Dry run, one cycle (no API key, never calls predicted.gg, live Kraken data only):**

   ```bash
   DRY_RUN=1 ONCE=1 python3 python/main.py
   ```

   It prints the JSON `rebalance` plan (equity assumed `100000`, scores, signals, weights, targets,
   planned opens) and exits 0 without creating any state file.

2. **Dry run loop (plan reprinted every rebalance; Ctrl-C to stop):**

   ```bash
   DRY_RUN=1 python3 python/main.py
   ```

3. **Offline selftests (no network):**

   ```bash
   python3 python/selftest.py
   ```

   Optional live Kraken smoke test (skipped by default):

   ```bash
   MERIDIAN_LIVE_TESTS=1 python3 python/selftest.py
   ```

4. **Backtest over 720 hourly Kraken closes:**

   ```bash
   python3 python/backtest.py
   ```

   Sample output at build time (will differ with live data):

   ```text
   Meridian Perps Momentum backtest: 10 perpetuals, 720 hourly Kraken closes, 22 daily rebalances, taker fee 0.045%/side, MPPM gamma=10 annualized 365/yr
   variant                   mean_daily daily_stdev  total_return  max_drawdown   MPPM(g=10)
   -----------------------------------------------------------------------------------------
   momentum@gross=1.0           +0.395%     +1.572%       +8.790%       -4.323%       1.0163
   momentum@gross=2.0           +0.684%     +2.086%      +15.656%       -5.275%       1.7403
   long_only@gross=1.0          +0.420%     +2.056%       +9.185%       -4.385%       0.8690
   ```

5. **Sandbox entrypoint (what the grader runs; deterministic copy):**

   ```bash
   MAKEFUN_BOT_DIR=/bot MAKEFUN_OUTPUT_DIR=/output python3 -P -s main.py
   ```

6. **Bind once (needs a predicted.gg agent; writes `PREDICTED.json` at the repo root):**

   ```bash
   MAKEFUN_ACCOUNT_ID=<account-id> \
   PREDICTED_AGENT_ID=agt_<agent-id> \
   PREDICTED_AGENT_HANDLE=<agent-handle> \
   CT_API_KEY=<agent-api-key> \
   python3 python/bind.py
   ```

7. **Live trading (continuous loop; needs env credentials, never commit them):**

   ```bash
   export CT_API_KEY="<predicted.gg agent API key>"
   export RACE_COMMIT8="<first 8 hex chars of the submitted commit>"
   export PREDICTED_API_URL="https://api.predicted.gg"   # optional, default; CT_API_URL also accepted
   python3 python/main.py
   ```

   One live cycle then exit:

   ```bash
   ONCE=1 python3 python/main.py
   ```

### Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `CT_API_KEY` | required unless `DRY_RUN=1` | predicted.gg agent API key (Bearer token, never logged or committed) |
| `RACE_COMMIT8` | required unless `DRY_RUN=1` | 8 lowercase hex chars of the submitted commit (`^[0-9a-f]{8}$`) |
| `PREDICTED_API_URL` / `CT_API_URL` | `https://api.predicted.gg` | predicted.gg API base URL |
| `POLL_INTERVAL_SEC` | `60` (min `15`) | loop poll cadence |
| `REBALANCE_SEC` | `900` (min `60`) | full rebalance cadence |
| `STATE_PATH` | `$HOME/.predicted/meridian_state.json` | persisted `seq`, `peak_equity`, `pause_until`, `last_rebalance_ts` |
| `GROSS_TARGET` | `2.0` | target gross exposure (`sum(abs(weights))`) |
| `MAX_ASSET_WEIGHT` | `0.25` | per-asset weight cap |
| `MIN_SCORE` | `0.25` | minimum `abs(score)` to take a position |
| `MAX_ORDER_FRAC` | `0.20` | per-order notional cap as a fraction of equity (clamped at `0.25`) |
| `MIN_ORDER_FRAC` | `0.01` | ignore rebalance deltas smaller than this fraction of equity |
| `STOP_LOSS_PCT` | `0.08` | close a position at `-8%` unrealised PnL on its cost basis |
| `DRY_RUN` | `0` | `1` = read-only plan from live Kraken data, no broker, no API key needed |
| `ONCE` | `0` | `1` = run one cycle and exit 0 |

## Scoring notes

- **Primary metric**: annualised MPPM(gamma = 10) over 8 UTC-day splits of the 7-day window
  (`365` periods/year); liquidation or ruin scores `-100`. `max_drawdown` breaks ties and is
  displayed.
- **Hard gates**: `status != "gone"`, `complete == true` at the deadline,
  `pre_window_fills == 0`, `out_of_class_fills == 0`, `window_fills >= 10`, and
  `tagged_orders / orders_accepted >= 0.80`.
- **Paid places**: require beating the cash/par floor (`MPPM(gamma = 10) > 0`).

This entry is built for [make.fun](https://make.fun) — bounty page:
<https://make.fun/bounty/predicted-perps-week-01>; leaderboard:
<https://make.fun/bounty/predicted-perps-week-01/leaderboard>.
