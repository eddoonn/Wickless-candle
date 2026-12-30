"""Render the two distinct strategy reports for the existing Discord webhook."""
from __future__ import annotations

import json
from pathlib import Path


def render(summary, policy, leader):
    overall = summary["overall"]
    release = summary["production_release_sha"][:8]
    lines = [
        "📊 **Production defaults · June–July 2026 backtest**",
        f"Release `{release}` · `{summary['generated_at_utc']}` UTC",
        f"London `{summary['generated_at_london']}`",
        summary["production_session"],
    ]
    failures = []
    for month in ("june_2026", "july_2026"):
        fold = summary["folds"][month]
        m = fold["metrics"]
        label = month.split("_")[0].title()
        lines.append(f"{label} · {m['trades']} trades · {m['net_r']:+.2f}R")
        if m["trades"] < fold["minimum_trades"]:
            failures.append(f"{label} had {m['trades']} of {fold['minimum_trades']} required trades")
    dd = overall["maximum_drawdown_r"]
    lines.append(f"Total · {overall['trades']} trades · {overall['net_r']:+.2f}R · drawdown {dd:.2f}R")
    gates = summary["acceptance_gates"]
    limit = policy["acceptance"]["maximum_overall_drawdown_r"]
    if not gates["checks"]["maximum_overall_drawdown_r"]:
        failures.append(f"drawdown exceeded {limit:.2f}R")
    for key, ok in gates["checks"].items():
        if not ok and not key.endswith("_minimum_trades") and key != "maximum_overall_drawdown_r":
            failures.append(key.replace("_", " "))
    lines.append("Production checks passed" if gates["passed"] else
                 "Production checks failed · " + " · ".join(failures))
    lines.extend(["", "🔬 **Continuous research · separate from live signals**"])
    report = (leader or {}).get("report", {})
    year = (report.get("validation") or {}).get("calendar_2025")
    providers = ("Exness", "Dukascopy", "FXOpen")
    if (year and all(year.get(feed.lower()) for feed in providers)
            and leader.get("role") == "research-only"
            and leader.get("name") == report["candidate"]["name"]
            and report.get("production_baseline_sha") == summary["production_release_sha"]):
        if leader.get("score") is None:
            lines.append(f"No eligible research leader · starting benchmark `{leader['name']}`")
        else:
            lines.append(f"Research leader `{leader['name']}`")
        for provider in providers:
            m = year[provider.lower()]
            lines.append(f"2025 {provider} · {m['net_r']:+.2f}R · "
                         f"{m['profitable_months']}/12 profitable months")
        lines.append(f"Profitable on all three in {year['joint_profitable_months']}/12 months")
        lines.append(f"Rolling {len(report['folds'])} months · {report['overall']['net_r']:+.2f}R")
        lines.append("Strict research checks " +
                     ("passed" if report["acceptance_gates"]["passed"] else "incomplete"))
    else:
        lines.append("No comparable research snapshot available.")
    lines.append("Historical simulations only. Live strategy unchanged.")
    return "\n".join(lines)


def production_message():
    root = Path(__file__).resolve().parents[1]
    research = root / "autoresearch"
    path = research / "runs/research-benchmark.json"
    return render(
        json.loads((root / "reports/production-backtest/latest/summary.json").read_bytes()),
        json.loads((research / "policy.json").read_bytes()),
        json.loads(path.read_bytes()) if path.exists() else None,
    )
