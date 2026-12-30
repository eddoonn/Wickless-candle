"""Use delayed GitHub jobs to drive independent, serialized live scans."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from zoneinfo import ZoneInfo

if __package__:
    from . import scanner_health as health
else:
    import scanner_health as health


def market_hours(now):
    ny = now.astimezone(ZoneInfo("America/New_York"))
    return ny.weekday() < 4 or (ny.weekday() == 4 and ny.hour < 17) or (
        ny.weekday() == 6 and ny.hour >= 17
    )


def due(runs, now):
    for run in runs:
        age = now - health.parse_timestamp(run["created_at"])
        if age < timedelta(minutes=12) and run["status"] in {
            "queued", "in_progress", "waiting", "pending"
        }:
            return False
        if run.get("conclusion") == "success" and age < timedelta(minutes=3):
            return False
    return True


def tick(repo, token, now, earliest):
    # If a timer is removed or bypassed, stop instead of spinning new jobs.
    if now.timestamp() < earliest:
        raise RuntimeError("Scan timer ran too early. Check GitHub environment wait timers.")
    is_open = market_hours(now)
    # Hourly idle checks outside FX hours. Return to the short timer before
    # the Sunday open, even when DST changes during the weekend.
    weekend = not (is_open or market_hours(now + timedelta(minutes=65)))
    delay = 54 if weekend else 3
    # Keep the timer independent of broker failures and the research queue.
    health._api_request(
        f"https://api.github.com/repos/{repo}/actions/workflows/scanner-clock.yml/dispatches",
        token=token, method="POST", payload={
            "ref": "main", "inputs": {
                "earliest": str(int(now.timestamp()) + 60 * delay), "weekend": str(weekend).lower()
            }
        },
    )
    if not is_open:
        print("FX weekend closure. Timer remains active.")
        return
    workflow = "live-signals.yml"
    if due(health.fetch_runs(repo, token, workflow, recent_only=True), now):
        health.dispatch_workflow(repo, token, workflow, "main")
        print("Requested a live scan on main.")
    else:
        print("A scan is already active or recently succeeded.")


if __name__ == "__main__":
    tick(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"],
         datetime.now(timezone.utc), int(os.environ.get("EARLIEST") or "0"))
