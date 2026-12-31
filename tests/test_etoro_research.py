import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from autoresearch import etoro_archive as archive, etoro_worker as worker
from etoro_feed import Failure


class ResearchTests(unittest.TestCase):
    def test_history_failure_never_sets_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            output.touch()
            summary = Path(tmp) / "summary"
            with patch.dict(os.environ, GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(summary)), \
                    patch.object(archive, "Store"), patch.object(archive, "Feed"), \
                    patch.object(archive, "prepare", side_effect=Failure("eToro HTTP 503")):
                archive.main()
            self.assertEqual(output.read_text().strip(), "waiting=true")
            self.assertIn("No experiments", summary.read_text())

    def test_first_batch_and_refill(self):
        batch = worker.proposals([])
        self.assertEqual(len(batch), 80)
        self.assertEqual(batch[0]["name"], "adapt-bbe0cbc8c130aea6")
        self.assertTrue(set(worker.SEEDS).issubset({r["name"] for r in batch}))
        self.assertIn("production-baseline", {r["name"] for r in batch})
        for i, row in enumerate(batch):
            row.update(metrics=worker.cross_feed._metrics([]), issues=["coverage"], signature=str(i))
        batch[0]["metrics"].update(net_r=10, active_months=10, trades=65, profitable_months=9)
        more = worker.proposals(batch)
        self.assertEqual(len(more), 80)
        self.assertGreaterEqual(sum(r["parent"] == worker.BENCHMARK for r in more), 32)
        self.assertEqual(len({worker.adaptive.fingerprint(r["parameters"]) for r in batch + more}), 160)

    def test_calendar_identity_and_monthly_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = {pair: {"sha256": pair} for pair in worker.cal.FULL}
            path = root / "manifest.json"
            path.write_text(json.dumps(manifest))
            with patch.object(worker, "OUT", root / "study"), patch.object(worker, "ROOT", root), \
                    patch.object(worker.cross_feed, "_trades", return_value=[]) as simulate, \
                    patch.dict(os.environ, GITHUB_RUN_ID="mock", GITHUB_STEP_SUMMARY=""):
                worker.run(2)
                worker.run(2)
                self.assertEqual(simulate.call_count, 4)
                for call in simulate.call_args_list:
                    self.assertEqual(call.args[0], "eToro")
                    self.assertEqual(set(call.args[1]["hashes"]), {"eToro"})
                self.assertIn("2025-12", (worker.OUT / "README.md").read_text())
                summary = json.loads((worker.OUT / "leaderboard.json").read_text())
                self.assertEqual(summary["trials"], 4)
                self.assertEqual(summary["passed_2025"], 0)
                manifest["EURUSD"]["sha256"] = "changed"
                path.write_text(json.dumps(manifest))
                with self.assertRaisesRegex(ValueError, "History changed"):
                    worker.run(2)
                del manifest["EURUSD"]
                path.write_text(json.dumps(manifest))
                with self.assertRaisesRegex(ValueError, "Incomplete"):
                    worker.run(2)

    def test_no_execution_credentials_in_worker(self):
        workflow = Path(".github/workflows/etoro-history.yml").read_text()
        self.assertIn("steps.history.outputs.ready == 'true'", workflow)
        self.assertNotIn("ETORO_USER_KEY", workflow.split("- name: Run eToro experiments")[1])
        self.assertNotIn("WICKLESS_DEMO:", workflow)
        self.assertIn("vars.WICKLESS_CONTINUOUS_RESEARCH == 'true'", workflow)
