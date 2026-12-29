"""Compare search outcomes independently of the strict validation decision."""

from __future__ import annotations

import gzip
import json
import math
from pathlib import Path

from autoresearch import cross_feed, evaluator
from autoresearch.behavior import behavior_digest
from autoresearch.phase1_validation import policy_profile_sha256

FILE = "research-benchmark.json"
METHOD = "net-return-times-profitable-month-share-over-drawdown-v1"
COVERAGE = ("minimum_total_trades", "minimum_active_months",
            "minimum_distinct_pairs", "maximum_pair_trade_share")


def rank(row, policy):
    """Only search metrics enter this ordering. A sub-1R dip cannot inflate the score."""
    metrics = row.get("objective", {})
    diagnostics = (row.get("validation") or {}).get("diagnostics", {})
    gates = row.get("acceptance_gates", {}).get("checks", {})
    if not all(gates.get(check) is True for check in COVERAGE):
        return None
    net = metrics.get("total_net_r")
    negative_dd = metrics.get("negative_overall_drawdown_r")
    trades = metrics.get("total_trades")
    months = diagnostics.get("profitable_fold_count")
    count = diagnostics.get("fold_count")
    if not all(isinstance(x, (int, float)) and math.isfinite(x)
               for x in (net, negative_dd, trades, months, count)):
        return None
    if (net <= 0 or negative_dd > 0 or trades < policy["acceptance"]["minimum_total_trades"]
            or count != len(policy["folds"]) or not 0 < months <= count):
        return None
    score = net * (months / count) / max(1.0, -negative_dd)
    if cross_feed.KEY in policy:
        score = cross_feed.score(row["validation"].get(cross_feed.KEY), score)
        if score is None:
            return None
    return (score, net, months, negative_dd, trades)


def _scored(rows, policy):
    profile = policy_profile_sha256(policy)
    for row in rows:
        if (row.get("validation_profile_sha256") != profile
                or row.get("production_release_sha") != policy["production_baseline_sha"]
                or row.get("category") == "baseline" or row.get("effect") != "trade-changed"):
            continue
        if key := rank(row, policy):
            yield row, key


def pick(rows, policy):
    """Include previously discarded trials. Keep the earliest result on exact ties."""
    return max(_scored(rows, policy), key=lambda pair: pair[1], default=(None, None))[0]


def _report(row, runs: Path, checkpoint):
    """Recover the winning report from this worker, a verified snapshot or the original archive."""
    run_id = row["run_id"]
    report = row.get("replay") if row.get("category") == "calendar-replay" else None
    if report is None:
        report = (checkpoint or {}).get("reports", {}).get(run_id)
    if report is None and (runs / FILE).exists():
        saved = json.loads((runs / FILE).read_bytes())
        if saved.get("source_run_id") == run_id:
            report = saved["report"]
    if report is None and (runs / f"{run_id}.json").exists():
        report = json.loads((runs / f"{run_id}.json").read_bytes())
    if report is None:
        # Older ledger records predate the archive index. Only unpack the JSON
        # containing the winning run. No later price metrics enter the ranking.
        for path in sorted((runs / "batches").glob("*/*.json.gz"), reverse=True):
            with gzip.open(path, "rb") as source:
                raw = source.read()
            if run_id.encode() in raw:
                report = json.loads(raw)["reports"].get(run_id)
                if report is not None:
                    break
    if (not report or evaluator.report_digest(report) != row["report_sha256"]
            or report["candidate"] != row["candidate"] or report["objective"] != row["objective"]
            or report["validation"]["profile_sha256"] != row["validation_profile_sha256"]):
        raise ValueError(f"Cannot verify research benchmark {run_id}")
    return report


def snapshot(records, policy, runs, reference, checkpoint=None):
    """Rebuild from comparable results, including rows saved before this selection rule."""
    winner = pick(records, policy)
    old = rank(reference, policy)
    new = rank(winner, policy) if winner else None
    if old and (not new or old >= new):
        winner, new = None, old
    if winner is None:
        report = reference
        source_id = None
    else:
        report = _report(winner, runs, checkpoint)
        source_id = winner["run_id"]
    if (report["validation"]["profile_sha256"] != policy_profile_sha256(policy)
            or report["production_baseline_sha"] != policy["production_baseline_sha"]
            or rank(report, policy) != new):
        raise ValueError("Research benchmark has incompatible search metrics or profile")
    return {
        "schema_version": 1, "method": policy.get(cross_feed.KEY, {}).get("method", METHOD),
        "role": "research-only",
        "calendar_replay": bool(winner and winner.get("category") == "calendar-replay"),
        "name": report["candidate"]["name"], "source_run_id": source_id,
        "score": new[0] if new else None, "report": report,
        "validation_profile_sha256": report["validation"]["profile_sha256"],
        "report_sha256": evaluator.report_digest(report),
    }


def summary(report):
    return {
        "name": report["candidate"]["name"],
        "description": report["candidate"]["description"],
        "parameters": report["candidate"]["parameters"],
        "behavior_sha256": behavior_digest(report),
        "overall": report["overall"],
        "folds": {name: value["metrics"] for name, value in report["folds"].items()},
        "acceptance_gates": report["acceptance_gates"],
        "objective": report["objective"],
        "validation": report.get("validation"),
    }


def compact(snapshot):
    return {k: snapshot[k] for k in ("name", "method", "score", "source_run_id", "role")}


def selection(outputs, policy, starting, ending):
    """Record research decisions separately from the immutable strict ledger verdicts."""
    scored = list(_scored(outputs, policy))
    selected = max(scored, key=lambda pair: pair[1], default=(None, None))[0]
    scores = {row["run_id"]: key[0] for row, key in scored}
    for row in outputs:
        row["research_score"] = scores.get(row["run_id"])
        row["research_pick"] = row is selected
        row["new_research_benchmark"] = row["run_id"] == ending["source_run_id"]
    return {
        "before": compact(starting), "after": compact(ending),
        "batch_pick": selected["candidate"] if selected else None,
        "changed": starting["source_run_id"] != ending["source_run_id"],
        "eligible": len(scored),
    }


def decision(summary):
    result = summary["research_selection"]
    action = "New research benchmark" if result["changed"] else "Retained research benchmark"
    score = result["after"]["score"]
    label = f"score {score:.3f}" if score is not None else "waiting for an eligible result"
    return f"{action} **{result['after']['name']}** ({label}). Live settings unchanged."
