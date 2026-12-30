#!/usr/bin/env python3
"""Audit production, research, report, and workflow invariants."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from autoresearch import adaptive, cross_feed
from autoresearch.bootstrap_benchmark import bootstrap_proposal_space
from autoresearch.run_experiment import _read_ledger
from autoresearch.evaluator import load_candidate, load_policy
from autoresearch.nightly_batch import LOCKED_SESSION_PARAMETERS, proposal_space, select_proposals
from autoresearch.phase1_validation import policy_profile_sha256
from autoresearch.phase2_optimizer import MODEL_VERSION, phase2_settings
from autoresearch.reference_benchmark import PRODUCTION_BASELINE_SHA
from autoresearch.rolling import extend
from production_session import PRODUCTION_RELEASE_SHA, SESSION_LABEL
from wickless_ml.features import FEATURE_SCHEMA_VERSION
from wickless_ml.model import MODEL_FORMAT_VERSION


UTC = timezone.utc


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str


def _check(name: str, passed: bool, detail: str, *, warning: bool = False) -> Check:
    return Check(name, "pass" if passed else "warning" if warning else "fail", detail)


def verify_search_policy(phase1_policy, search):
    # Permit the exact archived two-feed checkpoint during migration. All newly
    # generated calendar profiles must match the three-feed manifest below.
    digest = policy_profile_sha256(search)
    extension = search["extension"]
    expected = extend(phase1_policy, date.fromisoformat(extension["end_exclusive"]),
                      extension["minute_sha256"], expanded="research_profile" in search)
    if cross_feed.KEY in search:
        calendar = cross_feed.expected_profile()
        if digest == "7bb99f06465bf6d8aa7ceb1468a8d9c191d67454e0adaa02464678f45381a144":
            calendar["method"] = "paired-seven-2025-v1"
            calendar["hashes"].pop("FXOpen")
        expected[cross_feed.KEY] = calendar
    if search != expected:
        raise ValueError("Nightly policy changed protected settings or omitted a monthly fold")
    return digest


def audit(root: Path = ROOT) -> dict[str, Any]:
    regular = proposal_space()
    available = select_proposals(
        root / "autoresearch/results.jsonl", 12, root / "autoresearch/playbook.md", expanded=True
    )
    bootstrap = bootstrap_proposal_space()
    all_proposals = [*regular, *bootstrap]
    locked_hits = [
        row.name
        for row in all_proposals
        if LOCKED_SESSION_PARAMETERS.intersection(row.parameters)
    ]
    policy = load_policy(root / "autoresearch" / "policy.json")
    phase1_policy = load_policy(root / "autoresearch" / "walk_forward_policy.json")
    optimizer_policy = json.loads(
        (root / "autoresearch" / "optimizer_policy.json").read_text(encoding="utf-8")
    )
    optimizer_settings = phase2_settings(optimizer_policy)
    optimizer_source = (root / "autoresearch" / "phase2_optimizer.py").read_text(
        encoding="utf-8"
    )
    nightly_source = (root / "autoresearch" / "nightly_batch.py").read_text(
        encoding="utf-8"
    )
    policy_release = policy["production_baseline_sha"]
    phase1_release = phase1_policy["production_baseline_sha"]
    phase1_profile = policy_profile_sha256(phase1_policy)
    search_path = root / "autoresearch/runs/search-policy.json"
    if search_path.exists():
        search = load_policy(search_path)
        phase1_profile = verify_search_policy(phase1_policy, search)
        if len(available) < 12:
            records, _ = _read_ledger(root / "autoresearch/results.jsonl")
            available.extend(adaptive.generate(
                records, search, root / "autoresearch/playbook.md", 12 - len(available),
                reserved=[row.parameters for row in available],
            ))
    phase1_folds = phase1_policy["folds"]
    phase1_by_name = {row["name"]: row for row in phase1_folds}
    candidate = load_candidate(root / "autoresearch" / "candidate.py")
    live_workflow = (root / ".github/workflows/live-signals.yml").read_text(
        encoding="utf-8"
    )
    scanner_health_workflow = (
        root / ".github/workflows/scanner-health.yml"
    ).read_text(encoding="utf-8")
    scanner_health_script = (root / "scripts/scanner_health.py").read_text(
        encoding="utf-8"
    )
    nightly_workflow = (
        root / ".github/workflows/autoresearch-nightly.yml"
    ).read_text(encoding="utf-8")
    ml_policy = json.loads(
        (root / "wickless_ml" / "policy.json").read_text(encoding="utf-8")
    )
    ml_registry = json.loads(
        (root / "wickless_ml" / "registry.json").read_text(encoding="utf-8")
    )
    ml_features = (root / "wickless_ml" / "features.py").read_text(encoding="utf-8")
    ml_model = (root / "wickless_ml" / "model.py").read_text(encoding="utf-8")
    ml_runtime = (root / "wickless_ml" / "runtime.py").read_text(encoding="utf-8")
    ml_monitor = (root / "wickless_ml" / "monitor.py").read_text(encoding="utf-8")
    bot_source = (root / "wickless_bot.py").read_text(encoding="utf-8")
    ml_learning_workflow = (
        root / ".github/workflows/ml-learning.yml"
    ).read_text(encoding="utf-8")
    ml_live_workflow = (
        root / ".github/workflows/ml-live-monitor.yml"
    ).read_text(encoding="utf-8")

    checks = [
        _check(
            "production_release_identity",
            PRODUCTION_BASELINE_SHA == PRODUCTION_RELEASE_SHA,
            f"reference={PRODUCTION_BASELINE_SHA} production={PRODUCTION_RELEASE_SHA}",
        ),
        _check(
            "policy_release_identity",
            policy_release == PRODUCTION_RELEASE_SHA,
            f"policy={policy_release} production={PRODUCTION_RELEASE_SHA}",
        ),
        _check(
            "phase1_policy_release_identity",
            phase1_release == PRODUCTION_RELEASE_SHA,
            f"phase1={phase1_release} production={PRODUCTION_RELEASE_SHA}",
        ),
        _check(
            "production_session_label",
            "Europe/London" in SESSION_LABEL and "America/New_York" in SESSION_LABEL,
            SESSION_LABEL,
        ),
        _check(
            "locked_sessions_absent_from_search",
            not locked_hits,
            "none" if not locked_hits else ", ".join(locked_hits[:10]),
        ),
        _check(
            "neutral_candidate_surface",
            candidate.name == "production-baseline" and candidate.parameters == {},
            f"name={candidate.name} parameters={candidate.parameters}",
        ),
        _check(
            "research_capacity",
            len(available) == 12,
            f"Next nightly batch has {len(available)} of 12 requested candidates",
            warning=True,  # Allow the final nonempty batch to publish its ledger.
        ),
        _check(
            "nightly_never_pauses",
            "Nightly research is paused" not in nightly_workflow
            and "Run worker and coach experiment loop" in nightly_workflow,
            "nightly worker remains active",
        ),
        _check(
            "single_main_branch_automation",
            "FRAMEWORK_BRANCH:" not in nightly_workflow
            and "NIGHTLY_BRANCH:" not in nightly_workflow
            and "ref: autoresearch/framework-v1" not in nightly_workflow
            and 'git push origin "$NIGHTLY_BRANCH"' not in nightly_workflow
            and 'git push origin HEAD:"$MAIN_BRANCH"' in nightly_workflow,
            "autoresearch code and durable audit state use main only",
        ),
        _check(
            "phase1_walk_forward_validation",
            len(phase1_folds) == 12
            and [row["start_utc"] for row in phase1_folds]
            == sorted(row["start_utc"] for row in phase1_folds)
            and len({row["directory"] for row in phase1_folds}) == 1
            and phase1_by_name["june_2026"]["minimum_trades"] == 10
            and phase1_by_name["july_2026"]["minimum_trades"] == 10
            and phase1_policy["phase1_validation"]["purge_days"] >= 1
            and phase1_policy["phase1_validation"]["embargo_days"] >= 1
            and phase1_policy["acceptance"]["minimum_profitable_fold_ratio"] >= 0.58
            and phase1_policy["acceptance"]["minimum_neighbourhood_pass_rate"] >= 0.5,
            (
                f"folds={len(phase1_folds)} profile="
                f"{phase1_policy['phase1_validation']['profile']}"
            ),
        ),
        _check(
            "phase2_constrained_optimizer",
            optimizer_settings is not None
            and optimizer_settings["profile"] == "phase2-constrained-surrogate-v1"
            and float(optimizer_settings["exploration_fraction"]) >= 0.20
            and int(optimizer_settings["minimum_observations"]) >= 4
            and "validation_profile_sha256" in optimizer_source
            and "select_with_surrogate" in nightly_source
            and "optimizer-state.json" in nightly_source
            and "candidate_beats" not in optimizer_source,
            (
                f"model={MODEL_VERSION} exploration="
                f"{optimizer_settings['exploration_fraction'] if optimizer_settings else 'invalid'}"
            ),
        ),
        _check(
            "phase3_meta_label_learning",
            ml_policy.get("profile") == "wickless-meta-label-learning-v1"
            and int(ml_policy["training"]["minimum_total_samples"]) >= 60
            and FEATURE_SCHEMA_VERSION in ml_features
            and "fit_isotonic_calibrator" in ml_model
            and "chronological_split" in (
                root / "wickless_ml" / "training.py"
            ).read_text(encoding="utf-8")
            and "annotate_signal" in bot_source
            and "ML_FILTER_REJECTED" in bot_source
            and "deterministic strategy wins" in ml_runtime,
            f"features={FEATURE_SCHEMA_VERSION} model_format={MODEL_FORMAT_VERSION}",
        ),
        _check(
            "phase4_automated_production_learning",
            ml_registry.get("production_release_sha") == PRODUCTION_RELEASE_SHA
            and bool(ml_policy["deployment"]["automatic_canary_enabled"])
            and bool(ml_policy["deployment"]["automatic_active_enabled"])
            and int(ml_policy["deployment"]["minimum_shadow_outcomes"]) >= 50
            and int(ml_policy["deployment"]["minimum_canary_outcomes"]) >= 30
            and int(ml_policy["deployment"]["canary_percent"]) == 20
            and "ROLLED_BACK" in ml_monitor
            and "contents: write" in ml_learning_workflow
            and "contents: write" in ml_live_workflow
            and "wickless-autoresearch-data-v2-walk-forward" in ml_learning_workflow
            and "wickless-signal-state-" in ml_live_workflow
            and "contents: write" not in live_workflow.split("\n  etoro_demo:", 1)[0]
            and "name: wickless-etoro-demo" in live_workflow,
            (
                f"deployment={ml_registry.get('deployment', {}).get('mode', 'shadow')} "
                f"champion={(ml_registry.get('champion') or {}).get('model_id', 'none')}"
            ),
        ),
        _check(
            "phase1_workflow_dataset",
            "autoresearch/walk_forward_policy.json" in nightly_workflow
            and "dukascopy_m1_bidask_2025-05_2026-07" in nightly_workflow
            and "--start 2025-05-01 --end 2026-07-31" in nightly_workflow
            and "wickless-autoresearch-data-v2-walk-forward" in nightly_workflow
            and "python -m autoresearch.rolling" in nightly_workflow
            and "--calendar-2025" in nightly_workflow
            and "python -m scripts.calendar_supplement" in nightly_workflow
            and "--exness-cache" in nightly_workflow
            and "autoresearch/runs/search-policy.json" in nightly_workflow,
            "nightly extends the fixed Dukascopy history with separate Exness months",
        ),
        _check(
            "single_flight_live_scans",
            "group: wickless-live-signals\n" in live_workflow
            and "cancel-in-progress: false" in live_workflow,
            "scheduled and recovery scans serialize state updates",
        ),
        _check(
            "scanner_health_self_recovery",
            "actions: write" in scanner_health_workflow
            and "contents: read" in scanner_health_workflow
            and "contents: write" not in scanner_health_workflow
            and "python scripts/scanner_health.py" in scanner_health_workflow
            and "dispatch_workflow(" in scanner_health_script
            and '"HEALTHY"' in scanner_health_script
            and '"DEGRADED"' in scanner_health_script
            and '"UNHEALTHY"' in scanner_health_script
            and "checkpoint_covered" in scanner_health_script,
            "heartbeat is checkpoint-aware and may dispatch one recovery scan without content writes",
        ),
    ]

    summary_path = root / "reports/production-backtest/latest/summary.json"
    if summary_path.exists():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        report_release = summary.get("production_release_sha")
        checks.append(
            _check(
                "production_report_release",
                report_release == PRODUCTION_RELEASE_SHA,
                f"report={report_release or 'unstamped'} production={PRODUCTION_RELEASE_SHA}",
                warning=True,
            )
        )
    else:
        checks.append(
            _check(
                "production_report_release",
                False,
                "latest production report is absent",
                warning=True,
            )
        )

    incumbent_path = root / "autoresearch/incumbent.json"
    if incumbent_path.exists():
        incumbent = json.loads(incumbent_path.read_text(encoding="utf-8"))
        incumbent_release = incumbent.get("production_release_sha")
        incumbent_profile = (
            incumbent.get("validation_profile_sha256")
            or incumbent.get("report", {}).get("validation", {}).get("profile_sha256")
        )
        checks.append(
            _check(
                "incumbent_release",
                incumbent_release == PRODUCTION_RELEASE_SHA,
                f"incumbent={incumbent_release or 'unstamped'} production={PRODUCTION_RELEASE_SHA}",
                warning=True,
            )
        )
        checks.append(
            _check(
                "incumbent_phase1_profile",
                incumbent_profile == phase1_profile,
                (
                    f"incumbent={incumbent_profile or 'legacy'} "
                    f"required={phase1_profile}"
                ),
                warning=True,
            )
        )
    else:
        checks.append(
            _check(
                "incumbent_release",
                False,
                "incumbent is created automatically on main by the nightly workflow",
                warning=True,
            )
        )
        checks.append(
            _check(
                "incumbent_phase1_profile",
                False,
                "Phase 1 reference is created automatically by the nightly workflow",
                warning=True,
            )
        )

    failures = [check for check in checks if check.status == "fail"]
    warnings = [check for check in checks if check.status == "warning"]
    return {
        "schema_version": 2,
        "generated_at_utc": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "healthy": not failures,
        "failures": len(failures),
        "warnings": len(warnings),
        "regular_proposals": len(regular),
        "bootstrap_proposals": len(bootstrap),
        "phase1_validation_profile_sha256": phase1_profile,
        "phase2_model_version": MODEL_VERSION,
        "phase2_optimizer_profile": (optimizer_settings or {}).get("profile"),
        "phase3_feature_schema": FEATURE_SCHEMA_VERSION,
        "phase4_deployment_mode": ml_registry.get("deployment", {}).get("mode"),
        "ml_champion_model_id": (ml_registry.get("champion") or {}).get("model_id"),
        "checks": [asdict(check) for check in checks],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = audit()
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0 if report["healthy"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
