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

## Market history and forward check

The importer converts [Exness ticks](https://get.exness.help/hc/en-us/articles/360021547851-Tick-history) to UTC bid and ask minutes. It uses May through July 2026 only for Exness indicator history. No candle combines providers. Missing prices stay missing. The evaluator requires all 15 minutes of each bar. A failed download, missing weekday outside the New Year and Christmas closures, or invalid price fails the run before publication. Completed months use the Actions cache. The active month downloads again on each run. Raw archives stay out of Git.

The generated policy includes hashes of the search minutes. A new profile forces a fresh production reference and excludes incompatible observations from the optimizer. The worker selects settings before it loads the reserved period. The forward check applies the existing embargo, replays the seven FX pairs and separately reports gold. Its results are diagnostic and never affect research acceptance or the live scanner. Consecutive checks overlap and are not independent evidence. Broker spreads and price differences can change which entries qualify.

Run **Nightly Wickless autoresearch** on `main` with the normal batch mode. Use the silent option to suppress Discord. The Actions summary compares closed trades, net R, profit factor and drawdown. The corresponding `runs/nightly-*.json` contains the candidate parameters, gate decisions, coverage and forward results. A manual **Wickless autoresearch validation** run checks archive access without publishing research.

After 20 worker attempts the coach reviews search priorities. If all categories would be blocked it rotates the three least explored. When guidance from the automatic coach leaves too few candidates, the planner can reopen untested combinations. It still honors manual exclusions and the ledger. The optimizer ranks up to 512 diversified candidates per batch. The audit records how many were eligible, deferred and reopened. An empty grid fails the job before publication.

The scheduled workflow targets 23:00 Europe/London and normally evaluates 12 diversified candidates. It ranks the least represented parameter families first. The nightly report counts distinct trade outcomes, since different settings can produce identical trades. Each successful run uploads an artifact and commits one validated audit update to `main` before posting to Discord. A manual run can suppress notifications.
