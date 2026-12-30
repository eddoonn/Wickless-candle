"""Read-only rolling validation on 36 full months of FXOpen M15 BID/ASK data."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from no_wick_research import NoWickConfig, run_no_wick_backtest
from fxopen_feed import history
from wickless_bot import FOREX_MAJORS, INSTRUMENTS
from wickless_ml.features import features_from_setup, parse_time
from wickless_ml.phase3_training import evaluate_splits
from wickless_ml.training import DatasetRow


def months_before(end, count):
    year, month = divmod(end.year * 12 + end.month - 1 - count, 12)
    return datetime(year, month + 1, 1, tzinfo=timezone.utc)


def check_coverage(bids, asks, end):
    if not bids or len(bids) != len(asks):
        raise ValueError("Missing paired price history")
    counts = Counter(bar.timestamp.strftime("%Y-%m") for bar in bids)
    # Require at least fifteen trading days' worth of bars in every month,
    # including warm-up. Never silently shorten a historical window.
    for offset in range(1, 38):
        month = months_before(end, offset).strftime("%Y-%m")
        if counts[month] < 15 * 96:
            raise ValueError(f"Insufficient M15 coverage in {month}")
    return dict(sorted(counts.items()))


def run(now):
    end = months_before(now, 0)
    boundaries = [months_before(end, i) for i in (36, 9, 6, 3, 0)]
    policy = {
        "source": "FXOpen public M15 BID/ASK",
        "boundaries_utc": [b.isoformat() for b in boundaries],
        "months": [27, 3, 3, 3],
    }
    partitions = [[], [], [], []]
    qa = []
    for key in FOREX_MAJORS:
        bids, asks = history(INSTRUMENTS[key], months_before(end, 37), end)
        counts = check_coverage(bids, asks, end)
        qa.append({"pair": key.upper(), "monthly_m15_bars": counts})
        result = run_no_wick_backtest(
            bids, ask_bars=asks, config=NoWickConfig(instrument=key),
            start=boundaries[0], end=end,
        )
        fills = {fill.order_id: fill for fill in result.fills}
        purged = 0
        for trade in result.trades:
            fill = fills[trade.order_id]
            entry = parse_time(fill.fill_time_utc)
            exit_at = parse_time(trade.exit_time_utc)
            # Purge cross-boundary outcomes so a later label cannot enter
            # either calibration, threshold selection or model fitting.
            for index, (left, right) in enumerate(zip(boundaries, boundaries[1:])):
                if left <= entry < right and exit_at < right:
                    partitions[index].append(DatasetRow(
                        timestamp_utc=entry.isoformat(), fold=entry.strftime("%Y-%m"),
                        pair=key.upper(), order_id=trade.order_id,
                        label=int(trade.net_r_after_costs > 0), realized_r=trade.net_r_after_costs,
                        features=features_from_setup(fill, instrument=key),
                        exit_time_utc=trade.exit_time_utc,
                    ))
                    break
            else:
                purged += 1
        qa[-1].update(purged=purged, closed_trades=len(result.trades))
    for group in partitions:
        group.sort(key=lambda row: (row.timestamp_utc, row.pair, row.order_id))
    settings = Path(__file__).resolve().parents[1] / "wickless_ml/policy.json"
    report, _ = evaluate_splits(
        *partitions, validation_policy=policy,
        learning_policy=json.loads(settings.read_text(encoding="utf-8")),
        qa=qa, generated=now,
    )
    return {**report, "window": policy, "diagnostic_only": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = run(datetime.now(timezone.utc).replace(microsecond=0))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(result["status"], result["sample_counts"])
