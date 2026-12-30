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
from autoresearch import adaptive, cross_feed, evaluator, grid0657, history, nightly_batch, rolling
from autoresearch.attempts import sync_attempts_from_ledger
from autoresearch.phase1_validation import _cached_fold_loader
from autoresearch.run_experiment import _read_ledger, _write_json_atomic

HERE = Path(__file__).resolve().parent
STATE = "continuous.json"
BATCH_SIZE = 20
MAX_BATCHES = 4


def available(root: Path):
    fixed = nightly_batch.select_proposals(
        root / "results.jsonl", BATCH_SIZE, root / "playbook.md", expanded=True
    )
    if fixed:
        return fixed
    return refill(root)


def refill(root):
    path = root / "runs" / "search-policy.json"
    if not path.exists():
        return []
    policy = evaluator.load_policy(path)
    records, _ = _read_ledger(root / "results.jsonl")
    return adaptive.generate(records, policy, root / "playbook.md", 1)


def ready(root: Path, after: str, run_id: str) -> bool:
    """Called inside the shared concurrency lock, after checking out current main."""
    path = root / "runs" / STATE
    previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    # A scheduled or manual restart may already have taken over the chain.
    if after and previous.get("run_id") != after:
        return False
    if previous.get("winner") or previous.get("run_id") == run_id:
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
    runs = root / "runs"
    state_file = runs / STATE
    if state_file.exists() and json.loads(state_file.read_text(encoding="utf8")).get("winner"):
        raise RuntimeError("Research is paused for review of a finalist")
    profile = runs / "search-policy.json"
    active = profile.exists() and evaluator.load_policy(profile).get("research_profile") == grid0657.PROFILE
    before, initial_digest = _read_ledger(ledger)
    size = len(before)
    checkpoint = {"reports": {}, "summaries": []}
    winner = None
    if active:
        sync_attempts_from_ledger(root / "attempts.log", before)
        history.rotate(root)
    completed = 0
    with shared_inputs() as loader, history.writer(ledger, before, initial_digest):
        for _ in range(batches):
            if not available(root):
                break
            # Re-plan after every batch using the newly verified ledger and coach.
            kwargs = {"checkpoint": checkpoint} if active else {}
            code = nightly_batch._run_batch(argv, forward_loader=loader, **kwargs)
            if code:
                raise RuntimeError(f"Batch exited with status {code}")
            completed += 1
            if active:
                winner = adaptive.finalist(checkpoint["summaries"][-1])
                if winner:
                    break
        expected_digest = history.cache_for(ledger)["digest"]

    del before
    records, digest = _read_ledger(ledger)
    if expected_digest != digest or (size and records[size - 1]["record_sha256"] != initial_digest):
        raise RuntimeError("Published ledger differs from the verified worker history")
    added = records[size:]
    if not completed or not completed <= len(added) <= completed * BATCH_SIZE:
        raise RuntimeError("Continuous run made no verifiable progress")
    seen = {nightly_batch.parameter_signature(row["candidate"]["parameters"]) for row in records[:size]}
    if active:
        sync_attempts_from_ledger(root / "attempts.log", records)
        if (set(checkpoint["reports"]) != {row["run_id"] for row in added}
                or len(checkpoint["summaries"]) != completed):
            raise RuntimeError("Missing adaptive reports or batch summaries")
    for row in added:
        signature = nightly_batch.parameter_signature(row["candidate"]["parameters"])
        if signature in seen:
            raise RuntimeError("Repeated settings in continuous research")
        seen.add(signature)
        report = (checkpoint["reports"][row["run_id"]] if active else
                  json.loads((runs / (row["run_id"] + ".json")).read_text(encoding="utf-8")))
        if evaluator.report_digest(report) != row["report_sha256"]:
            raise RuntimeError(f"Report does not match the ledger for {row['run_id']}")

    with history.writer(ledger, records, digest):
        remaining, pool = nightly_batch._eligible_candidate_points(
            ledger, root / "playbook.md", BATCH_SIZE, expanded=True
        )
        can_continue = not winner and bool(remaining or refill(root))
    generated = sum(s["optimizer"]["generated"] for s in checkpoint["summaries"])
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
        "adaptive": active,
        "generated": generated,
        "winner": winner,
        "continue": can_continue,
    }
    if active:
        selection = checkpoint["summaries"][-1].get("research_selection")
        if selection:
            state["research_benchmark"] = selection["after"]
            state["research_picks"] = [
                s["research_selection"]["batch_pick"] for s in checkpoint["summaries"]
                if s["research_selection"]["batch_pick"]
            ]
        if cross_feed.KEY in evaluator.load_policy(profile):
            results = [r["validation"][cross_feed.KEY] for r in added]
            plans = [p for s in checkpoint["summaries"] for p in s["optimizer"]["planned_candidates"]]
            state[cross_feed.KEY] = {
                "seed": cross_feed.SEED_NAME, "tested": len(results),
                "feeds": list(cross_feed.VIEWS),
                "seed_variations": sum(cross_feed.SEED_NAME in p["parents"] for p in plans),
                "positive": sum(y["positive"] for y in results),
                "consistent": sum(y["consistent"] for y in results),
            }
        day = state["updated_at_utc"][:10]
        state["archive"] = f"batches/{day}/{run_id}.json.gz"
        history.store(runs / state["archive"], checkpoint)
    if winner:
        if not any(r["run_id"] == winner["run_id"] and r["status"] == "keep"
                   and r["acceptance_gates"]["passed"] for r in added):
            raise RuntimeError("Finalist not present in the verified ledger")
        _write_json_atomic(runs / "winner.json", {
            "review": winner, "report": checkpoint["reports"][winner["run_id"]],
        })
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
                  f"{state['generated']} generated · {state['kept']} strict improvements · "
                  f"{state['untested']} remaining in the fixed grid", file=out)
            if leader := state.get("research_benchmark"):
                print(f"\nResearch benchmark **{leader['name']}**", file=out)
            if year := state.get(cross_feed.KEY):
                print(f"\n2025 · {year['seed_variations']} variations of {year['seed']} · "
                      f"{year['positive']} net positive across all three feeds · "
                      f"{year['consistent']} passed the calendar consistency checks", file=out)
            if state["winner"]:
                print(f"**Paused for review** · {state['winner']['candidate']} passed validation "
                      "and the later FX check. No live changes.", file=out)
