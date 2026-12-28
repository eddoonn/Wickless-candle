# Wickless autoresearch

This directory runs controlled strategy experiments while protecting production code and execution safeguards.

## Single-branch boundary

- The repository has one durable branch: `main`.
- The nightly workflow records its starting commit and rejects worktree changes outside the audit allowlist.
- Durable research state is limited to `candidate.py`, `incumbent.json`, `results.jsonl`, `attempts.log`, `playbook.md`, `coach_state.json`, JSON reports under `runs/` and compressed JSON archives under `runs/batches/` and `runs/history/`.
- `candidate.py` is restored to the neutral production baseline before publication.
- Production code, evaluator code, policy, scoring, tests, risk limits, and execution safeguards remain immutable during experiments.

## Scoring and operation

Nightly runs start with the 12 monthly Dukascopy folds in `walk_forward_policy.json`. The generated `runs/search-policy.json` adds monthly Exness folds from August 2026. A December 2026 run searches through October and reserves November and December. The boundary advances monthly. The separate production report and ML training keep their original data policies. Only strict validation requires passing every hard gate and beating the incumbent objective. Every experiment appends one ledger record and one attempt row.

## Grid-0657 study

The rolling search replays grid-0657 once under a new validation profile. It keeps the 50-bar EMA, six-bar slope and half-tick wick tolerance. The next 19 experiments each change one setting. The optimizer then prioritizes the 802 remaining two- and three-setting combinations. Legacy IDs and results stay intact.

- The control uses 2R. Other targets are 1R, 1.25R, 1.5R, 2.5R and 3R. Stops use the signal candle or the most recent confirmed pivot with a one-, three- or five-tick buffer. All existing execution and stop-distance checks still apply.
- H1 or H4 confirmation requires the same EMA direction on the latest completed UTC interval. Incomplete intervals are skipped. London and New York use their existing local clocks independently, so each may include the overlap.
- High and low volatility compare the previous M15 ATR(14) with the mean of the 96 preceding ATR readings, using at least 120% or at most 80%. The consolidation filter requires absolute net movement over the prior 12 bars divided by total movement to reach 0.20 or 0.35.
- At +1R, sell or cover half, move the stop to entry from the next bar, or do both. Partial exits count as one trade with a weighted exit and proportionate costs. A stop at entry still pays slippage. When a stop and profit fill compete on one bar, count the stop first and flag ambiguity. Managed exits require a target above 1R.

For strict validation in rolling runs, at least two-thirds of the months (rounded up) must each have at least two closed trades. With 15 months this means 10 active months, at least 60 total trades and at least 9 profitable months. June and July 2026 still count. Only the original static policies retain separate ten-trade minimums for those months. Profit factor, drawdown, consistency, bootstrap, neighbourhood and other gates stay in place. The live scanner keeps its original rules.

### Follow-up around g0657-0666

The first 822 experiments produced no passing candidate. The highest search return came from [g0657-0666](runs/5e3044e943b5d598.json), which used London hours, a three-tick buffer and a minimum efficiency of 0.20. It failed the drawdown, ambiguous-exit and profitable-month checks. The follow-up tests sensitivity to each setting before testing combinations. The centre was chosen solely by search net R. Reserved prices never determine the grid.

The follow-up keeps the signal-candle stop and half-tick tolerance. It tests slope lookbacks of 5, 6 and 7, efficiency from 0.05 to 0.30 in steps of 0.05, buffers of 1 to 5 ticks, all three session selections, targets from 1R to 3R in quarter-R steps, and all four exit rules where meaningful. Canonical defaults exclude 61 previously tested configurations. The 8,849 new settings start with 20 one-change comparisons. They use the existing gates, optimizer and diagnostic forward check. Thousands of related tests imply considerable selection bias. A high backtest return alone cannot validate a strategy.

Continuous mode now combines this fixed queue with automatically generated proposals.

## Market history and forward check

The importer converts [Exness ticks](https://get.exness.help/hc/en-us/articles/360021547851-Tick-history) to UTC bid and ask minutes. It uses May through July 2026 only for Exness indicator history. No candle combines providers. Missing prices stay missing. The evaluator requires all 15 minutes of each bar. A failed download, missing weekday outside the New Year and Christmas closures, or invalid price fails the run before publication. Completed months use the Actions cache. The active month downloads again on each run. Raw archives stay out of Git.

The generated policy includes hashes of the search minutes. A new profile forces a fresh production reference and excludes incompatible observations from the optimizer. The worker selects settings before it loads the reserved period. The forward check applies the existing embargo, replays the seven FX pairs and separately reports gold. Its results are diagnostic and never affect research acceptance or the live scanner. Consecutive checks overlap and are not independent evidence. Broker spreads and price differences can change which entries qualify.

Run **Nightly Wickless autoresearch** on `main` with the normal batch mode. Use the silent option to suppress Discord. The Actions summary compares closed trades, net R, profit factor and drawdown. The corresponding `runs/nightly-*.json` contains the candidate parameters, gate decisions, coverage and forward results. A manual **Wickless autoresearch validation** run checks archive access without publishing research.

After 20 worker attempts the coach reviews search priorities. If all categories would be blocked it rotates the three least explored. When guidance from the automatic coach leaves too few candidates, the planner can reopen untested combinations. It still honors manual exclusions and the ledger. A standalone nightly run needs eligible grid settings. Continuous mode can generate its entire batch without the fixed grid.

## Continuous research

### Research benchmark

The rolling worker selects the best eligible trade change in each batch and tracks the strongest across the complete ledger, including archived trials with a strict `discard` verdict. Only results from the same production release and validation profile compete. A new period, data hash or policy starts a fresh comparison. Until a qualifying result exists the worker uses the validation incumbent as its reference.

Eligibility requires positive net R after costs and the existing coverage checks. The current policy requires at least 60 trades, at least two trades in two-thirds of the months, at least three pairs and at most 60% of trades from one pair. Every month counts toward the profitable share, including quiet months.

`score = net R × (profitable months / all months) / max(1, drawdown in R)`

The 1R floor limits the advantage of tiny drawdowns. Higher net R, more profitable months, lower drawdown and then more trades break ties in that order. Exact ties retain the earlier trial. For example, a +15.64R result with 9 of 15 profitable months and 4.09R drawdown scores about 2.29. It outranks a losing reference even if it misses the strict 4R limit.

The worker verifies the selected report against its ledger hash and saves [the research benchmark](runs/research-benchmark.json). In the [latest batch](runs/last-batch.json), `research_selection` shows the starting benchmark, the batch pick and the resulting benchmark. The strict ledger status and `incumbent.json` remain independent. Reserved returns never enter either ranking. Research selection cannot change live settings or pause the worker.

### Automatic generation

Each batch reserves the first parent slot for the strongest eligible grid-0657 result on the same release and validation profile. It tries every permitted one- and two-control change within two grid steps, widening the range until it finds one fresh setting or exhausts those combinations. The remaining slots favour fewer failed base gates, higher net R relative to drawdown, then better worst-month returns. Up to 12 distinct parent outcomes must be net positive and meet the total trade minimum. The automatic coach guides the fixed queue. Handwritten exclusions apply throughout.

Normally 12 experiments vary one or two controls of a parent or combine settings from two parents, four explore the wider space and four come from the existing optimizer. If no parents qualify, fresh exploration fills their slots. Once the queue empties, the generator supplies the whole batch. It samples discrete, bounded combinations without replacement, including 0.05R target steps and 0.025 efficiency steps. It rejects redundant defaults, invalid combinations and previously tested parameters. The search is finite. If all permitted configurations are exhausted or blocked, it idles instead of duplicating trials.

The [latest batch](runs/last-batch.json) records each proposal, its parent names and run IDs, results and the selected later check. The checkpoint's `untested` field counts only the original fixed queue. Its `generated` field counts fresh trials from that GitHub run. The generator never reads reserved FX or gold returns.

### Stop and review

The worker freezes the best positive validation pass that beat the incumbent before loading later prices. If there is no such improvement it checks the research pick or, when none qualifies, a diagnostic candidate. A passing improvement must also be positive after costs over closed trades in the reserved FX window with zero ambiguous exits. Gold remains diagnostic. The later check can pause the chain for review. It cannot alter the search scores, incumbent tests or the live scanner. Even a positive later check can have a small sample. Repeated checks on overlapping windows increase selection risk.

When this condition is met, `runs/winner.json` records the full search report and later FX metrics. The worker saves the batch, suppresses successor dispatches and ignores scheduled continuous restarts while `runs/continuous.json` has a winner. Review the candidate before changing that state. Live settings remain separate.

### Storage and operation

Each continuous checkpoint saves full reports keyed by experiment run ID and batch summaries in the gzip JSON file identified by `archive` relative to `runs/`. When either active log reaches 40 MiB, the next worker preserves both logs verbatim in the next numbered `runs/history/*.json.gz` segment. Ledger verification, repeat detection, trial counts and coaching include every segment plus the active logs. A missing segment, mismatched digest or corrupt report stops publication. Older individual JSON reports stay in place.

The public repository can run sequential batches of 20 on a standard GitHub runner. Set the Actions repository variable `WICKLESS_CONTINUOUS_RESEARCH` to `true`, then dispatch **Nightly Wickless autoresearch** on `main` with `continuous` and `silent` checked. Leave `after_run` blank. A fresh start publishes one batch. Each successor runs up to four batches, updating the optimizer and coach between batches. The worker reuses read-only prices and indicator calculations. Each batch still checks its own selected settings on later prices.

The workflow verifies the ledger, new report digests, tests and allowed file changes before publishing. A separate job can dispatch one successor after a successful publication. A stale handoff exits without starting research. The shared queue serializes the research and ML writers. The live scanner remains independent. Each Actions artifact contains the current run's reports. The complete history stays in Git. [The checkpoint](runs/continuous.json) shows published progress and the last run ID.

Set the variable to `false` or remove it to return to a nightly batch of 12. Let the active run finish so it can save its work. To stop immediately, turn the variable off and cancel the active run. Unpublished work will be retried from the last checkpoint.

The 23:00 Europe/London schedule supplies the daily Discord summary and restarts an interrupted chain while enabled. Automated handoffs are silent. Failures stop the immediate chain. The worker waits for new proposals once there are no permitted, untested settings. It never repeats a setting just to stay busy. The number of distinct trade outcomes can be smaller than the number of experiments.
