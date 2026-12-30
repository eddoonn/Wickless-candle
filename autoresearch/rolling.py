"""Extend the fixed research history and score a frozen finalist on later quotes."""

from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from autoresearch import cross_feed, evaluator, research_benchmark
from autoresearch.exness_history import build, months, next_month
from autoresearch.phase1_validation import policy_profile_sha256
from autoresearch.run_experiment import _write_json_atomic
from autoresearch.grid0657 import PROFILE, ResearchConfig, backtest
from wickless_bot import FOREX_MAJORS

FX = tuple(key.upper() for key in FOREX_MAJORS)
CONTEXT = date(2026, 5, 1)
FIRST = date(2026, 8, 1)
DIRECTORY = "exness_search"
UTC = timezone.utc


def midnight(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=UTC)


def holdout_start(as_of: date) -> date:
    """Reserve the previous calendar month plus the open month."""
    return (as_of.replace(day=1) - timedelta(days=1)).replace(day=1)


def extend(base: dict, end: date, hashes: dict, *, expanded=True) -> dict:
    if (base["folds"][-1]["end_utc_exclusive"] != midnight(FIRST).isoformat()
            or end <= FIRST or end.day != 1 or set(hashes) != set(FX)):
        raise ValueError("Expected a contiguous Exness extension for all seven pairs")
    folds = list(base["folds"])
    for start in months(FIRST, end):
        folds.append({
            "name": start.strftime("%B_%Y").lower(),
            "directory": DIRECTORY,
            "start_utc": midnight(start).isoformat(),
            "end_utc_exclusive": midnight(next_month(start)).isoformat(),
            "minimum_trades": 0,
        })
    if expanded:
        # Preserve the original policy and historical reports for audit.
        folds = [dict(fold, minimum_trades=0) for fold in folds]
        base = {
            **base, "research_profile": PROFILE,
            "acceptance": {
                **base["acceptance"],
                "minimum_active_month_fraction": 2 / 3,
                "minimum_trades_in_active_month": 2,
            },
        }
    return {
        **base, "folds": folds,
        "extension": {
            "source": "Exness monthly tick archives",
            "context_from": CONTEXT.isoformat(),
            "end_exclusive": end.isoformat(),
            "minute_sha256": hashes,
        },
    }


def prepare(base_path: Path, output: Path, root: Path, cache: Path, as_of: date, archives=None,
            *, calendar_2025=False):
    base = evaluator.load_policy(base_path)
    end = holdout_start(as_of)
    hashes = build(FX, CONTEXT, end, cache, root / DIRECTORY, archives)
    policy = extend(base, end, hashes)
    if calendar_2025:
        policy[cross_feed.KEY] = cross_feed.profile(root)
    _write_json_atomic(output, policy)
    print(f"Research window: {len(policy['folds'])} months through {end - timedelta(days=1)}")


def forward_metrics(data, params, start, end):
    parameters = evaluator.validate_parameters(params)
    trades = []
    ambiguous = open_positions = 0
    for symbol, (bid, ask) in data.items():
        result = backtest(
            bid, ask_bars=ask, config=ResearchConfig(instrument=symbol.lower(), **parameters),
            start=midnight(start), end=midnight(end),
        )
        ambiguous += result.ambiguous_exits
        open_positions += result.open_positions
        trades.extend(dict(asdict(t), pair=symbol) for t in result.trades)
    return {
        **evaluator._trade_metrics(trades),
        "ambiguous_exits": ambiguous, "open_positions": open_positions,
    }


def load_forward(root, cache, as_of, start, archives):
    warmup = holdout_start(holdout_start(as_of))
    directory = root / "exness_check"
    hashes = build((*FX, "XAUUSD"), warmup, as_of, cache, directory, archives)
    fx, gold, qa = {}, {}, {}
    for pair in hashes:
        source = evaluator._resolve_source(directory, pair)
        bids, asks, rejected = evaluator._resample_m15(evaluator._read_m1(source))
        valid = [b for b in bids if midnight(start) <= b.timestamp < midnight(as_of)]
        if not valid:
            raise ValueError(f"No complete holdout bars for {pair}")
        qa[pair] = {
            "last_bar_utc": valid[-1].timestamp.isoformat(), "test_bars": len(valid),
            "incomplete_including_warmup": rejected, "minute_sha256": hashes[pair],
        }
        target = fx if pair in FX else gold
        target[pair] = (bids, asks)
    return fx, gold, qa


def check(summary, policy, root, cache, as_of, archives=None, *, loader=None):
    """Use only the preselected candidate. Never rank or train on these results."""
    winner = summary["best_experiment"]
    cutoff = holdout_start(as_of)
    profile = policy_profile_sha256(policy)
    if (policy["folds"][-1]["end_utc_exclusive"] != midnight(cutoff).isoformat()
            or summary["benchmark"]["validation"]["profile_sha256"] != profile
            or winner and winner["validation_profile_sha256"] != profile):
        raise ValueError("Forward check requires a matching search cutoff and validation profile")
    start = cutoff + timedelta(days=policy["phase1_validation"]["embargo_days"])
    fx, gold, qa = (loader or load_forward)(root, cache, as_of, start, archives)

    def score(name, parameters):
        return {
            "name": name, "parameters": parameters,
            "fx": forward_metrics(fx, parameters, start, as_of),
            "gold": forward_metrics(gold, parameters, start, as_of),
        }

    return {
        "diagnostic_only": True, "source": "Exness", "start_utc": start.isoformat(),
        "end_utc_exclusive": as_of.isoformat(), "qa": qa,
        "production": score("production-baseline", {}),
        "challenger": score(winner["candidate"], winner["parameters"]) if winner else None,
    }


def markdown(summary):
    check = summary["forward_check"]
    best = summary["best_experiment"]
    count = len(summary["benchmark"]["folds"])
    lines = [
        "## Strategy research", "",
        f"Tested {summary['tested']} settings over {count} months. "
        f"{summary['kept']} passed strict validation and improved the validation incumbent.",
    ]
    if selection := summary.get("research_selection"):
        pick = selection["batch_pick"] or "none"
        lines.extend(["", f"Batch research pick **{pick}** · {selection['eligible']} eligible. "
                      + research_benchmark.decision(summary)])
        if year := summary["benchmark"]["validation"].get(cross_feed.KEY):
            lines.extend(["", "Starting benchmark · " + cross_feed.line(year)])
            if selection["batch_pick"]:
                chosen = next(r for r in summary["experiments"] if r["research_pick"])
                lines.extend(["", "Batch pick · " + cross_feed.line(chosen["validation"][cross_feed.KEY])])
            else:
                lines.extend(["", "No candidate qualified across all three feeds."])
    lines.extend([
        "", "The search used Dukascopy through July 2026 and Exness from August onward.",
        f"The separate Exness check starts {check['start_utc']} and uses complete candles before "
        f"{check['end_utc_exclusive']} UTC. It cannot change selection or live signals.", "",
        "| Period | Settings | Closed trades | Net R | Profit factor | Drawdown R |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ])

    def row(label, name, stats):
        pf = stats["profit_factor"]
        factor = f"{pf:.2f}" if pf is not None else "n/a"
        lines.append(f"| {label} | {name} | {stats['trades']} | {stats['net_r']:+.2f} "
                     f"| {factor} | {stats['maximum_drawdown_r']:.2f} |")

    benchmark = summary["benchmark"]
    row("Starting benchmark · FX", benchmark["name"], benchmark["overall"])
    if selection and selection["batch_pick"] and (not best or selection["batch_pick"] != best["candidate"]):
        picked = next(r for r in summary["experiments"] if r["candidate"] == selection["batch_pick"])
        row("Research pick · FX", picked["candidate"], picked["overall"])
    if best:
        row("Search · FX", best["candidate"], best["overall"])
    for key, label in [("fx", "Later · FX"), ("gold", "Later · gold")]:
        for item in (check["production"], check["challenger"]):
            if item:
                row(label, item["name"], item[key])
    if not best:
        lines.extend(["", "No candidate changed trade outcomes. Only the production defaults were checked."])
    elif not best["acceptance_gates"]["passed"]:
        lines.extend(["", f"{best['candidate']} has not passed strict validation."])
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--as-of", type=date.fromisoformat, required=True)
    parser.add_argument("--archives", type=Path)
    parser.add_argument("--calendar-2025", action="store_true")
    args = parser.parse_args()
    prepare(args.base, args.output, args.data_root, args.cache, args.as_of, args.archives,
            calendar_2025=args.calendar_2025)
