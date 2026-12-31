"""Independent eToro search. No execution code, credentials, or other feeds."""
from __future__ import annotations

import hashlib
import json
import os
import random
import statistics
from pathlib import Path
from types import SimpleNamespace

from autoresearch import adaptive, calendar_data as cal, continuous, cross_feed, evaluator
from autoresearch.phase1_validation import (
    multiple_testing_diagnostic, neighbour_parameter_sets, validation_diagnostics,
)

ROOT = Path(".runtime-data/etoro")
HERE = Path(__file__).parent
OUT = HERE / "etoro"
FEED = "eToro"
SEEDS = json.loads((HERE / "etoro_seeds.json").read_bytes())
BENCHMARK = "adapt-bbe0cbc8c130aea6"
BOOTSTRAP = {"bootstrap_samples": 2000, "bootstrap_block_size": 3, "confidence_level": 0.9}


def issues(m, d):
    checks = {
        "positive year": m["net_r"] > 0,
        "positive first seven months": m["early_net_r"] > 0,
        "7 profitable months": m["profitable_months"] >= 7,
        "8 active months": m["active_months"] >= 8,
        "48 trades": m["trades"] >= 48,
        "3 pairs": m["distinct_pairs"] >= 3,
        "pair share <= 60%": m["max_pair_share"] <= 0.60,
        "no ambiguous exits": m["ambiguous_exits"] == 0,
        "drawdown <= 4R": m["drawdown_r"] <= 4,
        "profit factor >= 1.5": m["profit_factor"] is None or m["profit_factor"] >= 1.5,
        "single month share <= 35%": d["largest_profitable_fold_share"] <= 0.35,
        "worst rolling quarter >= -2R": d["worst_rolling_three_fold_net_r"] >= -2,
        "bootstrap positive >= 80%": d["bootstrap"]["probability_mean_positive"] >= 0.8,
        "bootstrap lower bound >= -0.25R": d["bootstrap"]["mean_fold_net_r_lower"] >= -0.25,
    }
    return [label for label, passed in checks.items() if not passed]


def rank(row):
    m = row["metrics"]
    # Never require as many trades as a losing benchmark, or let an empty
    # sample outrank an adequately sampled profitable strategy.
    return (not row["issues"], m["net_r"] > 0 and m["trades"] >= 48 and m["active_months"] >= 8,
            m["net_r"] > 0, m["profitable_months"], m["net_r"] - m["drawdown_r"], m["net_r"])


def proposals(records, count=80):
    seen = {adaptive.fingerprint(row["parameters"]) for row in records}
    chosen = []

    def offer(parameters, parent=None, name=None):
        p = evaluator.validate_parameters(parameters)
        identity = adaptive.fingerprint(p)
        if identity in seen:
            return False
        seen.add(identity)
        encoded = json.dumps(p, sort_keys=True, separators=(",", ":")).encode()
        chosen.append({"parameters": p, "parent": parent,
                       "name": name or "etoro-" + hashlib.sha256(encoded).hexdigest()[:16]})
        return True

    for name, p in [*SEEDS.items(), ("production-baseline", {})]:
        offer(p, name=name)
        if len(chosen) == count:
            return chosen
    elite = []
    for row in sorted(records, key=rank, reverse=True):
        if row["parameters"] and all(row["signature"] != prior["signature"] for prior in elite):
            elite.append(row)
        if len(elite) == 8:
            break
    if not elite:
        elite = [{"parameters": SEEDS[BENCHMARK], "name": BENCHMARK}]
    for i, row in enumerate(elite):
        quota = max(1, round(count * (0.40 if i == 0 or len(elite) == 1 else 0.4 / (len(elite)-1))))
        for p in adaptive._leader_variants(row["parameters"], triples=True):
            if offer(p, row["name"]):
                quota -= 1
            if len(chosen) == count:
                return chosen
            if quota == 0:
                break
    for p in adaptive._explore(random.Random(f"etoro-2025:{len(records)}"), set()):
        offer(p)
        if len(chosen) == count:
            break
    if not chosen:
        raise RuntimeError("Review exhausted research space")
    return chosen


def evaluate(row, hashes, trials):
    def simulate(params):
        return cross_feed._trades(FEED, {"hashes": {FEED: hashes}}, ROOT, params)

    trades = simulate(row["parameters"])
    metrics = cross_feed._metrics(trades)
    d = validation_diagnostics(metrics["monthly_net_r"], phase1=BOOTSTRAP)
    failed = issues(metrics, d)
    neighbours = []
    if not failed and row["parameters"]:
        variants = neighbour_parameter_sets(evaluator, SimpleNamespace(parameters=row["parameters"]), 4)
        for p in variants:
            neighbours.append(cross_feed._metrics(simulate(p))["net_r"])
        if (not neighbours or statistics.median(neighbours) <= 0
                or 2 * sum(net > 0 for net in neighbours) < len(neighbours)):
            failed.append("neighbourhood robustness")
    outcomes = [{k: v for k, v in trade.items() if k != "order_id"} for trade in trades]
    signature = hashlib.sha256(json.dumps(outcomes, sort_keys=True).encode()).hexdigest()
    return {**row, "metrics": metrics, "issues": failed, "signature": signature,
            "neighbour_net_r": neighbours, "bootstrap": d["bootstrap"],
            "selection": multiple_testing_diagnostic(d["bootstrap"]["probability_mean_positive"],
                                                      prior_trials=trials)}


def run(count=80):
    manifest = json.loads((ROOT / "manifest.json").read_bytes())
    if sorted(manifest) != list(cal.FULL):
        raise ValueError("Incomplete eToro universe")
    hashes = {key: row["sha256"] for key, row in manifest.items()}
    OUT.mkdir(exist_ok=True)
    pin = OUT / "coverage.json"
    if pin.exists() and json.loads(pin.read_bytes()) != manifest:
        raise ValueError("History changed. Start a new research profile before comparing results.")
    pin.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    # Bound each individual file as the search grows across thousands of batches.
    records = [json.loads(x) for path in sorted(OUT.glob("results-*.jsonl"))
               for x in path.read_bytes().splitlines()]
    ledger = OUT / f"results-{len(records) // 8000:06d}.jsonl"
    batch = proposals(records, count)
    with continuous.shared_inputs(), ledger.open("a", encoding="utf8") as stream:
        for row in batch:
            result = evaluate(row, hashes, len(records))
            stream.write(json.dumps(result, sort_keys=True, allow_nan=False) + "\n")
            records.append(result)
    leaders = []
    for row in sorted(records, key=rank, reverse=True):
        if all(row["signature"] != other["signature"] for other in leaders):
            leaders.append(row)
        if len(leaders) == 10:
            break
    summary = {"run_id": os.environ["GITHUB_RUN_ID"], "trials": len(records),
               "distinct_outcomes": len({r["signature"] for r in records}),
               "profitable": sum(r["metrics"]["net_r"] > 0 for r in records),
               "passed_2025": sum(not r["issues"] for r in records),
               "benchmark": next(r for r in records if r["name"] == BENCHMARK), "leaders": leaders,
               "status": "2025 search only. Independent forward validation required. No deployment."}
    (OUT / "leaderboard.json").write_text(json.dumps(summary, indent=2) + "\n")
    report = ["# eToro 2025 research", "", summary["status"], "",
              f"{len(records)} trials, {summary['profitable']} profitable, {summary['passed_2025']} passed the 2025 screen.",
              "", "Strategy | Trades | Net R | Drawdown R | Profitable months | Outstanding checks",
              "---|---:|---:|---:|---:|---"]
    for r in leaders:
        m = r["metrics"]
        report.append(f"{r['name']} | {m['trades']} | {m['net_r']:+.2f} | {m['drawdown_r']:.2f} | "
                      f"{m['profitable_months']}/12 | {', '.join(r['issues']) or 'Forward validation'}")
    report.extend(["", "## Monthly net R", "", "Month | " + " | ".join(r["name"] for r in leaders[:4]),
                   "---" + "|---:" * len(leaders[:4])])
    for i in range(12):
        report.append(f"2025-{i+1:02d} | " + " | ".join(
            f"{r['metrics']['monthly_net_r'][i]:+.2f}" for r in leaders[:4]))
    markdown = "\n".join(report) + "\n"
    (OUT / "README.md").write_text(markdown, encoding="utf8")
    print(markdown)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf8") as stream:
            stream.write(markdown)


if __name__ == "__main__":
    run()
