from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from autoresearch import continuous as worker, evaluator, nightly_batch, rolling
from autoresearch.run_experiment import _append_ledger, _read_ledger


ROOT = Path(__file__).resolve().parents[1]


class ContinuousTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.runs = self.root / "runs"
        self.runs.mkdir()
        self.ledger = self.root / "results.jsonl"

    def record(self, i, *, tamper=False):
        report = {"test": i}
        _append_ledger(self.ledger, {
            "run_id": str(i), "candidate": {"parameters": {"ema_length": 40 + i}},
            "status": "discard", "report_sha256": evaluator.report_digest(report),
        })
        (self.runs / f"{i}.json").write_text(json.dumps({} if tamper else report))

    def test_stale_dispatch_and_rerun_do_not_duplicate_chain(self):
        self.assertTrue(worker.ready(self.root, "", "12"))
        (self.runs / worker.STATE).write_text('{"run_id": "12"}')
        self.assertFalse(worker.ready(self.root, "10", "13"))
        self.assertFalse(worker.ready(self.root, "", "12"))
        self.assertTrue(worker.ready(self.root, "12", "13"))
        with patch.object(nightly_batch, "proposal_space", return_value=[]):
            self.assertFalse(worker.ready(self.root, "12", "13"))

    def test_last_partial_batch_stops_and_ledger_is_verified(self):
        grid = [nightly_batch.Proposal(str(i), "test", {"ema_length": 40 + i})
                for i in (1, 2)]
        loaders = []

        def batch(argv, *, forward_loader):
            loaders.append(forward_loader)
            self.record(len(loaders))
            return 0

        with patch.object(nightly_batch, "proposal_space", return_value=grid), \
                patch.object(nightly_batch, "_run_batch", side_effect=batch):
            state = worker.run(self.root, [], "12", 4)
        self.assertEqual(len(loaders), 2)
        self.assertIs(loaders[0], loaders[1])
        self.assertEqual(state["tested"], 2)
        self.assertEqual(state["untested"], 0)
        self.assertFalse(state["continue"])
        self.assertEqual(state["ledger_sha256"], _read_ledger(self.ledger)[1])

    def test_only_verified_progress_can_dispatch(self):
        with patch.object(nightly_batch, "_run_batch", side_effect=lambda *a, **k: self.record(1)):
            state = worker.run(self.root, [], "1", 1)
            self.assertTrue(state["continue"])
            self.assertEqual(state["tested"], 1)
            with self.assertRaisesRegex(RuntimeError, "Repeated settings"):
                worker.run(self.root, [], "2", 1)
        self.assertEqual(json.loads((self.runs / worker.STATE).read_text())["run_id"], "1")

    def test_fail_closed_without_progress_or_on_corrupt_report(self):
        for result in [0, 1]:
            with patch.object(nightly_batch, "_run_batch", return_value=result):
                with self.assertRaises(RuntimeError):
                    worker.run(self.root, [], "2", 1)
        with patch.object(nightly_batch, "_run_batch", side_effect=lambda *a, **k: self.record(3, tamper=True)):
            with self.assertRaisesRegex(RuntimeError, "Report does not match"):
                worker.run(self.root, [], "2", 1)
        self.assertFalse((self.runs / worker.STATE).exists())

    def test_shared_inputs_are_scoped_and_parameter_sensitive(self):
        original = worker.engine.trend_series
        first, second = [], []
        with patch.object(rolling, "load_forward", return_value=()) as read:
            with self.assertRaisesRegex(ValueError, "stop"):
                with worker.shared_inputs() as loader:
                    loader("snapshot")
                    loader("snapshot")
                    read.assert_called_once()
                    series = worker.engine.trend_series
                    args = dict(filter_name="none", ema_length=40, slope_lookback=3)
                    result = series(first, **args)
                    self.assertIs(result, series(first, **args))
                    self.assertIsNot(result, series(second, **args))
                    args["ema_length"] = 50
                    self.assertIsNot(result, series(first, **args))
                    raise ValueError("stop")
        self.assertIs(original, worker.engine.trend_series)

    def test_only_successful_public_main_worker_can_chain_and_daily_summary_remains(self):
        workflows = ROOT / ".github/workflows"
        workflow = (workflows / "autoresearch-nightly.yml").read_text(encoding="utf8")
        self.assertIn("WICKLESS_CONTINUOUS_RESEARCH", workflow)
        self.assertIn("github.ref == 'refs/heads/main'", workflow)
        self.assertIn("!github.event.repository.private", workflow)
        self.assertIn("needs.research.outputs.advance == 'true'", workflow)
        self.assertIn("needs.research.result == 'success'", workflow)
        self.assertIn("env.RUN_MODE == 'continuous' && github.event_name == 'schedule'", workflow)
        self.assertIn("-f silent=true -f continuous=true", workflow)
        self.assertEqual(workflow.count("gh workflow run"), 1)
        for name in ("autoresearch-nightly.yml", "ml-learning.yml"):
            self.assertIn("queue: max", (workflows / name).read_text(encoding="utf8"))
        self.assertNotIn("actions: write", workflow.split("  continue-research:")[0])
