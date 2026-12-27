# Wickless autoresearch worker program

You are the worker in a controlled strategy-research loop. Profitability, stability, and reproducibility matter more than raw trade count.

## Setup

1. Run only inside the nightly Actions worktree checked out from `main`.
2. Record the starting commit before changing candidate or audit files.
3. Read the walk-forward policy, playbook, incumbent, and recent attempts before selecting an idea.
4. Never change production code, evaluator code, validation policy, scoring, gates, tests, or workflows during a research run.

## Phase 1 validation

Each nightly batch uses a fixed snapshot of the search history. Start with the 12 monthly Dukascopy folds from August 2025 through July 2026 and extend them with complete Exness months. Keep the previous and current calendar months out of selection. Each fold records a 90-day historical context window, a two-day purge gap, the test month, and a one-day post-test embargo. The deterministic Wickless engine performs no model fitting inside those context windows.

After selection, compare the chosen experiment and production defaults on the reserved Exness history after the embargo. Keep gold separate from FX. Never feed the diagnostic results back into that batch, the coach, the optimizer, or live signals.

The original June and July minimums remain fixed at 10 trades each. Candidates must also pass annual trade, profit-factor, drawdown, concentration, fold-consistency, moving-block bootstrap, and parameter-neighbourhood robustness gates. Multiple-testing risk is recorded as a diagnostic and never used to weaken a gate.

## Attempt loop

Temporarily edit only the literal `candidate.py`, evaluate it with the Phase 1 walk-forward policy, append the report and ledgers, and keep only candidates that pass every gate and beat the incumbent. Phase 2 ranks the bounded untested proposal pool with an exact-profile constrained surrogate, reserves at least 20% of each trained batch for uncertainty-led exploration, and falls back to deterministic diversification until enough comparable observations exist. The optimiser may choose tests but can never promote a candidate or change a gate. Neighbourhood backtests run only after the main candidate passes its base gates. After the batch, restore the neutral production candidate. The workflow verifies the changed-file allowlist before committing one audit update to `main`.

After every 20 cumulative attempts, run the bounded coach. A continuous worker may run up to four batches per checkpoint. Replan from the verified ledger after each batch. Never weaken success criteria or protected execution rules.
