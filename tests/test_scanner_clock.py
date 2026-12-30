import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from scripts import scanner_clock as clock, scanner_health as health, strategy_status

ROOT = Path(__file__).resolve().parents[1]


class ClockTests(unittest.TestCase):
    now = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)

    def test_one_handoff_on_main_and_deduplication(self):
        with patch.object(health, "_api_request") as api, patch.object(health, "fetch_runs", return_value=[]), \
                patch.object(health, "dispatch_workflow") as send:
            clock.tick("a/b", "fixture", self.now, 0)
            send.assert_called_once_with("a/b", "fixture", "live-signals.yml", "main")
            api.assert_called_once()
            self.assertIn("scanner-clock.yml", api.call_args.args[0])
            payload = api.call_args.kwargs["payload"]
            self.assertEqual(payload["inputs"]["weekend"], "false")
            with self.assertRaisesRegex(RuntimeError, "too early"):
                clock.tick("a/b", "fixture", self.now, int(payload["inputs"]["earliest"]))
            api.assert_called_once()
        row = {"created_at":self.now.isoformat(), "status":"in_progress"}
        self.assertFalse(clock.due([row], self.now))
        self.assertFalse(clock.due([dict(row, status="completed", conclusion="success")], self.now))
        self.assertTrue(clock.due([dict(row, status="completed", conclusion="failure")], self.now))

    def test_weekend_and_dst_hours(self):
        for stamp, expected in [
            ("2026-12-25T21:59:00+00:00", True), ("2026-12-25T22:00:00+00:00", False),
            ("2026-12-27T21:59:00+00:00", False), ("2026-12-27T22:00:00+00:00", True),
            ("2026-07-12T20:59:00+00:00", False), ("2026-07-12T21:00:00+00:00", True),
        ]:
            self.assertEqual(clock.market_hours(datetime.fromisoformat(stamp)), expected)
        with patch.object(health, "_api_request") as api, patch.object(health, "dispatch_workflow") as send:
            clock.tick("a/b", "fixture", self.now.replace(day=26), 0)
            send.assert_not_called()
            self.assertEqual(api.call_args.kwargs["payload"]["inputs"]["weekend"], "true")

    def test_real_runs_paginate_and_exclude_dry_runs(self):
        now = datetime.now(timezone.utc)
        rows = [dict(id=i, created_at=(now-timedelta(minutes=i)).isoformat()) for i in range(101)]
        rows[0]["display_title"] = "Scanner data check (dry run)"
        pages = [{"workflow_runs":rows[:100]}, {"workflow_runs":rows[99:]}]
        with patch.object(health, "_api_request", side_effect=pages):
            runs = health.fetch_runs("a/b","fixture","live-signals.yml")
        self.assertEqual([r["id"] for r in runs], list(range(1,101)))

    def test_timer_workflow_is_switchable_and_never_accesses_discord(self):
        workflow = (ROOT/".github/workflows/scanner-clock.yml").read_text(encoding="utf8")
        for text in ("deployment: false", "wickless-scan-interval", "WICKLESS_CONTINUOUS_SCANNER",
                     "WICKLESS_SCANNER_MODE != 'docker'", "cancel-in-progress: false"):
            self.assertIn(text, workflow)
        self.assertNotIn("secrets.", workflow)
        self.assertNotIn("contents: write", workflow)

    def test_research_report_identifies_the_fallback_and_all_three_feeds(self):
        summary = json.loads((ROOT/"reports/production-backtest/latest/summary.json").read_bytes())
        policy = json.loads((ROOT/"autoresearch/policy.json").read_bytes())
        year = {key: {"net_r": 1, "profitable_months": 7} for key in ("exness", "dukascopy", "fxopen")}
        year["joint_profitable_months"] = 5
        report = {"candidate": {"name": "example"}, "validation": {"calendar_2025": year},
                  "production_baseline_sha": summary["production_release_sha"],
                  "folds": {}, "overall": {"net_r": 4}, "acceptance_gates": {"passed": False}}
        leader = {"role": "research-only", "score": None, "name": "example", "report": report}
        text = strategy_status.render(summary, policy, leader)
        self.assertIn("No eligible research leader", text)
        self.assertIn("2025 FXOpen", text)
        self.assertIn("all three in 5/12", text)
        leader["score"] = 0.5
        self.assertIn("Research leader `example`", strategy_status.render(summary, policy, leader))
        year.pop("fxopen")
        self.assertIn("No comparable", strategy_status.render(summary, policy, leader))

    def test_backtest_and_research_are_distinct(self):
        summary = json.loads((ROOT/"reports/production-backtest/latest/summary.json").read_bytes())
        policy = json.loads((ROOT/"autoresearch/policy.json").read_bytes())
        msg = strategy_status.render(summary,policy,None)
        self.assertIn("Production defaults", msg)
        self.assertIn("No comparable research snapshot", msg)
        self.assertLess(len(msg), 2000)
        self.assertIn("Live strategy unchanged", strategy_status.production_message())
