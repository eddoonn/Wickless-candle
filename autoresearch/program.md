# Wickless autoresearch worker program

You are the worker in a controlled strategy-research loop. Profitability, stability, and reproducibility matter more than raw trade count.

## Setup

1. Run only inside the nightly Actions worktree checked out from `main`.
2. Record the starting commit before changing candidate or audit files.
3. Read the walk-forward policy, playbook, incumbent, and recent attempts before selecting an idea.
4. Never change production code, evaluator code, validation policy, scoring, gates, tests, or workflows during a research run.

## Phase 1 validation

Each nightly batch uses a fixed snapshot of the search history. Start with the 12 monthly Dukascopy folds from August 2025 through July 2026 and extend them with complete Exness months. Keep the previous and current calendar months out of selection. Each fold records a 90-day historical context window, a two-day purge gap, the test month, and a one-day post-test embargo. The deterministic Wickless engine performs no model fitting inside those context windows.

Also replay the full 2025 calendar year on the verified bid and ask inputs. Use the fixed 2025 benchmark as an anchor for new proposals. Compare identical pairs on Exness and Dukascopy, check all seven Exness pairs separately and use the weakest score in the [research comparison](README.md#research-benchmark). Keep overlapping returns separate. Require the calendar consistency check before strict review.

After selection, compare the chosen experiment and production defaults on the reserved Exness history after the embargo. Keep gold separate from FX. Never feed the diagnostic results back into that batch, the coach, the optimizer, or live signals. Only a positive validated improvement with positive later FX results and no ambiguous later exits may pause continuous research for review.

Rolling runs require at least 60 closed trades and at least two in two-thirds of the months, rounded up. June and July count equally with all other months. Keep the original two ten-trade minimums in the historical reference policy. Candidates must also pass profit-factor, drawdown, concentration, fold-consistency, moving-block bootstrap and parameter-neighbourhood gates. Multiple-testing risk remains diagnostic.

Start the rolling grid-0657 study with a control and 19 single changes. Then prioritize untested pairs and triples of those changes within the bounded research grid. The follow-up checks 20 untested neighbours of g0657-0666 before combining settings. Use the same configuration for the selected candidate's forward check.

## Attempt loop

Continuous mode mixes fresh descendants of promising distinct outcomes with wider exploration and the remaining fixed grid. Generate fresh settings within the reviewed research bounds even when the fixed queue is empty. Respect manual category exclusions. Record lineage in the batch summary. Verify all archived and active log segments together before publication.

Temporarily edit only the literal `candidate.py`, evaluate it with the Phase 1 walk-forward policy and append the report and ledgers. Update the [rolling research benchmark](README.md#research-benchmark) using comparable search results before loading reserved prices. Preserve the separate strict `keep` decision for candidates that pass every gate and beat the validation incumbent.

Phase 2 ranks the bounded untested proposal pool with an exact-profile constrained surrogate, reserves at least 20% of each trained batch for uncertainty-led exploration, and falls back to deterministic diversification until enough comparable observations exist. The optimiser may choose tests but can never promote a candidate or change a gate. Neighbourhood backtests run only after the main candidate passes its base gates. After the batch, restore the neutral production candidate. The workflow verifies the changed-file allowlist before committing one audit update to `main`.

After every 20 cumulative attempts, run the bounded coach. A continuous worker may run up to four batches per checkpoint. Replan from the verified ledger after each batch. Never weaken success criteria or protected execution rules.
