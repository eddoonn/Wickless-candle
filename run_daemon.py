#!/usr/bin/env python3
"""Run the wickless scanner continuously, aligned to finalized 15m candles."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

import wickless_bot
from live_data import refresh
from live_scan import dual_timezone_discord_payload
from wickless_bot import (
    DEFAULT_MAX_SIGNAL_AGE_SECONDS,
    LIVE_INSTRUMENTS,
    TIMEFRAME_MINUTES,
    scan_markets,
)


UTC = timezone.utc
STOP = False


def _request_stop(_signum: int, _frame: object) -> None:
    global STOP
    STOP = True


def seconds_until_next_scan(now: datetime, grace_seconds: int = 20) -> float:
    """Return seconds until the next candle close plus a feed grace period."""

    now = now.astimezone(UTC)
    if not 0 <= grace_seconds < TIMEFRAME_MINUTES * 60:
        raise ValueError("Grace period must fit within a candle")
    boundary = now.replace(minute=now.minute // TIMEFRAME_MINUTES * TIMEFRAME_MINUTES,
                           second=0, microsecond=0)
    grace_end = boundary + timedelta(seconds=grace_seconds)
    if now < grace_end:
        return (grace_end - now).total_seconds()
    target = grace_end + timedelta(minutes=TIMEFRAME_MINUTES)
    return max(1.0, (target - now).total_seconds())


def run_once(
    *,
    data_dir: Path,
    state_path: Path,
    instruments: Sequence[str],
    dry_run: bool,
    as_of: datetime | None = None,
) -> tuple[int, int]:
    ready = refresh(data_dir, instruments=instruments, now=as_of)
    now = (as_of or datetime.now(UTC)).astimezone(UTC)
    return scan_markets(
        data_dir=data_dir,
        instruments=list(ready),
        state_path=state_path.with_suffix(".dry-run.json") if dry_run else state_path,
        as_of=now,
        max_signal_age_seconds=DEFAULT_MAX_SIGNAL_AGE_SECONDS,
        state_retention_days=14,
        webhook_url=os.getenv("DISCORD_WEBHOOK_URL"),
        dry_run=dry_run,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(".runtime-data"))
    parser.add_argument("--state", type=Path, default=Path(".signal-state/seen.json"))
    parser.add_argument(
        "--instruments",
        nargs="+",
        default=list(LIVE_INSTRUMENTS),
        choices=LIVE_INSTRUMENTS,
    )
    parser.add_argument("--grace-seconds", type=int, default=20)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run immediately once; useful for deployment health checks",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.dry_run and not os.getenv("DISCORD_WEBHOOK_URL"):
        print("error: DISCORD_WEBHOOK_URL is missing", file=sys.stderr)
        return 2

    wickless_bot.discord_payload = dual_timezone_discord_payload
    for event in (signal.SIGINT, signal.SIGTERM):
        signal.signal(event, _request_stop)

    while not STOP:
        if not args.once:
            delay = seconds_until_next_scan(
                datetime.now(UTC),
                grace_seconds=args.grace_seconds,
            )
            print(f"Next scan in {delay:.1f}s", flush=True)
            deadline = time.monotonic() + delay
            while not STOP and time.monotonic() < deadline:
                time.sleep(min(1.0, deadline - time.monotonic()))
        if STOP:
            break
        try:
            found, posted = run_once(
                data_dir=args.data_dir,
                state_path=args.state,
                instruments=args.instruments,
                dry_run=args.dry_run,
            )
            print(f"Scan complete: {found} fresh, {posted} newly handled", flush=True)
        except (OSError, ValueError, RuntimeError) as error:
            print(f"Scan failed: {error}", file=sys.stderr, flush=True)
            if args.once:
                return 1
        if args.once:
            break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
