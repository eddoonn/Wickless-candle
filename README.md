# Wickless Candle — 15-minute indicator, strategy, and Discord bot

A behavior-equivalent, independently written implementation of the public
description for
[xGhozt Wickless Candles](https://www.tradingview.com/script/1ltr9jnV-xGhozt-Wickless-Candles/),
plus a transparent execution layer, reproducible backtester, and automated
Discord delivery.

The TradingView source is protected. This project does not access, extract, or
copy it. The publisher's public July 2022 update says the indicator shows only
candles with no wick **from the opening price**, which makes the core rule:

| Closed 15m candle | Missing wick | Pending direction |
|---|---|---|
| Bullish and `open ≈ low` | Lower wick | `BUY` |
| Bearish and `open ≈ high` | Upper wick | `SELL` |

`≈` allows at most two minimum ticks. A doji is not classified. Signals use
only finalized fifteen-minute candles, so the live detector does not repaint.
The pattern becomes actionable only when it passes the impulse-quality gates,
agrees with the EMA trend, and opens within either production session. The
London open is included. Discord
receives the executable signal-close entry after every spread, stop-distance,
execution-cost, freshness, and position safeguard passes.

## GitHub eToro demo and research

The hosted scanner uses eToro when `WICKLESS_DATA_FEED=etoro`. It runs on
the existing scan timer with a cron backup. The separate eToro job accepts only
the main branch. The `wickless-etoro-demo` environment holds the public key,
demo user key and an independent encryption key. Never put these in a checkout.
Only `WICKLESS_DEMO=enabled` allows new orders. Dry runs and initialization
cannot trade. No real account, cancellation or position editing route exists.

The eToro job detects production setups on the latest closed M15 chart bar and
uses an executable real-time ask for buys or bid for sells. A signal can be at
most five minutes old, a quote at most 30 seconds old, and entry drift at most
0.25R. An order includes its own stop and target. The scanner checks broker
eligibility and uses the lowest eligible leverage up to 30x. It splits a shared
$100 planned stop-risk budget equally among simultaneous qualifying setups,
including reservations for outstanding Wickless orders. Actual losses may differ
after slippage, gaps or fees. Existing account trades on a symbol block entries.

The encrypted journal on the `etoro-state` branch reserves risk before submission.
A lost response is reconciled by its request reference. Missing or conflicting
journal state blocks new trades. Never initialize over lost state or rotate its
key without reconciling existing orders. Discord reports confirmed Wickless fills,
spread, slippage, realized results, and UTC day/month totals on trading days.
Disabling the job does not close existing demo positions.

[The eToro research workflow](.github/workflows/etoro-history.yml) requests
paired bid and ask history from December 2024 for warm-up through December 2025.
Only calendar 2025 contributes trades. Each of seven FX pairs must pass date,
side, price, monthly coverage and integrity checks. A provider outage leaves the
study on a one-hour GitHub retry timer with an hourly cron backup. Check the job summary for readiness.
The legacy study continues separately until the first eToro batch publishes.
To pause eToro research, set `WICKLESS_ETORO_RESEARCH=false`. To stop automatic
batch handoffs, set `WICKLESS_CONTINUOUS_RESEARCH=false`.

The eToro worker starts with 41 frozen strategies including
`adapt-bbe0cbc8c130aea6`, a production comparison and new variants. It searches
only eToro data and publishes monthly performance, parameters, failed checks
and a separate leaderboard under `autoresearch/etoro/`. Repeated selection on
2025 is in-sample research. Passing these checks requires independent forward
testing before any deployment. Research never changes demo execution.

## What is included

- `Wickless_Candles_v1_0.pine` — Pine Script v6 overlay with opening-side
  detection, bar markers/colors, bullish/bearish counts and percentages, alert
  conditions, and a strict 15m guard.
- `Wickless_Reversal_Strategy_v1_0.pine` — backtestable Pine strategy and
  dynamic Discord JSON alerts.
- `wickless_bot.py` — standard-library Python detector, scanner, Discord
  renderer, dedupe state, statistics, and conservative backtester.
- `live_scan.py` and `time_display.py` — the live entrypoint and shared timestamp
  renderer that pair every event time in UTC and `Europe/London`, including
  automatic GMT/BST daylight-saving conversion.
- `no_wick_research.py` — the shared, no-lookahead engine used by both live
  Discord scanning and historical backtests.
- `live_data.py` and `fxopen_feed.py` — separate public FXOpen M15 bid and
  ask candles plus a timestamped live quote, with optional Dukascopy support.
- `run_daemon.py`, `Dockerfile`, and `docker-compose.yml` — an always-on,
  candle-aligned deployment.
- GitHub Actions for CI, five-minute live scanning, monthly trailing 30-day
  backtests across XAUUSD and all seven USD majors, and a reproducible
  seven-pair production-reference backtest.
- Unit, integration, timing, Pine-contract, workflow, and secret-leak tests.

The default markets are:

`XAUUSD`, `EURUSD`, `GBPUSD`, `USDJPY`, `USDCHF`, `USDCAD`, `AUDUSD`, and
`NZDUSD`.

## Execution rules

The public indicator does not define position sizing, stop loss, take profit,
or a post-close fill model. Those are deliberately explicit here:

1. Detect the pattern at the close of a finalized 15m bar.
2. Require a BUY candle to close above a rising EMA(50), or a SELL candle to
   close below a falling EMA(50). EMA slope uses a five-bar lookback.
3. The candle must open during 08:00–17:00 London time **or** 05:00–13:30 New
   York time. Each clock follows local daylight saving. Start times are included
   and end times excluded. The scanner waits for that candle to close.
4. Require at least an 80% body, no more than a two-tick opening wick, a
   `0.50–2.00 × ATR(14)` range, and a close in the final 10% of the impulse.
5. Enter at the finalized signal candle's ASK close for BUY or BID close for
   SELL; no intrabar price path is credited before that close.
6. Place the stop one tick beyond the signal candle's opposite edge.
7. Reject risk below the pair minimum (5 pips for FX majors; $0.50 for XAUUSD),
   below `0.40 × ATR(14)`, or below `3 ×` the observed spread.
8. Reject risk above `1.50 × ATR(14)` or when estimated spread plus slippage
   exceeds 10% of `1R`.
9. Target `2R`.
10. Allow only one active position per pair.
11. If a historical bar has ambiguous stop/target ordering, count the stop
    first.
12. Validate the current BID/ASK quote and reject an entry if its stop or target
    already traded, its quote is stale, or price moved more than `0.25R`.
13. GitHub accepts signals up to 900 seconds old. The Docker daemon defaults
    to 120 seconds. Both require quotes no more than 120 seconds old.
14. Pre-claim a deterministic signal ID and persist the active position so a
    retry or service restart cannot repost or overlap it.

The Discord message contains side, symbol, 15m timeframe, quality score,
signal-close entry, signal-range stop, 2R target, current BID/ASK and spread,
entry displacement in R,
stop distance in pips and ATR, estimated execution cost as a percentage of 1R,
signal age, actionability status, and signal ID. Signal close, entry, detection,
and publication timestamps are each shown in both UTC and Europe/London, with
GMT/BST handled automatically. Displaying London time does not change the entry
session. It reports validated entries; it does not place or manage broker
orders.

## Automatic Discord signals with GitHub Actions

Store a fresh Discord webhook as the Actions secret `DISCORD_WEBHOOK_URL`.
Rotate any previously shared webhook. Use **Actions → Live Wickless 15m Discord
signals → Run workflow** during market hours and inspect the scanned symbols in
the diagnostics. A successful scan can find zero setups. No fresh markets after
three attempts fails the run.

The [continuous timer](.github/workflows/scanner-clock.yml) requests a fresh
scan about every five minutes while FX markets are open. Its four-minute
GitHub environment delay does not occupy a runner. A separate weekday schedule
and a missed-close watchdog provide fallback coverage. GitHub can delay jobs,
so inspect actual timestamps in [Actions](https://github.com/eddoonn/Wickless-candle/actions/workflows/live-signals.yml).
The 45-minute audit window never extends the actionable age.

For setup, stop controls and the two environment wait timers see
[automation](docs/AUTOMATION.md). A dry run on the live workflow reads market
data without touching delivery state or sending anything to Discord.

### Choose a market data feed

The standalone alert-only scanner defaults to [FXOpen's public TickTrader API](https://ttlivewebapi.fxopen.net/api/public/index).
It makes unauthenticated price requests only. No broker account, API key or
order endpoint is involved. The worker checks paired M15 bars and fresh live ticks
for gold and seven major FX pairs. Closed candles with crossed prices require
a complete replay of valid paired ticks from the same feed. A missing, stale,
indicative or crossed live quote blocks that market.

To explicitly use the old Dukascopy minute feed, set the repository variable
`WICKLESS_DATA_FEED=dukascopy`. Use `fxopen` to revert. Switch only when no
simulated positions are open. The scanner never mixes providers. The legacy comparison study uses separately verified Exness, Dukascopy and FXOpen archives. Live scans never read the research results.

**Rolling three-year FXOpen validation** is an optional, separate diagnostic.
See [ML documentation](docs/ML_LEARNING.md) for the split and controls.

## Always-on Docker deployment

On any continuously running Linux host with Docker:

```bash
cp .env.example .env
# Edit .env and insert the rotated webhook.
docker compose up -d --build
docker compose logs -f wickless-signals
```

The daemon wakes 20 seconds after each fifteen-minute boundary, refreshes a
two-week BID/ASK reconstruction window for every market concurrently, rebuilds
the EMA and risk state from finalized candles, and
persists handled IDs plus active position state in a named volume. It shuts
down cleanly on `SIGTERM`, runs as a non-root user, drops Linux capabilities,
and makes no order requests. The same feed choice is available in the
untracked `.env`. The daemon writes dry-run state separately.
Before enabling Docker delivery, set the GitHub Actions variable
`WICKLESS_SCANNER_MODE=docker` to pause both hosted scanner jobs. The local
volume and GitHub cache are separate. Run only one publisher at a time.

One immediate dry run, without Discord:

```bash
python run_daemon.py --once --dry-run --instruments eurusd gbpusd
```

## TradingView setup

Indicator:

1. Open `Wickless_Candles_v1_0.pine` in Pine Editor.
2. Save, add to chart, and use a 15-minute chart.
3. To alert on patterns, create an alert from either exposed alert condition.

Strategy and direct TradingView-to-Discord alerts:

1. Open `Wickless_Reversal_Strategy_v1_0.pine`, save, and add it to a 15m chart.
2. Review the Strategy Tester and set costs/size to match the intended market.
3. Create an alert for **Order fills only**.
4. Paste the rotated Discord webhook into TradingView's **Webhook URL** field.
5. Set the alert message to `{{strategy.order.alert_message}}`; the finalized
   signal-close entry supplies valid Discord JSON.

TradingView saves a snapshot of the script, chart, symbol, timeframe, and
inputs. Delete and recreate the alert after changing any of them.

## Local tests

No Python packages are required:

```bash
python -m compileall -q \
  wickless_bot.py live_scan.py time_display.py no_wick_research.py \
  live_data.py run_daemon.py autoresearch scripts tests
python -m unittest discover -s tests -v
```

Optional, clearly labelled Discord connectivity test:

```bash
export DISCORD_WEBHOOK_URL='https://discord.com/api/webhooks/...'
python tools/test_discord_webhook.py
unset DISCORD_WEBHOOK_URL
```

## Constrained autoresearch

The repository includes a constrained research loop under `autoresearch/`, adapted
from `eddoonn/autoresearch`. The repository uses only `main`; each nightly run
records its starting commit and may publish only allowlisted audit files. The
rolling [grid-0657 study](autoresearch/README.md#grid-0657-study) varies targets,
stop placement, filters and exit management in simulation. Stop-distance bounds,
spread and cost limits, slippage and one-position safeguards stay fixed.

The [research worker](autoresearch/README.md#continuous-research) runs back-to-back
batches of 20 experiments on GitHub. It generates new settings from the strongest
distinct historical results and explores alternatives even after the fixed grid
is exhausted. The [latest checkpoint](autoresearch/runs/continuous.json) records
new experiment counts, the fixed queue, the last run and any finalist awaiting review.
The [research benchmark](autoresearch/runs/research-benchmark.json) tracks the best
eligible result across comparable batches. The [selection rule](autoresearch/README.md#research-benchmark)
gives the weakest comparison the most weight. Each batch prioritizes variations
of `adapt-0c7b9f27a15eb6d1`. Each legacy experiment also replays all of 2025 on seven
matching pairs on Exness, Dukascopy and FXOpen.
The worker requires gains after costs in each comparison for selection. Strict
validation also requires gains in January through July and at least seven
profitable months in each 2025 comparison.
The worker evaluates new parameter sets
across seven major FX pairs. It uses Dukascopy for August 2025 through July
2026, then adds complete Exness months starting in August 2026. It reserves
the previous and current months to check the selected settings against
production defaults, reporting gold separately. The June/July production report is a separate, shorter
comparison. The two-month gain of 7.50R did not persist across the year.
The [baseline](autoresearch/runs/nightly-20261227T122148Z.json) lost 15.42R
over 162 simulated trades and failed validation. One R is the original risk
per trade. Historical returns do not establish future profitability.

After every 20 worker attempts the coach reviews search priorities. Its
automated pauses can reopen for untried settings. A validated improvement with
positive later FX returns pauses continuous research for human review.
See the [ML registry](wickless_ml/registry.json) for deployment status.
Without a validated model the scanner applies only the strategy rules.

## Historical statistics and backtest

Install the pinned downloader:

```bash
npm ci --ignore-scripts
mkdir -p .runtime-data
./node_modules/.bin/dukascopy-node \
  -i eurusd -from 2026-06-29 -to 2026-07-30 \
  -t m15 -f csv -dir .runtime-data
```

Reproduce indicator-style counts:

```bash
python wickless_bot.py stats \
  --instrument eurusd \
  --csv .runtime-data/eurusd-m15-bid-2026-06-29-2026-07-30.csv
```

Run the strategy:

```bash
python wickless_bot.py backtest \
  --instrument eurusd \
  --csv .runtime-data/eurusd-m15-bid-2026-06-29-2026-07-30.csv \
  --start 2026-06-30T00:00:00Z \
  --end 2026-07-30T00:00:00Z \
  --ema-length 50 \
  --ema-slope-lookback 5 \
  --stop-buffer-ticks 1 \
  --output reports/latest/eurusd
```

The result includes `summary.json` and a trade-by-trade `trades.csv`. The
monthly workflow produces the same files for all eight default markets as a
downloadable Actions artifact.

Re-run the reviewed seven-pair June/July production reference, including paired
UTC and London windows and trade timestamps:

```bash
python scripts/rerun_production_backtest.py \
  --data-root .runtime-data/autoresearch-datasets \
  --policy autoresearch/policy.json \
  --output reports/production-backtest/latest
```

The **Production Wickless backtest** Actions workflow restores or builds the
fixed BID/ASK data, runs all tests, publishes `report.json`, `summary.json`, and
`trades.csv` to `reports/production-backtest/latest`, appends an immutable
history summary, and sends the outcome to Discord. Every generated timestamp,
fold boundary, data boundary, signal time, entry time, and exit time is available
in both UTC and Europe/London.

### Session-window audit

Earlier comparisons in `autoresearch/runs/session-comparison/` describe a
historical experiment. The [production session](production_session.py) now
combines both windows. The standalone comparison below retains the older
New York window. Use the production runner above for a like-for-like check.

## Reproduce the seven-pair comparison

This standalone comparison uses EMA(50) with a five-bar slope, the signal
candle's opposite edge plus one tick for the stop, the legacy New York
05:00–13:30 signal window,
impulse-quality gates, 2R targets, one active position per pair, and pair/ATR
stop bounds. Python is the execution source of truth for BID/ASK spread and
cost-to-risk validation because Pine historical bars do not provide equivalent
market-side data.

Run the complete comparison across the seven FX majors:

```bash
python no_wick_research.py \
  --data-dir .runtime-data/no-wick-warmup-20260626-0730 \
  --start 2026-06-30T00:00:00Z \
  --end 2026-07-30T00:00:00Z \
  --output reports/no-wick-comparison-30d
```

The output contains aggregate and per-pair CSVs, the full JSON configuration
and limitations, and an auditable trade log for the recommended variant.
Comparisons include the current signal-close strategy and legacy origin-limit
and origin-reclaim research variants. Only one position can be active per pair,
and one tick of slippage per side is deducted.

## Accuracy and risk notes

- Both live feeds use BID/ASK. BUY entries use ASK and exit on BID.
  SELL entries use BID and exit on ASK. Bid-only historical files remain
  supported for legacy research and are explicitly reported as a limitation.
- Historical 15m OHLC cannot reveal intrabar ordering. Same-bar stop/target
  touches are treated conservatively as stops.
- A pattern match is not evidence of an edge. Backtest multiple regimes,
  account for costs, and validate out of sample.
- The live scanner reconstructs EMA and ATR state from a rolling two-week
  history and acts only on finalized candles.
- The two-tick wick ceiling is a signal-quality parameter and must be evaluated
  out of sample before it is changed.
- This is research software and signal delivery, not financial advice or an
  automatic trade-execution system.
