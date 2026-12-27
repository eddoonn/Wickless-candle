# Wickless autoresearch

This directory runs controlled strategy experiments while protecting production code and execution safeguards.

## Single-branch boundary

- The repository has one durable branch: `main`.
- The nightly workflow records its starting commit and rejects worktree changes outside the audit allowlist.
- Durable research state is limited to `candidate.py`, `incumbent.json`, `results.jsonl`, `attempts.log`, `playbook.md`, `coach_state.json`, and JSON reports under `runs/`.
- `candidate.py` is restored to the neutral production baseline before publication.
- Production code, evaluator code, policy, scoring, tests, risk limits, and execution safeguards remain immutable during experiments.

## Scoring and operation

Nightly runs use the 12-month walk-forward policy from August 2025 through July 2026. The separate production report covers June and July 2026. Candidates must pass every hard gate and beat the incumbent objective. Every experiment appends one ledger record and one attempt row.

After 20 worker attempts the coach reviews search priorities. If all categories would be blocked it rotates the three least explored. When guidance from the automatic coach leaves too few candidates, the planner can reopen untested combinations. It still honors manual exclusions and the ledger. The optimizer ranks up to 512 diversified candidates per batch. The audit records how many were eligible, deferred and reopened. An empty grid fails the job before publication.

The scheduled workflow targets 23:00 Europe/London and normally evaluates 12 diversified candidates. It ranks the least represented parameter families first. The nightly report counts distinct trade outcomes, since different settings can produce identical trades. Each successful run uploads an artifact and commits one validated audit update to `main` before posting to Discord. A manual run can suppress notifications.
