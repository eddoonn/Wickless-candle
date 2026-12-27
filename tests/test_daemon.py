from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch
from datetime import datetime, timezone

from run_daemon import run_once, seconds_until_next_scan


UTC = timezone.utc


class DaemonTimingTests(unittest.TestCase):
    def test_start_during_grace_window_catches_recent_close(self):
        now = datetime(2026, 7, 30, 8, 0, 8, tzinfo=UTC)
        self.assertEqual(seconds_until_next_scan(now), 12)

    def test_partial_refresh_excludes_preexisting_files_for_unavailable_market(self):
        with patch("run_daemon.refresh", return_value={"eurusd": Path("data")}), \
                patch("run_daemon.scan_markets", return_value=(0, 0)) as scan:
            run_once(data_dir=Path("data"), state_path=Path("state"),
                     instruments=["gbpusd", "eurusd"], dry_run=True)
        self.assertEqual(scan.call_args.kwargs["instruments"], ["eurusd"])

    def test_aligns_to_next_fifteen_minute_close_with_grace(self) -> None:
        now = datetime(2026, 7, 30, 8, 3, 10, tzinfo=UTC)
        self.assertEqual(seconds_until_next_scan(now, grace_seconds=20), 730)

    def test_rolls_across_hour(self) -> None:
        now = datetime(2026, 7, 30, 8, 59, 50, tzinfo=UTC)
        self.assertEqual(seconds_until_next_scan(now, grace_seconds=20), 30)


if __name__ == "__main__":
    unittest.main()
