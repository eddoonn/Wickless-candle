# Wickless autoresearch

This directory runs controlled strategy experiments while protecting production code and execution safeguards.

## Single-branch boundary

- The repository has one durable branch: `main`.
- The nightly workflow records its starting commit and rejects worktree changes outside the audit allowlist.
- Durable research state is limited to `candidate.py`, `incumbent.json`, `results.jsonl`, `attempts.log`, `playbook.md`, `coach_state.json`, and JSON reports under `runs/`.
- `candidate.py` is restored to the neutral production baseline before publication.
- Production code, evaluator code, policy, scoring, tests, risk limits, and execution safeguards remain immutable during experiments.

## Scoring and operation

Nightly runs start with the 12 monthly Dukascopy folds in `walk_forward_policy.json`. The generated `runs/search-policy.json` adds monthly Exness folds from August 2026. A December 2026 run searches through October and reserves November and December. The boundary advances monthly. The separate production report and ML training keep their original data policies. Candidates must pass every hard gate and beat the incumbent objective. Every experiment appends one ledger record and one attempt row.

## Grid-0657 study

The rolling search replays grid-0657 once under a new validation profile. It keeps the 50-bar EMA, six-bar slope and half-tick wick tolerance. The next 19 experiments each change one setting. The optimizer then prioritizes the 802 remaining two- and three-setting combinations. Legacy IDs and results stay intact.

- The control uses 2R. Other targets are 1R, 1.25R, 1.5R, 2.5R and 3R. Stops use the signal candle or the most recent confirmed pivot with a one-, three- or five-tick buffer. All existing execution and stop-distance checks still apply.
- H1 or H4 confirmation requires the same EMA direction on the latest completed UTC interval. Incomplete intervals are skipped. London and New York use their existing local clocks independently, so each may include the overlap.
- High and low volatility compare the previous M15 ATR(14) with the mean of the 96 preceding ATR readings, using at least 120% or at most 80%. The consolidation filter requires absolute net movement over the prior 12 bars divided by total movement to reach 0.20 or 0.35.
- At +1R, sell or cover half, move the stop to entry from the next bar, or do both. Partial exits count as one trade with a weighted exit and proportionate costs. A stop at entry still pays slippage. When a stop and profit fill compete on one bar, count the stop first and flag ambiguity. Managed exits require a target above 1R.

For rolling runs, at least two-thirds of the months (rounded up) must each have at least two closed trades. With 15 months this means 10 active months, at least 60 total trades and at least 9 profitable months. June and July 2026 still count. Only the original static policies retain separate ten-trade minimums for those months. Profit factor, drawdown, consistency, bootstrap, neighbourhood and other gates stay in place. The live scanner keeps its original rules.

### Follow-up around g0657-0666

The first 822 experiments produced no passing candidate. The highest search return came from [g0657-0666](runs/5e3044e943b5d598.json), which used London hours, a three-tick buffer and a minimum efficiency of 0.20. It failed the drawdown, ambiguous-exit and profitable-month checks. The follow-up tests sensitivity to each setting before testing combinations. The centre was chosen solely by search net R. Reserved prices never determine the grid.

The follow-up keeps the signal-candle stop and half-tick tolerance. It tests slope lookbacks of 5, 6 and 7, efficiency from 0.05 to 0.30 in steps of 0.05, buffers of 1 to 5 ticks, all three session selections, targets from 1R to 3R in quarter-R steps, and all four exit rules where meaningful. Canonical defaults exclude 61 previously tested configurations. The 8,849 new settings start with 20 one-change comparisons. They use the existing gates, optimizer and diagnostic forward check. Thousands of related tests imply considerable selection bias. A high backtest return alone cannot validate a strategy.

The worker continues with any other eligible proposals and stops when the finite grid runs out. It does not recycle experiments.

## Market history and forward check

The importer converts [Exness ticks](https://get.exness.help/hc/en-us/articles/360021547851-Tick-history) to UTC bid and ask minutes. It uses May through July 2026 only for Exness indicator history. No candle combines providers. Missing prices stay missing. The evaluator requires all 15 minutes of each bar. A failed download, missing weekday outside the New Year and Christmas closures, or invalid price fails the run before publication. Completed months use the Actions cache. The active month downloads again on each run. Raw archives stay out of Git.

The generated policy includes hashes of the search minutes. A new profile forces a fresh production reference and excludes incompatible observations from the optimizer. The worker selects settings before it loads the reserved period. The forward check applies the existing embargo, replays the seven FX pairs and separately reports gold. Its results are diagnostic and never affect research acceptance or the live scanner. Consecutive checks overlap and are not independent evidence. Broker spreads and price differences can change which entries qualify.

Run **Nightly Wickless autoresearch** on `main` with the normal batch mode. Use the silent option to suppress Discord. The Actions summary compares closed trades, net R, profit factor and drawdown. The corresponding `runs/nightly-*.json` contains the candidate parameters, gate decisions, coverage and forward results. A manual **Wickless autoresearch validation** run checks archive access without publishing research.

After 20 worker attempts the coach reviews search priorities. If all categories would be blocked it rotates the three least explored. When guidance from the automatic coach leaves too few candidates, the planner can reopen untested combinations. It still honors manual exclusions and the ledger. The optimizer ranks up to 512 diversified candidates per batch. The audit records how many were eligible, deferred and reopened. An empty grid fails the job before publication.

## Continuous research

The public repository can run sequential batches of 20 on a standard GitHub runner. Set the Actions repository variable `WICKLESS_CONTINUOUS_RESEARCH` to `true`, then dispatch **Nightly Wickless autoresearch** on `main` with `continuous` and `silent` checked. Leave `after_run` blank. A fresh start publishes one batch. Each successor runs up to four batches, updating the optimizer and coach between batches. The worker reuses read-only prices and indicator calculations. Each batch still checks its own selected settings on later prices.

The workflow verifies the ledger, new report digests, tests and allowed file changes before publishing. A separate job can dispatch one successor after a successful publication. A stale handoff exits without starting research. The shared queue serializes the research and ML writers. The live scanner remains independent. Each Actions artifact contains the current run's reports. The complete history stays in Git. [The checkpoint](runs/continuous.json) shows published progress and the last run ID.

Set the variable to `false` or remove it to return to a nightly batch of 12. Let the active run finish so it can save its work. To stop immediately, turn the variable off and cancel the active run. Unpublished work will be retried from the last checkpoint.

The 23:00 Europe/London schedule supplies the daily Discord summary and restarts an interrupted chain while enabled. Automated handoffs are silent. Failures stop the immediate chain. The worker waits for new proposals once there are no permitted, untested settings. It never repeats a setting just to stay busy. The number of distinct trade outcomes can be smaller than the number of experiments.
