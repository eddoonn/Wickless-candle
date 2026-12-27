"""Run sequential, audited research batches with a bounded GitHub Actions handoff."""

from __future__ import annotations

import json
import os
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import no_wick_research as engine
from autoresearch import evaluator, grid0657, nightly_batch, rolling
from autoresearch.phase1_validation import _cached_fold_loader
from autoresearch.run_experiment import _read_ledger, _write_json_atomic

HERE = Path(__file__).resolve().parent
STATE = "continuous.json"
BATCH_SIZE = 20
MAX_BATCHES = 4


def available(root: Path):
    return nightly_batch.select_proposals(
        root / "results.jsonl", BATCH_SIZE, root / "playbook.md", expanded=True
    )


def ready(root: Path, after: str, run_id: str) -> bool:
    """Called inside the shared concurrency lock, after checking out current main."""
    path = root / "runs" / STATE
    previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    # A scheduled or manual restart may already have taken over the chain.
    if after and previous.get("run_id") != after:
        return False
    if previous.get("run_id") == run_id:
        return False
    return bool(available(root))


def _reuse_indicator(function):
    # Each monthly fold receives the same read-only bar lists. Retain only the
    # latest parameterization per list, with a strong reference to its identity.
    entries = {}

    def cached(bars, *args, **kwargs):
        entry = entries.get(id(bars))
        if entry is None or entry[1] != args or entry[2] != kwargs:
            entry = (bars, args, kwargs, function(bars, *args, **kwargs))
            entries[id(bars)] = entry
        return entry[3]

    return cached


@contextmanager
def shared_inputs():
    """Cache pure indicators only in this single-process research worker."""
    names = ("trend_series", "confirmed_pivots", "atr_series")
    originals = {name: getattr(engine, name) for name in names}
    higher = grid0657.higher_trends
    with _cached_fold_loader(evaluator):
        try:
            grid0657.higher_trends = _reuse_indicator(higher)
            for name, func in originals.items():
                setattr(engine, name, _reuse_indicator(func))
            yield lru_cache(maxsize=1)(rolling.load_forward)
        finally:
            grid0657.higher_trends = higher
            for name, func in originals.items():
                setattr(engine, name, func)


def run(root: Path, argv: list[str], run_id: str, batches: int) -> dict:
    if not 1 <= batches <= MAX_BATCHES or not run_id.isdecimal():
        raise ValueError("Invalid continuous run ID or batch limit")
    ledger = root / "results.jsonl"
    before, _ = _read_ledger(ledger)
    completed = 0
    with shared_inputs() as loader:
        for _ in range(batches):
            if not available(root):
                break
            # Re-plan after every batch using the newly verified ledger and coach.
            code = nightly_batch._run_batch(argv, forward_loader=loader)
            if code:
                raise RuntimeError(f"Batch exited with status {code}")
            completed += 1

    records, digest = _read_ledger(ledger)
    added = records[len(before):]
    if not completed or not completed <= len(added) <= completed * BATCH_SIZE:
        raise RuntimeError("Continuous run made no verifiable progress")
    seen = {nightly_batch.parameter_signature(row["candidate"]["parameters"]) for row in before}
    for row in added:
        signature = nightly_batch.parameter_signature(row["candidate"]["parameters"])
        if signature in seen:
            raise RuntimeError("Repeated settings in continuous research")
        seen.add(signature)
        report = root / "runs" / (row["run_id"] + ".json")
        if evaluator.report_digest(json.loads(report.read_text(encoding="utf-8"))) != row["report_sha256"]:
            raise RuntimeError(f"Report does not match the ledger for {row['run_id']}")

    remaining, pool = nightly_batch._eligible_candidate_points(
        ledger, root / "playbook.md", BATCH_SIZE, expanded=True
    )
    state = {
        "run_id": run_id,
        "updated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "workflow": f"https://github.com/eddoonn/Wickless-candle/actions/runs/{run_id}",
        "batches": completed,
        "tested": len(added),
        "kept": sum(row["status"] == "keep" for row in added),
        "tested_total": sum(row.get("category") != "baseline" for row in records),
        "ledger_records": len(records),
        "ledger_sha256": digest,
        "untested": pool["untested"],
        "continue": bool(remaining),
    }
    _write_json_atomic(root / "runs" / STATE, state)
    return state


if __name__ == "__main__":
    run_id = os.environ["GITHUB_RUN_ID"]
    after = os.environ.get("AFTER_RUN", "")
    if sys.argv[1:] == ["ready"]:
        print("continuous" if ready(HERE, after, run_id) else "idle")
    else:
        # Bound the first run so operators see an early checkpoint. A successor
        # amortizes archive decoding across up to four independently planned batches.
        state = run(HERE, sys.argv[1:], run_id, MAX_BATCHES if after else 1)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            print("advance=" + str(state["continue"]).lower(), file=out)
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            print(f"\n**Continuous research** · {state['tested']} tested · "
                  f"{state['kept']} kept · {state['untested']} untested", file=out)
