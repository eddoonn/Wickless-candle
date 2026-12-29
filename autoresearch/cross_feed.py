"""Calendar-year search checks. Reserved prices never enter this module."""
from __future__ import annotations

import math
from datetime import datetime, timezone
from functools import lru_cache

from autoresearch import calendar_data as cal, evaluator
from autoresearch.grid0657 import ResearchConfig, backtest

KEY = "calendar_2025"
SEED_NAME = "adapt-0c7b9f27a15eb6d1"
SEED_RUN = "7d7c3e2c3c9c2c36"
# Four distinct outcomes that cleared the 2025 screen in the retrospective
# comparison. Only these original ledger IDs are frozen. Recompute all results.
REPLAYS = ("3093f7c377e97203", "c04ad0f3bca04245", "72784d4209766a9d", "bc19d63299074653")
SEED = {
    "ema_slope_lookback": 3, "min_efficiency": 0.1, "research_track": "grid-0657",
    "reward_risk": 1.4, "session_filter": "london", "stop_buffer_ticks": 2,
    "tolerance_ticks": 0.5,
}
START = datetime(2025, 1, 1, tzinfo=timezone.utc)
END = datetime(2026, 1, 1, tzinfo=timezone.utc)
VIEWS = ("exness", "dukascopy")


def profile(root):
    return _settings(cal.full_manifest(root))


def expected_profile():
    hashes = cal.pinned_hashes()
    hashes["Dukascopy"].update(cal.MINUTE_HASHES)
    return _settings(hashes)


def _settings(hashes):
    return {
        "method": "paired-seven-2025-v1", "hashes": hashes,
        "seed": {"name": SEED_NAME, "parameters": dict(SEED), "original_run_id": SEED_RUN},
        "matched_pairs": list(cal.FULL),
        "minimum_active_months": 8, "minimum_profitable_months": 7,
        "minimum_trades": 48,
    }


@lru_cache(maxsize=len(cal.FEEDS) * len(cal.FULL))
def _prices(root, feed, pair, digest):
    return cal.read(root, feed, pair, digest)


def _trades(feed, settings, root, parameters):
    if sorted(settings["hashes"][feed]) != list(cal.FULL):
        raise ValueError(f"Incorrect {feed} comparison pairs")
    trades = []
    for pair in cal.FULL:
        bid, ask = _prices(root, feed, pair, settings["hashes"][feed][pair])
        result = backtest(bid, ask_bars=ask, start=START, end=END,
                          config=ResearchConfig(instrument=pair.lower(), **parameters))
        for trade in result.trades:
            trades.append({
                "pair": pair, "order_id": trade.order_id, "exit_time_utc": trade.exit_time_utc,
                "net_r_after_costs": trade.net_r_after_costs,
                "ambiguous": "AMBIGUOUS" in trade.exit_reason,
            })
    return trades


def _metrics(trades):
    overall = evaluator._trade_metrics(trades)
    nets = [0.0] * 12
    counts = [0] * 12
    for t in trades:
        when = datetime.fromisoformat(t["exit_time_utc"])
        if not START <= when < END:
            raise ValueError("2025 replay contains a trade outside its period")
        nets[when.month - 1] += t["net_r_after_costs"]
        counts[when.month - 1] += 1
    return {
        "trades": overall["trades"], "net_r": round(overall["net_r"], 6),
        "drawdown_r": round(overall["maximum_drawdown_r"], 6),
        "profit_factor": overall["profit_factor"], "distinct_pairs": overall["distinct_pairs"],
        "max_pair_share": overall["maximum_pair_trade_share"],
        "ambiguous_exits": sum(t["ambiguous"] for t in trades),
        "monthly_net_r": [round(net, 6) for net in nets],
        "monthly_trades": counts, "early_net_r": round(sum(nets[:7]), 6),
        "active_months": sum(n >= 2 for n in counts),
        "profitable_months": sum(round(v, 6) > 0 for v in nets),
    }


def compare(exness, dukascopy, policy):
    settings = policy[KEY]
    acceptance = policy["acceptance"]
    views = {
        "exness": _metrics(exness),
        "dukascopy": _metrics(dukascopy),
    }
    covered = all(
        row["trades"] >= settings["minimum_trades"]
        and row["active_months"] >= settings["minimum_active_months"]
        and row["distinct_pairs"] >= acceptance["minimum_distinct_pairs"]
        and row["max_pair_share"] <= acceptance["maximum_pair_trade_share"]
        for row in views.values()
    )
    jointly_green = sum(a > 0 and b > 0 for a, b in zip(
        views["exness"]["monthly_net_r"], views["dukascopy"]["monthly_net_r"]
    ))
    positive = all(row["net_r"] > 0 for row in views.values())
    early = all(row["early_net_r"] > 0 for row in views.values())
    majority = all(row["profitable_months"] >= settings["minimum_profitable_months"]
                   for row in views.values())
    return {
        **views, "covered": covered, "positive": positive, "early_positive": early,
        "majority_profitable": majority, "joint_profitable_months": jointly_green,
        "consistent": covered and positive and early and majority,
    }


def evaluate(root, policy, parameters):
    settings = policy[KEY]
    return compare(_trades("Exness", settings, root, parameters),
                   _trades("Dukascopy", settings, root, parameters), policy)


def score(result, rolling_score):
    """A weak feed limits the score. Reward concurrent gains and earlier strength."""
    if not result or not result["covered"] or not result["positive"]:
        return None
    floor = rolling_score
    for view in VIEWS:
        row = result[view]
        value = row["net_r"] * row["profitable_months"] / 12 / max(1.0, row["drawdown_r"])
        if not math.isfinite(value) or value <= 0:
            return None
        floor = min(value, floor)
    agreement = (1 + result["joint_profitable_months"] / 12) / 2
    return floor * agreement * (1.0 if result["consistent"] else 0.5)


def line(result):
    if not result:
        return ""
    exness, duka = (result[v] for v in VIEWS)
    return (f"2025 · Same 7 pairs · Exness {exness['net_r']:+.2f}R "
            f"({exness['profitable_months']}/12) · Dukascopy {duka['net_r']:+.2f}R "
            f"({duka['profitable_months']}/12) · "
            f"{result['joint_profitable_months']}/12 months positive on both")
