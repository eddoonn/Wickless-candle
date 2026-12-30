#!/usr/bin/env python3
"""Run a deterministic, diversified, profitability-first experiment batch."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import time as time_module
import urllib.error
import urllib.request
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from pprint import pformat
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from autoresearch import adaptive, cross_feed, evaluator, grid0657, research_benchmark
from autoresearch.attempts import idea_category, parameter_categories, read_attempts
from autoresearch.coach import COACH_MARKER, playbook_guidance, run_coach_if_due
from autoresearch.evaluator import load_candidate, load_policy, objective_tuple
from autoresearch.phase2_optimizer import CandidatePoint, select_with_surrogate
from autoresearch.phase1_validation import _cached_fold_loader
from autoresearch import rolling
from autoresearch.run_experiment import (
    _read_ledger,
    _write_json_atomic,
    main as run_experiment,
)


UTC = timezone.utc
LONDON = ZoneInfo("Europe/London")
HERE = Path(__file__).resolve().parent
REPOSITORY_URL = "https://github.com/eddoonn/Wickless-candle"
RESULTS_BRANCH = "main"
LOCKED_SESSION_PARAMETERS = frozenset({"use_session", "session_start", "session_end"})


@dataclass(frozen=True)
class Proposal:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class BatchPlan:
    proposals: list[Proposal]
    optimizer: dict[str, Any]


# Values intentionally exclude the reviewed defaults. London and New York clocks
# are fixed production policy and therefore never appear on the candidate surface.
SEARCH_VALUES: tuple[tuple[str, tuple[Any, ...]], ...] = (
    ("minimum_body_ratio", (0.82, 0.78, 0.84, 0.76, 0.86, 0.74)),
    ("minimum_range_atr", (0.52, 0.48, 0.56, 0.44, 0.60, 0.40)),
    ("maximum_range_atr", (1.90, 2.10, 1.80, 2.20)),
    ("close_location_fraction", (0.09, 0.11, 0.08, 0.12)),
    ("ema_length", (45, 55, 40, 60, 35, 65)),
    ("ema_slope_lookback", (4, 6, 3, 7, 2, 8)),
    ("trend_filter", ("none",)),
    ("tolerance_ticks", (1.5, 1.0, 0.5)),
    ("maximum_wick_ticks", (1.75, 1.50, 1.25)),
)


# Alternative entry models need coherent supporting parameters. Keeping these as
# curated bundles avoids spending runs on settings that cannot affect signal-close.
CURATED_ENTRY_PROPOSALS: tuple[dict[str, Any], ...] = (
    {
        "entry_model": "zone_reclaim",
        "expiry_bars": 2,
        "origin_zone_atr_fraction": 0.08,
        "reclaim_buffer_ticks": 0,
        "maximum_entry_displacement_atr": 0.20,
    },
    {
        "entry_model": "zone_reclaim",
        "expiry_bars": 4,
        "origin_zone_atr_fraction": 0.12,
        "reclaim_buffer_ticks": 1,
        "maximum_entry_displacement_atr": 0.30,
    },
    {
        "entry_model": "zone_reclaim",
        "expiry_bars": 6,
        "origin_zone_atr_fraction": 0.16,
        "reclaim_buffer_ticks": 1,
        "maximum_entry_displacement_atr": 0.34,
    },
    {
        "entry_model": "zone_reclaim",
        "expiry_bars": 3,
        "origin_zone_atr_fraction": 0.10,
        "reclaim_buffer_ticks": 2,
        "invalidate_on_trend_change": False,
    },
    {
        "entry_model": "origin_limit",
        "expiry_bars": 2,
        "origin_zone_atr_fraction": 0.08,
        "origin_zone_minimum_ticks": 1,
    },
    {
        "entry_model": "origin_limit",
        "expiry_bars": 4,
        "origin_zone_atr_fraction": 0.12,
        "origin_zone_minimum_ticks": 2,
    },
    {
        "entry_model": "origin_limit",
        "expiry_bars": 6,
        "origin_zone_atr_fraction": 0.16,
        "origin_zone_minimum_ticks": 2,
    },
    {
        "entry_model": "origin_limit",
        "expiry_bars": 3,
        "origin_zone_atr_fraction": 0.10,
        "origin_zone_minimum_ticks": 3,
        "invalidate_on_trend_change": False,
    },
)


def parameter_signature(parameters: dict[str, Any]) -> str:
    return json.dumps(parameters, sort_keys=True, separators=(",", ":"))


def proposal_family(parameters: dict[str, Any]) -> str:
    return "+".join(sorted(parameters))


def proposal_space() -> list[Proposal]:
    """Return stable meaningful single, paired, and curated entry-model tests."""

    raw: list[dict[str, Any]] = []
    for key, values in SEARCH_VALUES:
        raw.extend({key: value} for value in values)
    for left_index, (left_key, left_values) in enumerate(SEARCH_VALUES):
        for right_key, right_values in SEARCH_VALUES[left_index + 1 :]:
            for left_value in left_values:
                for right_value in right_values:
                    raw.append({left_key: left_value, right_key: right_value})
    raw.extend(dict(parameters) for parameters in CURATED_ENTRY_PROPOSALS)

    # Append new families so the historical grid IDs keep their meanings.
    # Compare close strength and impulse size under shorter and longer trends,
    # including the alternative entry models. Risk and session rules stay fixed.
    for entry in ({}, *CURATED_ENTRY_PROPOSALS):
        for length in (20, 35, 65, 100, 150, 200):
            for slope in (2, 4, 8, 12, 16):
                for minimum in (0.4, 0.6, 0.8, 1.0):
                    for close in (0.05, 0.08, 0.12, 0.15):
                        raw.append({
                            **entry, "ema_length": length, "ema_slope_lookback": slope,
                            "minimum_range_atr": minimum, "close_location_fraction": close,
                        })
    # Also compare entry rules at the default trend horizon. These remain
    # available while the coach pauses changes to the trend filter.
    for entry in CURATED_ENTRY_PROPOSALS:
        for minimum in (0.4, 0.6, 0.8, 1.0):
            for close in (0.05, 0.08, 0.12, 0.15):
                raw.append({**entry, "minimum_range_atr": minimum, "close_location_fraction": close})

    proposals: list[Proposal] = []
    seen: set[str] = set()
    for parameters in raw:
        if LOCKED_SESSION_PARAMETERS.intersection(parameters):
            raise RuntimeError("Locked production session parameter reached proposal space")
        signature = parameter_signature(parameters)
        if signature in seen:
            continue
        seen.add(signature)
        detail = ", ".join(f"{key}={value}" for key, value in parameters.items())
        if "entry_model" in parameters and "minimum_range_atr" in parameters:
            detail = (
                f"{parameters['entry_model']} with {parameters['expiry_bars']}-bar expiry, "
                f"EMA({parameters.get('ema_length', 50)}), slope {parameters.get('ema_slope_lookback', 5)}, "
                f"minimum range {parameters['minimum_range_atr']} ATR and "
                f"close distance {parameters['close_location_fraction']}"
            )
        proposals.append(
            Proposal(
                name=f"grid-{len(proposals) + 1:04d}",
                description=f"Controlled test of {detail} against production defaults.",
                parameters=parameters,
            )
        )
    if proposals[656].parameters != grid0657.ANCHOR:
        raise RuntimeError("grid-0657 no longer matches the reviewed control")
    for i, parameters in enumerate(grid0657.study_parameters()):
        changes = ", ".join(f"{k}={v}" for k, v in parameters.items() if k not in grid0657.SEED)
        proposals.append(Proposal(
            name=f"g0657-{i:04d}" if i else "grid-0657-replay",
            description=f"Grid-0657 with {changes}." if i else "Replay grid-0657 unchanged.",
            parameters=parameters,
        ))
    for i, (parameters, distance) in enumerate(grid0657.refinements(), 1):
        changes = ", ".join(f"{k}={v}" for k, v in parameters.items() if grid0657.SEED.get(k) != v)
        prefix = "near" if distance == 1 else "ref"
        proposals.append(Proposal(
            name=f"g0657-{prefix}-{i:04d}",
            description=f"Grid-0657 with {changes}.",
            parameters=parameters,
        ))
    return proposals


def _study_stage(proposal: Proposal) -> str:
    if proposal.name.startswith("g0657-near-"):
        return "neighbours"
    if proposal.name.startswith("g0657-ref-"):
        return "refinements"
    if len(proposal.parameters) <= len(grid0657.SEED) + 1:
        return "controls"
    return "combinations"


def tested_signatures(ledger: Path) -> set[str]:
    records, _ = _read_ledger(ledger)
    return {
        parameter_signature(record["candidate"]["parameters"])
        for record in records
    }


def _round_robin_families(
    rows: Iterable[tuple[int, int, Proposal]],
) -> list[tuple[int, int, Proposal]]:
    """Interleave parameter families while preserving rank and stable order."""

    by_rank: dict[int, dict[str, deque[tuple[int, int, Proposal]]]] = defaultdict(
        lambda: defaultdict(deque)
    )
    family_first_index: dict[tuple[int, str], int] = {}
    for rank, original_index, proposal in rows:
        family = proposal_family(proposal.parameters)
        by_rank[rank][family].append((rank, original_index, proposal))
        family_first_index.setdefault((rank, family), original_index)

    ordered: list[tuple[int, int, Proposal]] = []
    for rank in sorted(by_rank):
        families = sorted(
            by_rank[rank], key=lambda family: family_first_index[(rank, family)]
        )
        while any(by_rank[rank][family] for family in families):
            for family in families:
                bucket = by_rank[rank][family]
                if bucket:
                    ordered.append(bucket.popleft())
    return ordered


def select_proposals(
    ledger: Path,
    batch_size: int,
    playbook: Path = HERE / "playbook.md",
    *, expanded: bool = False,
) -> list[Proposal]:
    """Select a diverse batch while respecting tried signatures and the playbook."""

    eligible, _ = _eligible_candidate_points(ledger, playbook, batch_size, expanded=expanded)
    return _diversify(eligible, batch_size)


def _diversify(
    eligible: list[tuple[Proposal, CandidatePoint]], batch_size: int,
) -> list[Proposal]:
    category_rows: dict[str, list[tuple[int, int, Proposal]]] = defaultdict(list)

    for proposal, point in eligible:
        category_rows[point.category].append(
            (point.priority_rank, point.original_index, proposal)
        )

    queues = {
        category: deque(_round_robin_families(rows))
        for category, rows in category_rows.items()
    }
    category_order = sorted(
        queues,
        key=lambda category: (
            min(row[0] for row in category_rows[category]),
            min(row[1] for row in category_rows[category]),
            category,
        ),
    )

    selected: list[Proposal] = []
    while len(selected) < batch_size and any(queues.values()):
        progressed = False
        for category in category_order:
            if len(selected) >= batch_size:
                break
            queue = queues[category]
            if not queue:
                continue
            _, _, proposal = queue.popleft()
            selected.append(proposal)
            progressed = True
        if not progressed:
            break
    return selected


def _eligible_candidate_points(
    ledger: Path,
    playbook: Path,
    batch_size: int,
    *, expanded: bool = False,
) -> tuple[list[tuple[Proposal, CandidatePoint]], dict[str, Any]]:
    tested = tested_signatures(ledger)
    priorities, blocked = playbook_guidance(playbook)
    priority_order = {category: index for index, category in enumerate(priorities)}
    eligible: list[tuple[Proposal, CandidatePoint]] = []
    deferred: list[tuple[Proposal, CandidatePoint]] = []
    auto = playbook.exists() and COACH_MARKER in playbook.read_text(encoding="utf-8").splitlines()
    for original_index, proposal in enumerate(proposal_space()):
        params = proposal.parameters
        if "research_track" in params and not expanded:
            continue
        if parameter_signature(params) in tested:
            continue
        # Don't spend optimizer slots on inactive EMA settings or combinations
        # of two opening-wick limits. Retain historical IDs in the full grid.
        if params.get("trend_filter") == "none" and (
            "ema_length" in params or "ema_slope_lookback" in params
        ):
            continue
        if "maximum_wick_ticks" in params and "tolerance_ticks" in params:
            continue
        categories = parameter_categories(proposal.parameters)
        ranks = [priority_order[category] for category in categories if category in priority_order]
        priority_rank = min(ranks) if ranks else len(priority_order)
        paused = bool(blocked.intersection(categories))
        if auto and "research_track" in params and _study_stage(proposal) in ("controls", "neighbours"):
            paused = False  # finish each set of single-change comparisons first
        (deferred if paused else eligible).append(
            (
                proposal,
                CandidatePoint(
                    name=proposal.name,
                    parameters=proposal.parameters,
                    category=idea_category(proposal.parameters),
                    priority_rank=len(priority_order) + 1 if paused else priority_rank,
                    original_index=original_index,
                ),
            )
        )
    # Only the automatic coach may release its own pauses. A hand-written
    # playbook remains a hard constraint even when nothing is left to test.
    recovered = 0
    if len(eligible) < batch_size and deferred and auto:
        recovered = len(deferred)
        eligible.extend(deferred)
    elif expanded and auto and sum("research_track" in p.parameters for p, _ in eligible) < batch_size:
        resumed = [row for row in deferred if "research_track" in row[0].parameters]
        recovered = len(resumed)
        eligible.extend(resumed)
    return eligible, {
        "untested": len(eligible) + len(deferred) - recovered,
        "deferred_by_coach_or_playbook": len(deferred),
        "reopened_by_coach": recovered,
    }


def plan_proposals(
    ledger: Path,
    batch_size: int,
    playbook: Path,
    *,
    policy: dict[str, Any],
    incumbent_objective: dict[str, Any] | None,
    optimizer_policy: dict[str, Any] | None,
    adaptive_search: bool = False,
    replays=(),
) -> BatchPlan:
    """Use Phase 2 when trained; otherwise preserve diversified selection."""

    expanded = policy.get("research_profile") == grid0657.PROFILE
    eligible, pool = _eligible_candidate_points(ledger, playbook, batch_size, expanded=expanded)
    study = [(p, point) for p, point in eligible if "research_track" in p.parameters]
    initial = []
    for stage in ("controls", "combinations", "neighbours", "refinements"):
        group = [(p, point) for p, point in study if _study_stage(p) == stage]
        if group:
            eligible = group
            if stage in ("controls", "neighbours"):
                initial = [p for p, _ in group]
            break
    if expanded and adaptive_search:
        # Keep sampling the existing queue alongside fresh descendants. A
        # depleted static grid leaves all slots for adaptive generation.
        records, _ = _read_ledger(ledger)
        quota = min(len(eligible), batch_size // 5)
        shortlist = _diversify(eligible, 48) if quota else []
        by_name = {p.name: point for p, point in eligible}
        scored, diagnostics = [], {}
        if shortlist and incumbent_objective is not None:
            scored, diagnostics = select_with_surrogate(
                [by_name[p.name] for p in shortlist], records, incumbent_objective,
                policy, quota, optimizer_policy,
            )
        fixed = {p.name: p for p in shortlist}
        selected = [fixed[s.candidate.name] for s in scored] if scored else shortlist[:quota]
        pool_records = [*records, *replays] if replays else records
        fresh = adaptive.generate(pool_records, policy, playbook, batch_size - len(selected),
                                  reserved=[p.parameters for p in selected])
        planned = [
            Proposal(row["name"], "Adaptive " + row["selection"] + " from "
                     + (", ".join(row["parents"]) or "the bounded search space") + ".",
                     row["parameters"])
            for row in fresh
        ] + selected
        if not planned:
            raise RuntimeError("No permitted untested adaptive proposals")
        exploration = sum(not row["parents"] for row in fresh)
        return BatchPlan(proposals=planned, optimizer={
            **pool, "schema_version": 1, "mode": "adaptive", "grid_optimizer": diagnostics,
            "generated": len(fresh), "from_grid": len(selected),
            "explore_count": exploration, "exploit_count": len(fresh) - exploration,
            "planned_candidates": fresh + [
                {"name": p.name, "parameters": p.parameters, "selection": "grid",
                 "parents": [], "parent_run_ids": []} for p in selected
            ],
        })
    if not eligible:
        raise RuntimeError(
            "No eligible untested proposals. "
            f"Untested: {pool['untested']}. Check the playbook or expand the reviewed grid."
        )
    # Bound the cost of ranking as the ledger grows. Sample across families
    # first so groups at the end of the grid also reach the optimizer.
    shortlist = _diversify(eligible, 512)
    points = {proposal.name: point for proposal, point in eligible}
    fallback = shortlist[:batch_size]
    records, _ = _read_ledger(ledger)
    scored = []
    diagnostics: dict[str, Any]
    if initial:
        fallback = initial[:batch_size]
        diagnostics = {
            "schema_version": 1, "model_version": "phase2-constrained-kernel-v1",
            "mode": f"grid-0657-{stage}", "observations": 0,
            "candidate_pool": len(initial), "exploit_count": 0,
            "explore_count": len(fallback), "selected": [],
            "reason": "Isolate each change before combining settings.",
        }
    elif incumbent_objective is None:
        diagnostics = {
            "schema_version": 1,
            "model_version": "phase2-constrained-kernel-v1",
            "mode": "diversified-fallback",
            "observations": 0,
            "candidate_pool": len(shortlist),
            "reason": "incumbent objective is unavailable",
            "exploit_count": 0,
            "explore_count": len(fallback),
            "selected": [],
        }
    else:
        scored, diagnostics = select_with_surrogate(
            [points[proposal.name] for proposal in shortlist],
            records,
            incumbent_objective,
            policy,
            batch_size,
            optimizer_policy,
        )
    if scored:
        proposals_by_name = {proposal.name: proposal for proposal, _ in eligible}
        planned = [proposals_by_name[row.candidate.name] for row in scored]
    else:
        planned = fallback
    diagnostics = dict(diagnostics)
    diagnostics.update(pool, eligible_before_shortlist=len(eligible))
    diagnostics["planned_candidates"] = [
        {
            "name": proposal.name,
            "parameters": proposal.parameters,
            "selection": (
                next(
                    (
                        row.selection
                        for row in scored
                        if row.candidate.name == proposal.name
                    ),
                    "control" if initial else "diversified",
                )
            ),
        }
        for proposal in planned
    ]
    return BatchPlan(proposals=planned, optimizer=diagnostics)


def render_candidate(proposal: Proposal) -> str:
    payload = {
        "name": proposal.name,
        "description": proposal.description,
        "parameters": proposal.parameters,
    }
    return (
        '"""The only strategy file an autoresearch agent may edit."""\n\n'
        f"CANDIDATE = {pformat(payload, sort_dicts=False, width=88)}\n"
    )


def write_candidate(path: Path, proposal: Proposal) -> None:
    path.write_text(render_candidate(proposal), encoding="utf-8")
    load_candidate(path)


def git_commit(message: str, paths: list[Path]) -> str:
    root = HERE.parent
    relative = [str(path.relative_to(root)) for path in paths if path.exists()]
    if relative:
        subprocess.run(["git", "add", "--", *relative], cwd=root, check=True)
    changed = subprocess.run(
        ["git", "diff", "--cached", "--quiet"], cwd=root
    ).returncode
    if changed:
        subprocess.run(["git", "commit", "-m", message], cwd=root, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def post_discord(message: str, webhook: str | None = None, attempts: int = 3) -> bool:
    """Post with bounded retries; research results remain durable before delivery."""

    target = webhook or os.getenv("DISCORD_WEBHOOK_URL")
    if not target:
        return False
    payload = json.dumps(
        {"content": message, "allowed_mentions": {"parse": []}}
    ).encode("utf-8")
    for attempt in range(1, attempts + 1):
        request = urllib.request.Request(
            target,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "wickless-autoresearch/2",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                if response.status not in {200, 204}:
                    raise RuntimeError(f"Discord returned HTTP {response.status}")
            return True
        except (urllib.error.HTTPError, urllib.error.URLError, RuntimeError):
            if attempt == attempts:
                raise
            time_module.sleep(2 ** (attempt - 1))
    return False


def _metric(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:+.2f}R"


def _best_test_rank(
    output: dict[str, Any], policy: dict[str, Any]
) -> tuple[Any, ...]:
    """Rank diagnostic tests by gate progress before the profit objective."""

    checks = output.get("acceptance_gates", {}).get("checks", {})
    passed_gates = sum(bool(value) for value in checks.values())
    fold_trade_floor = min(
        int(value["trades"]) for value in output["folds"].values()
    )
    total_trades = int(output["overall"]["trades"])
    return (
        passed_gates,
        fold_trade_floor,
        total_trades,
        objective_tuple(output, policy),
    )


def select_best_experiment(
    outputs: list[dict[str, Any]], policy: dict[str, Any]
) -> dict[str, Any] | None:
    """Prefer the rolling research pick, with a diagnostic fallback for weak batches."""

    trade_changed = [
        output for output in outputs if output.get("effect") == "trade-changed"
    ]
    if not trade_changed:
        return None
    if policy.get("research_profile") == grid0657.PROFILE:
        selected = research_benchmark.pick(trade_changed, policy)
        if selected:
            return selected
    return max(
        trade_changed,
        key=lambda output: _best_test_rank(output, policy),
    )


def _name(result: dict[str, Any]) -> str:
    return str(result.get("name") or result.get("candidate") or "unknown")


def _parameter_line(result: dict[str, Any]) -> str:
    parameters = result.get("parameters", {})
    if not parameters:
        return "Parameters: production defaults"
    rendered = ", ".join(f"{key}={value}" for key, value in parameters.items())
    return f"Parameters: `{rendered}`"


def _result_lines(label: str, result: dict[str, Any]) -> tuple[str, str, str, str]:
    folds = result["folds"]
    overall = result["overall"]
    if "minimum_active_months" in result.get("acceptance_gates", {}).get("checks", {}):
        active = sum(row["trades"] >= 2 for row in folds.values())
        profitable = sum(row["net_r"] > 0 for row in folds.values())
        return (
            f"**{label} — {_name(result)}**",
            f"{active}/{len(folds)} months with at least two trades",
            f"{profitable}/{len(folds)} profitable months",
            f"{overall['trades']} trades, {_metric(overall['net_r'])}, "
            f"drawdown {overall['maximum_drawdown_r']:.2f}R",
        )
    return (
        f"**{label} — {_name(result)}**",
        (
            f"June: {folds['june_2026']['trades']} trades, "
            f"{_metric(folds['june_2026']['net_r'])}"
        ),
        (
            f"July: {folds['july_2026']['trades']} trades, "
            f"{_metric(folds['july_2026']['net_r'])}"
        ),
        (
            f"Overall: {overall['trades']} trades, "
            f"{_metric(overall['net_r'])}, "
            f"drawdown {overall['maximum_drawdown_r']:.2f}R"
        ),
    )


def _delta_line(benchmark: dict[str, Any], best: dict[str, Any]) -> str:
    benchmark_folds = benchmark["folds"]
    best_folds = best["folds"]
    if "minimum_active_months" in best.get("acceptance_gates", {}).get("checks", {}):
        return f"Net change vs benchmark {_metric(best['overall']['net_r'] - benchmark['overall']['net_r'])}"
    return (
        "Δ vs benchmark: "
        f"June {_metric(best_folds['june_2026']['net_r'] - benchmark_folds['june_2026']['net_r'])} | "
        f"July {_metric(best_folds['july_2026']['net_r'] - benchmark_folds['july_2026']['net_r'])} | "
        f"Overall {_metric(best['overall']['net_r'] - benchmark['overall']['net_r'])} | "
        f"Drawdown {_metric(best['overall']['maximum_drawdown_r'] - benchmark['overall']['maximum_drawdown_r'])}"
    )


def _decision_line(best: dict[str, Any]) -> str:
    status = str(best.get("status", "unknown")).upper()
    if status == "KEEP":
        return "Decision: **KEPT**"
    failed = [
        name.replace("_", " ")
        for name, passed in best.get("acceptance_gates", {}).get("checks", {}).items()
        if not passed
    ]
    if failed:
        return f"Decision: **{status}** — failed: {', '.join(failed)}"
    return f"Decision: **{status}** — did not beat the benchmark objective"


def _strict_review_line(row):
    if row["status"] == "keep":
        return "Passed strict search validation. Later FX results determine review eligibility."
    metrics = row["overall"]
    details = {
        "calendar_2025_consistency": "2025 consistency on all three feeds",
        "maximum_ambiguous_exits": f"ambiguous exits {metrics['ambiguous_exits']}",
        "maximum_overall_drawdown_r": f"drawdown {metrics['maximum_drawdown_r']:.4f}R",
        "minimum_overall_profit_factor": f"profit factor {metrics['profit_factor']:.4f}"
        if metrics["profit_factor"] is not None else "profit factor unavailable",
    }
    neighbours = row["validation"]["neighbourhood_robustness"]
    if neighbours["status"].startswith("not-run"):
        details["neighbourhood_robustness"] = "neighbour check pending"
    issues = [details.get(name, name.replace("_", " "))
              for name, ok in row["acceptance_gates"]["checks"].items() if not ok]
    if not issues:
        return "Passed strict checks but did not improve the validation incumbent."
    return "Strict validation incomplete · " + ", ".join(issues[:5])


def _research_lines(summary, optimizer_line):
    result = summary["research_selection"]
    benchmark = summary["benchmark"]
    chosen = next((row for row in summary["experiments"]
                   if row["candidate"] == result["batch_pick"]), None)
    lines = [
        f"🔬 **Continuous research · simulation only · {summary['london_date']}**",
        f"Tested {summary['tested']} · Eligible {result['eligible']} · "
        f"Strict improvements {summary['kept']}",
        optimizer_line,
        *_result_lines("Starting research benchmark", benchmark),
    ]
    if result["before"]["score"] is not None:
        lines.append(f"Starting score {result['before']['score']:.3f}")
    if year := (benchmark.get("validation") or {}).get(cross_feed.KEY):
        lines.append(cross_feed.line(year))
    if chosen:
        lines.extend((*_result_lines("Batch research pick", chosen),
                      f"Score {chosen['research_score']:.3f} · {_delta_line(benchmark, chosen)}",
                      _parameter_line(chosen),
                      _strict_review_line(chosen)))
        if year := chosen["validation"].get(cross_feed.KEY):
            lines.append(cross_feed.line(year))
    else:
        lines.append("No trade change met the profit and coverage requirements.")
    lines.append(research_benchmark.decision(summary))
    return lines


def discord_summary(summary: dict[str, Any]) -> str:
    benchmark = summary.get("benchmark", summary["incumbent"])
    best = summary.get("best_experiment")
    coach_runs = summary.get("coach_runs", [])
    if coach_runs:
        changed = sum(bool(row["changed"]) for row in coach_runs)
        coach_line = (
            f"Coach: ran {len(coach_runs)} time(s), "
            f"updated the playbook {changed} time(s)"
        )
    else:
        coach_line = "Coach: interval not reached"

    coverage = ", ".join(
        f"{name} {count}" for name, count in summary.get("category_counts", {}).items()
    ) or "none"
    if len(coverage) > 280:
        coverage = f"{len(summary['category_counts'])} combinations of research categories"
    optimizer = summary.get("optimizer", {})
    optimizer_mode = optimizer.get("mode", "unknown")
    if optimizer_mode == "adaptive":
        optimizer_line = (f"Adaptive search · {optimizer['exploit_count']} from parents · "
                          f"{optimizer['explore_count']} exploratory · {optimizer['from_grid']} from grid")
    elif optimizer_mode == "grid-0657-controls":
        optimizer_line = "Grid-0657 replay and single-change experiments"
    elif optimizer_mode == "grid-0657-neighbours":
        optimizer_line = "Single changes around g0657-0666"
    elif optimizer_mode == "constrained-surrogate":
        optimizer_line = (
            f"Optimizer: Phase 2 | exploit {optimizer.get('exploit_count', 0)} | "
            f"explore {optimizer.get('explore_count', 0)} | "
            f"observations {optimizer.get('observations', 0)}"
        )
    else:
        optimizer_line = (
            f"Optimizer: diversified fallback | observations "
            f"{optimizer.get('observations', 0)}/"
            f"{optimizer.get('minimum_observations', 'n/a')}"
        )
    lines = [
        f"🔬 **Wickless nightly autoresearch — {summary['london_date']}**",
        (
            f"Tested **{summary['tested']}** | Trade changed **{summary['trade_changed']}** | "
            f"Funnel only **{summary['funnel_only']}** | "
            f"No effect **{summary['no_effect']}** | KEEP **{summary['kept']}**"
        ),
        f"Coverage: {coverage}",
        optimizer_line,
        coach_line,
        *_result_lines("Benchmark", benchmark),
    ]
    if summary.get("research_selection"):
        lines = _research_lines(summary, optimizer_line)
    elif best is None:
        lines.append("**Best trade-changing test — none**")
        if summary.get("funnel_only"):
            lines.append(
                f"{summary['funnel_only']} test(s) changed only the rejection funnel; "
                "realized trades stayed identical."
            )
        elif summary.get("tested"):
            lines.append("Every completed test reproduced benchmark behavior exactly.")
    else:
        lines.extend(
            (
                *_result_lines("Best trade-changing test", best),
                _parameter_line(best),
                _delta_line(benchmark, best),
                _decision_line(best),
            )
        )
    if check := summary.get("forward_check"):
        if item := check["challenger"]:
            lines.append(
                f"Later Exness check from {check['start_utc']} · {item['name']} · "
                f"FX {_metric(item['fx']['net_r'])} over {item['fx']['trades']} trades · "
                f"gold {_metric(item['gold']['net_r'])} over {item['gold']['trades']} trades"
            )
    lines.append(f"Results: {REPOSITORY_URL}/tree/{RESULTS_BRANCH}")
    message = "\n".join(lines)
    if len(message) > 2000:
        raise RuntimeError("Discord summary exceeds 2,000 characters")
    return message


def keep_message(output: dict[str, Any]) -> str:
    folds = output["folds"]
    overall = output["overall"]
    return "\n".join(
        (
            "✅ **Strong Wickless candidate found**",
            f"Candidate: **{output['candidate']}**",
            _parameter_line(output),
            f"June: {folds['june_2026']['trades']} trades, {_metric(folds['june_2026']['net_r'])}",
            f"July: {folds['july_2026']['trades']} trades, {_metric(folds['july_2026']['net_r'])}",
            f"Overall: {overall['trades']} trades, {_metric(overall['net_r'])}",
            "It remains isolated from the live strategy pending review.",
        )
    )


def _incumbent_summary(path: Path) -> dict[str, Any]:
    report = json.loads(path.read_text(encoding="utf-8"))["report"]
    return research_benchmark.summary(report)


def _seed_report(args, policy, source=None):
    from autoresearch.phase1_validation import policy_profile_sha256
    if source is None:
        original = cross_feed.SEED_RUN
        path = args.runs / "calendar-seed.json"
        candidate = evaluator.Candidate(
            cross_feed.SEED_NAME, "Adaptive mutation from adapt-dd072099c5dd5cf4.",
            dict(cross_feed.SEED), "09a64a6be86439a977f4576b745ebada9a0ea53758179502207f857a149a1140",
        )
    else:
        original = source["run_id"]
        path = args.runs / f"calendar-{original}.json"
        candidate = evaluator.Candidate(**source["candidate"])
    if path.exists():
        saved = json.loads(path.read_bytes())
        report = saved["report"]
        if report["validation"]["profile_sha256"] == policy_profile_sha256(policy):
            if (saved["report_sha256"] != evaluator.report_digest(report)
                    or saved["original_run_id"] != original
                    or report["candidate"]["name"] != candidate.name
                    or report["candidate"]["parameters"] != candidate.parameters):
                raise ValueError("Invalid calendar benchmark replay")
            return report
    # Re-evaluate once on each profile without duplicating a trial in the ledger.
    report = evaluator.evaluate(candidate, data_root=args.data_root, policy=policy)
    _write_json_atomic(path, {"report": report, "original_run_id": original,
                              "report_sha256": evaluator.report_digest(report)})
    return report


def _calendar_replays(args, policy):
    """Retest prior 2025 discoveries under this exact profile, outside the trial ledger."""
    from autoresearch.behavior import outcome_digest

    if cross_feed.KEY not in policy:
        return []
    records, _ = _read_ledger(args.ledger)
    originals = {row["run_id"]: row for row in records if row["run_id"] in cross_feed.REPLAYS}
    seed_outcome = outcome_digest(_seed_report(args, policy))
    eligible = []
    for original in cross_feed.REPLAYS:
        if original not in originals:
            continue
        report = _seed_report(args, policy, originals[original])
        outcome = outcome_digest(report)
        if (outcome == seed_outcome or not report["validation"][cross_feed.KEY]["consistent"]
                or research_benchmark.rank(report, policy) is None):
            continue
        eligible.append({
            "run_id": original, "candidate": report["candidate"], "category": "calendar-replay",
            "effect": "trade-changed", "outcome_sha256": outcome,
            "objective": report["objective"], "validation": report["validation"],
            "validation_profile_sha256": report["validation"]["profile_sha256"],
            "production_release_sha": report["production_baseline_sha"],
            "acceptance_gates": report["acceptance_gates"],
            "report_sha256": evaluator.report_digest(report), "replay": report,
        })
    return eligible


def _research_snapshot(args, policy, checkpoint, replays=()):
    reference = (_seed_report(args, policy) if cross_feed.KEY in policy
                 else json.loads(args.incumbent.read_bytes())["report"])
    records, _ = _read_ledger(args.ledger)
    comparable = [*replays, *records] if replays else records
    saved = research_benchmark.snapshot(comparable, policy, args.runs, reference, checkpoint)
    _write_json_atomic(args.runs / research_benchmark.FILE, saved)
    return saved


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--batch-size", type=int, default=12)
    parser.add_argument("--candidate", type=Path, default=HERE / "candidate.py")
    parser.add_argument("--policy", type=Path, default=HERE / "walk_forward_policy.json")
    parser.add_argument("--ledger", type=Path, default=HERE / "results.jsonl")
    parser.add_argument("--incumbent", type=Path, default=HERE / "incumbent.json")
    parser.add_argument("--runs", type=Path, default=HERE / "runs")
    parser.add_argument("--attempts", type=Path, default=HERE / "attempts.log")
    parser.add_argument("--playbook", type=Path, default=HERE / "playbook.md")
    parser.add_argument(
        "--optimizer-policy",
        type=Path,
        default=HERE / "optimizer_policy.json",
    )
    parser.add_argument(
        "--optimizer-state",
        type=Path,
        default=HERE / "runs" / "optimizer-state.json",
    )
    parser.add_argument("--coach-state", type=Path, default=HERE / "coach_state.json")
    parser.add_argument("--coach-interval", type=int, default=20)
    parser.add_argument("--as-of", type=date.fromisoformat)
    parser.add_argument("--exness-cache", type=Path)
    parser.add_argument("--git-commits", action="store_true")
    parser.add_argument("--no-discord", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    # Fold data are read-only. Reuse the same decoded archives across this
    # batch only, including any neighbourhood checks.
    with _cached_fold_loader(evaluator):
        return _run_batch(argv)


def _run_batch(argv: list[str] | None, *, forward_loader=None, checkpoint=None) -> int:
    args = build_parser().parse_args(argv)
    if not 1 <= args.batch_size <= 20:
        raise ValueError("--batch-size must be between 1 and 20")

    policy = load_policy(args.policy)
    adaptive_search = checkpoint is not None and policy.get("research_profile") == grid0657.PROFILE
    if "extension" in policy and not (args.as_of and args.exness_cache):
        raise ValueError("Rolling research needs --as-of and --exness-cache for the forward check")
    # Keep the strict review incumbent independent of the rolling research target.
    comparing = policy.get("research_profile") == grid0657.PROFILE and args.incumbent.exists()
    replays = _calendar_replays(args, policy) if comparing else []
    if comparing:
        starting = _research_snapshot(args, policy, checkpoint, replays)
        benchmark = research_benchmark.summary(starting["report"])
    else:
        benchmark = _incumbent_summary(args.incumbent) if args.incumbent.exists() else None
    outputs: list[dict[str, Any]] = []
    coach_outputs: list[dict[str, Any]] = []

    def coach_cycle() -> None:
        result = run_coach_if_due(
            attempts_path=args.attempts,
            playbook_path=args.playbook,
            state_path=args.coach_state,
            interval=args.coach_interval,
        )
        if not result.ran:
            return
        coach_outputs.append(result.to_dict())
        if args.git_commits:
            git_commit(
                f"autoresearch: coach after {result.attempt_count} attempts",
                [args.playbook, args.coach_state],
            )

    coach_cycle()
    optimizer_policy = json.loads(args.optimizer_policy.read_text(encoding="utf-8"))
    plan = plan_proposals(
        args.ledger,
        args.batch_size,
        args.playbook,
        policy=policy,
        incumbent_objective=(benchmark["objective"] if benchmark else None),
        optimizer_policy=optimizer_policy,
        adaptive_search=adaptive_search, replays=replays,
    )
    planned = plan.proposals
    optimizer_diagnostics = plan.optimizer
    for proposal in planned:
        write_candidate(args.candidate, proposal)
        commit = None
        if args.git_commits:
            commit = git_commit(
                f"autoresearch: propose {proposal.name}", [args.candidate]
            )
        command = [
            "--data-root",
            str(args.data_root),
            "--candidate",
            str(args.candidate),
            "--policy",
            str(args.policy),
            "--ledger",
            str(args.ledger),
            "--incumbent",
            str(args.incumbent),
            "--runs",
            str(args.runs),
            "--attempts",
            str(args.attempts),
        ]
        if commit:
            command.extend(("--commit", commit))
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            if adaptive_search:
                code = run_experiment(command, report_store=checkpoint["reports"])
            else:
                code = run_experiment(command)
        output = json.loads(captured.getvalue())
        outputs.append(output)
        if args.git_commits:
            suffix = (
                output["effect"]
                if output["effect"] != "trade-changed"
                else output["status"]
            )
            git_commit(
                f"autoresearch: record {proposal.name} {suffix}",
                [args.ledger, args.incumbent, args.runs, args.attempts],
            )
        if code == 0 and not args.no_discord:
            post_discord(keep_message(output))
        coach_cycle()

    incumbent = _incumbent_summary(args.incumbent)
    if benchmark is None:
        benchmark = incumbent
    if comparing:
        # Freeze both decisions before rolling.check loads the reserved prices.
        ending = _research_snapshot(args, policy, checkpoint, replays)
        selection = research_benchmark.selection(outputs, policy, starting, ending)
    # Preselect the best validated improvement before loading any later prices.
    kept = [row for row in outputs if row["status"] == "keep" and row["overall"]["net_r"] > 0]
    if comparing and kept:
        def review_rank(row):
            if cross_feed.KEY in policy:
                return research_benchmark.rank(row, policy) or ()
            return objective_tuple(row, policy)
        best_experiment = max(kept, key=review_rank)
    else:
        best_experiment = select_best_experiment(outputs, policy)
    incumbent_proposal = Proposal(
        name=incumbent["name"],
        description=incumbent["description"],
        parameters=incumbent["parameters"],
    )
    write_candidate(args.candidate, incumbent_proposal)
    generated = datetime.now(UTC).replace(microsecond=0)
    attempt_rows = read_attempts(args.attempts)
    category_counts: dict[str, int] = {}
    for output in outputs:
        category = str(output["category"])
        category_counts[category] = category_counts.get(category, 0) + 1
    trade_changed = sum(
        output["effect"] == "trade-changed" for output in outputs
    )
    funnel_only = sum(
        output["effect"] == "funnel-only" for output in outputs
    )
    no_effect = sum(output["effect"] == "no-effect" for output in outputs)
    optimizer_state = {
        **optimizer_diagnostics,
        "generated_at_utc": generated.isoformat(),
        "generated_at_london": generated.astimezone(LONDON).isoformat(),
        "outcomes": [
            {
                "candidate": output["candidate"],
                "status": output["status"],
                "effect": output["effect"],
                "acceptance_passed": output["acceptance_gates"]["passed"],
                "objective": output["objective"],
            }
            for output in outputs
        ],
    }
    _write_json_atomic(args.optimizer_state, optimizer_state)
    summary = {
        "schema_version": 2,
        "generated_at_utc": generated.isoformat(),
        "generated_at_london": generated.astimezone(LONDON).isoformat(),
        "london_date": generated.astimezone(LONDON).date().isoformat(),
        "tested": len(outputs),
        "distinct_trade_outcomes": len({row["outcome_sha256"] for row in outputs}),
        "trade_changed": trade_changed,
        "funnel_only": funnel_only,
        "no_effect": no_effect,
        "kept": sum(output["status"] == "keep" for output in outputs),
        "rejected": sum(output["status"] == "discard" for output in outputs),
        "category_counts": dict(sorted(category_counts.items())),
        "planned_candidates": [proposal.name for proposal in planned],
        "attempts_total": len(attempt_rows),
        "worker_attempts_total": sum(
            row.category != "baseline" for row in attempt_rows
        ),
        "experiments": outputs,
        "coach_runs": coach_outputs,
        "optimizer": optimizer_state,
        "benchmark": benchmark,
        "best_experiment": best_experiment,
        "incumbent": incumbent,
    }
    if "extension" in policy:
        if comparing:
            summary["research_selection"] = selection
        summary["forward_check"] = rolling.check(
            summary, policy, args.data_root, args.exness_cache, args.as_of, loader=forward_loader
        )
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
                handle.write(rolling.markdown(summary))
    args.runs.mkdir(parents=True, exist_ok=True)
    if adaptive_search:
        checkpoint["summaries"].append(summary)
    summary_path = (args.runs / "last-batch.json" if adaptive_search else
                    args.runs / f"nightly-{generated:%Y%m%dT%H%M%SZ}.json")
    summary_path.write_text(
        json.dumps(summary, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    if args.git_commits:
        git_commit(
            f"autoresearch: complete nightly batch {summary['london_date']}",
            [args.candidate, summary_path] + ([args.runs / research_benchmark.FILE] if comparing else []),
        )
    if not args.no_discord:
        post_discord(discord_summary(summary))
    print(json.dumps(summary, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
