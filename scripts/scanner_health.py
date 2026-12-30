#!/usr/bin/env python3
"""Assess live-scanner health against its intended checkpoint and recover stale scans."""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, time as clock_time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


UTC = timezone.utc
LONDON = ZoneInfo("Europe/London")
NOMINAL_RUNS_24H = 24 * 12
MINIMUM_HEALTHY_RUNS_24H = 42  # one success per M15 close in a typical session
FRESHNESS_MINUTES = 20  # staleness after which a recovery scan is dispatched
POLL_SECONDS = 10  # interval between recovery outcome polls


def parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def latest_scheduled_checkpoint(
    now: datetime,
    *,
    event_name: str,
    hour: int = 18,
    minute: int = 45,
) -> datetime:
    """Return the intended weekday checkpoint, or now for a manual run."""

    now = now.astimezone(UTC)
    if event_name != "schedule":
        return now
    local_now = now.astimezone(LONDON)
    candidate = datetime.combine(
        local_now.date(),
        clock_time(hour=hour, minute=minute),
        tzinfo=LONDON,
    )
    if local_now < candidate or candidate.weekday() >= 5:
        candidate -= timedelta(days=1)
        while candidate.weekday() >= 5:
            candidate -= timedelta(days=1)
    return candidate.astimezone(UTC)


def _sorted_runs(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(runs, key=lambda row: parse_timestamp(row["created_at"]), reverse=True)


def evaluate_runs(
    runs: list[dict[str, Any]],
    *,
    now: datetime,
    checkpoint: datetime,
    freshness_minutes: int = FRESHNESS_MINUTES,
    minimum_runs_24h: int = MINIMUM_HEALTHY_RUNS_24H,
) -> dict[str, Any]:
    """Classify a run-history snapshot without performing network operations."""

    now = now.astimezone(UTC)
    checkpoint = checkpoint.astimezone(UTC)
    ordered = _sorted_runs(runs)
    cutoff = now - timedelta(hours=24)
    recent = [row for row in ordered if parse_timestamp(row["created_at"]) >= cutoff]
    successful = [
        row
        for row in ordered
        if row.get("status") == "completed" and row.get("conclusion") == "success"
    ]
    active = [
        row
        for row in ordered
        if row.get("status") in {"queued", "in_progress", "waiting", "pending"}
    ]
    latest = ordered[0] if ordered else None
    latest_success = successful[0] if successful else None
    latest_active = active[0] if active else None
    freshness = timedelta(minutes=freshness_minutes)
    current_fresh = bool(
        latest_success and now - parse_timestamp(latest_success["created_at"]) <= freshness
    )
    recent_active = bool(
        latest_active and now - parse_timestamp(latest_active["created_at"]) <= freshness
    )
    checkpoint_candidates = [
        row
        for row in successful
        if abs(parse_timestamp(row["created_at"]) - checkpoint) <= freshness
    ]
    checkpoint_run = (
        min(
            checkpoint_candidates,
            key=lambda row: abs(parse_timestamp(row["created_at"]) - checkpoint),
        )
        if checkpoint_candidates
        else None
    )
    checkpoint_covered = checkpoint_run is not None
    successful_recent = sum(row.get("conclusion") == "success" for row in recent)
    failed_recent = sum(row.get("conclusion") == "failure" for row in recent)
    cancelled_recent = sum(row.get("conclusion") == "cancelled" for row in recent)
    delay_minutes = max(0.0, (now - checkpoint).total_seconds() / 60)
    reasons: list[str] = []
    if not current_fresh and not recent_active:
        reasons.append("no successful or active scan within the last 20 minutes")
    if not checkpoint_covered:
        reasons.append("no successful scan within 20 minutes of the intended checkpoint")
    if successful_recent < minimum_runs_24h:
        reasons.append(
            f"only {successful_recent} successful scans in 24 hours; minimum is {minimum_runs_24h}"
        )
    if any(
        parse_timestamp(newer["created_at"]) - parse_timestamp(older["created_at"]) > freshness
        for newer, older in zip(successful, successful[1:])
        if parse_timestamp(older["created_at"]) >= cutoff
    ):
        reasons.append("gap between successful scans exceeded the freshness window")
    if failed_recent:
        reasons.append(f"{failed_recent} scanner run(s) failed in the last 24 hours")
    if cancelled_recent:
        reasons.append(f"{cancelled_recent} scanner run(s) were cancelled in the last 24 hours")
    # A late heartbeat start is itself GitHub scheduler delay, not a scanner
    # problem; the delay stays visible in the rendered header and report but
    # does not drive the health state.

    needs_recovery = not current_fresh and not recent_active
    if needs_recovery:
        state = "UNHEALTHY"
    elif reasons:
        state = "DEGRADED"
    else:
        state = "HEALTHY"

    def age_minutes(row: dict[str, Any] | None) -> float | None:
        if row is None:
            return None
        return round((now - parse_timestamp(row["created_at"])).total_seconds() / 60, 1)

    return {
        "schema_version": 2,
        "generated_at_utc": now.replace(microsecond=0).isoformat(),
        "generated_at_london": now.astimezone(LONDON).replace(microsecond=0).isoformat(),
        "checkpoint_utc": checkpoint.replace(microsecond=0).isoformat(),
        "checkpoint_london": checkpoint.astimezone(LONDON).replace(microsecond=0).isoformat(),
        "heartbeat_delay_minutes": round(delay_minutes, 1),
        "state": state,
        "healthy": state == "HEALTHY",
        "needs_recovery": needs_recovery,
        "reasons": reasons,
        "latest_run": None if latest is None else {**latest, "age_minutes": age_minutes(latest)},
        "latest_success": (
            None
            if latest_success is None
            else {**latest_success, "age_minutes": age_minutes(latest_success)}
        ),
        "latest_active": (
            None
            if latest_active is None
            else {**latest_active, "age_minutes": age_minutes(latest_active)}
        ),
        "checkpoint_run": checkpoint_run,
        "checkpoint_covered": checkpoint_covered,
        "last_24_hours": {
            "total": len(recent),
            "successful": successful_recent,
            "failed": failed_recent,
            "cancelled": cancelled_recent,
            "minimum_healthy": minimum_runs_24h,
            "nominal_schedule": NOMINAL_RUNS_24H,
        },
    }


def _api_request(
    url: str,
    *,
    token: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "wickless-scanner-health/2",
        },
        method=method,
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read()
        return None if not body else json.loads(body)


def fetch_runs(repository: str, token: str, workflow: str, *, recent_only=False) -> list[dict[str, Any]]:
    # A five-minute scanner exceeds one 100-run page before midday. Deduplicate
    # any overlap when a new run starts between page requests.
    rows = {}
    cutoff = datetime.now(UTC) - timedelta(hours=24)
    for page in range(1, 11):
        result = _api_request(
            f"https://api.github.com/repos/{repository}/actions/workflows/{workflow}/runs"
            f"?branch=main&per_page=100&page={page}",
            token=token,
        )
        batch = result["workflow_runs"]
        for run in batch:
            if (run.get("display_title") != "Scanner data check (dry run)"
                    and run.get("conclusion") != "skipped"):
                rows[run["id"]] = run
        if recent_only or len(batch) < 100 or parse_timestamp(batch[-1]["created_at"]) < cutoff:
            break
    return _sorted_runs(list(rows.values()))


def dispatch_workflow(repository: str, token: str, workflow: str, ref: str) -> None:
    _api_request(
        f"https://api.github.com/repos/{repository}/actions/workflows/{workflow}/dispatches",
        token=token,
        method="POST",
        payload={"ref": ref},
    )


def wait_for_recovery(
    repository: str,
    token: str,
    workflow: str,
    *,
    before_ids: set[int],
    existing_active_id: int | None,
    timeout_seconds: int = 300,
) -> dict[str, Any] | None:
    """Wait for any run started after the dispatch to reach a conclusion.

    Returns ``{"recovered": True, "run": row}`` when a run completes
    successfully, ``{"recovered": False, "run": row}`` when runs complete but
    only with non-success conclusions (for example the dispatch was cancelled
    by a scheduled tick that has not finished yet), or ``None`` when nothing
    completed before the deadline.
    """
    deadline = time.monotonic() + timeout_seconds
    latest_completion: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        runs = _sorted_runs(fetch_runs(repository, token, workflow))
        candidates = [
            row
            for row in runs
            if int(row["id"]) not in before_ids
            or (
                existing_active_id is not None
                and int(row["id"]) == existing_active_id
            )
        ]
        for row in candidates:
            if row.get("status") == "completed":
                latest_completion = row
                if row.get("conclusion") == "success":
                    return {"recovered": True, "run": row}
        time.sleep(POLL_SECONDS)
    if latest_completion is not None:
        return {"recovered": False, "run": latest_completion}
    return None


def post_discord(webhook: str, message: str) -> None:
    body = json.dumps(
        {"content": message, "allowed_mentions": {"parse": []}}
    ).encode("utf-8")
    for attempt in range(1, 4):
        request = urllib.request.Request(
            webhook,
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "wickless-scanner-health/2",
            },
            method="POST",
        )
        try:
            urllib.request.urlopen(request, timeout=20).read()
            return
        except (urllib.error.HTTPError, urllib.error.URLError):
            if attempt == 3:
                raise
            time.sleep(2 ** (attempt - 1))


def render_message(report: dict[str, Any]) -> str:
    icon = {"HEALTHY": "🫀", "DEGRADED": "⚠️", "UNHEALTHY": "❌"}[report["state"]]
    latest = report.get("latest_run")
    latest_text = "no run found"
    latest_url = None
    if latest:
        latest_text = (
            f"{latest.get('conclusion') or latest.get('status')} "
            f"{latest['age_minutes']:.1f} minutes ago"
        )
        latest_url = latest.get("html_url")
    checkpoint_run = report.get("checkpoint_run")
    checkpoint_text = "missed"
    if checkpoint_run:
        delta = (
            parse_timestamp(checkpoint_run["created_at"])
            - parse_timestamp(report["checkpoint_utc"])
        ).total_seconds() / 60
        checkpoint_text = f"success {delta:+.1f} minutes from checkpoint"
    recent = report["last_24_hours"]
    lines = [
        f"{icon} **Wickless scanner heartbeat — {report['state']}**",
        f"UTC: `{report['generated_at_utc']}`",
        f"London: `{report['generated_at_london']}`",
        (
            f"Checkpoint: `{report['checkpoint_london']}` | "
            f"heartbeat delay {report['heartbeat_delay_minutes']:.1f} minutes"
        ),
        f"Latest live scan · {latest_text}",
    ]
    if latest_url:
        lines.append(f"Latest run: {latest_url}")
    lines.extend(
        (
            f"Checkpoint coverage: {checkpoint_text}",
            (
                "Last 24h: "
                f"{recent['total']} runs | {recent['successful']} success | "
                f"{recent['failed']} failed | {recent['cancelled']} cancelled "
                f"(healthy minimum {recent['minimum_healthy']}; nominal {recent['nominal_schedule']})"
            ),
        )
    )
    recovery = report.get("recovery")
    if recovery:
        recovery_line = f"Recovery: {recovery['status']}"
        if recovery.get("url"):
            recovery_line += f" | {recovery['url']}"
        lines.append(recovery_line)
    if report["reasons"]:
        lines.append("Reason: " + "; ".join(report["reasons"][:4]))
    lines.append("Scanner availability only. Research and strategy validation are reported separately.")
    message = "\n".join(lines)
    if len(message) > 2000:
        raise RuntimeError("Scanner health message exceeds Discord's 2,000-character limit")
    return message


def missed_close(runs: list[dict[str, Any]], now: datetime) -> bool:
    """Request one recovery only for the current session's latest candle."""
    close = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
    opened = close - timedelta(minutes=15)
    london = opened.astimezone(LONDON)
    ny = opened.astimezone(ZoneInfo("America/New_York"))
    if london.weekday() >= 5 or not (
        clock_time(8) <= london.time() < clock_time(17)
        or clock_time(5) <= ny.time() < clock_time(13, 30)
    ):
        return False
    for row in runs:
        created = parse_timestamp(row["created_at"])
        if created >= close and (
            row.get("conclusion") == "success" or row.get("event") == "workflow_dispatch"
        ):
            return False
        if row.get("status") in {"queued", "in_progress", "waiting", "pending"} and (
            now - created < timedelta(minutes=12)
        ):
            return False
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--workflow", default="live-signals.yml")
    parser.add_argument("--ref", default="main")
    parser.add_argument("--event-name", default="workflow_dispatch")
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--recovery-timeout-seconds", type=int, default=300)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    token = os.environ.get("GH_TOKEN")
    webhook = os.environ.get("DISCORD_WEBHOOK_URL")
    if not token:
        raise SystemExit("GH_TOKEN is not configured")
    now = datetime.now(UTC)
    checkpoint = latest_scheduled_checkpoint(now, event_name=args.event_name)
    runs = fetch_runs(args.repository, token, args.workflow)
    if args.watch:
        recover = missed_close(runs, now)
        if recover:
            dispatch_workflow(args.repository, token, args.workflow, args.ref)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps({
            "checked_at": now.isoformat(), "recovery_dispatched": recover,
        }) + "\n", encoding="utf-8")
        return 0
    report = evaluate_runs(runs, now=now, checkpoint=checkpoint)

    if report["needs_recovery"]:
        before_ids = {int(row["id"]) for row in runs}
        dispatch_workflow(args.repository, token, args.workflow, args.ref)
        recovery = wait_for_recovery(
            args.repository,
            token,
            args.workflow,
            before_ids=before_ids,
            existing_active_id=None,
            timeout_seconds=args.recovery_timeout_seconds,
        )
        refreshed_now = datetime.now(UTC)
        refreshed_runs = fetch_runs(args.repository, token, args.workflow)
        report = evaluate_runs(
            refreshed_runs,
            now=refreshed_now,
            checkpoint=checkpoint,
        )
        if recovery is not None and recovery["recovered"]:
            run_row = recovery["run"]
            if run_row.get("event") == "workflow_dispatch":
                recovery_status = "recovery dispatch succeeded"
            else:
                recovery_status = "recovered by a scheduled scan"
            report["recovery"] = {
                "status": recovery_status,
                "run_id": run_row["id"],
                "url": run_row.get("html_url"),
            }
        elif report["needs_recovery"]:
            # Still no fresh or active scan after the wait window: report the
            # scanner as unhealthy rather than forcing UNHEALTHY when a
            # scheduled scan merely cancelled the dispatch.
            detail = "automatic recovery did not succeed"
            if recovery is not None:
                run_row = recovery["run"]
                detail += f" ({run_row.get('conclusion') or run_row.get('status')})"
            else:
                detail += " (no scan completed within the wait window)"
            report["reasons"].insert(0, detail)
        else:
            # The dispatch itself was superseded, but a fresh scan is present.
            report["recovery"] = {
                "status": "recovery superseded by a fresh scan",
            }

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    message = render_message(report)
    print(message)
    if webhook:
        post_discord(webhook, message)
    return 1 if report["state"] == "UNHEALTHY" else 0


if __name__ == "__main__":
    raise SystemExit(main())
