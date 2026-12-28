from __future__ import annotations

import copy
from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from autoresearch import adaptive, attempts, continuous, evaluator, grid0657, history, nightly_batch, rolling
from autoresearch.phase1_validation import _ledger_trial_count, policy_profile_sha256
from autoresearch.run_experiment import _append_ledger, _read_ledger
from autoresearch.verify_scope import verify


class AdaptiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.book = self.root / "playbook.md"
        self.runs = self.root / "runs"
        self.runs.mkdir()
        self.log = self.root / "results.jsonl"
        base = evaluator.load_policy(nightly_batch.HERE / "walk_forward_policy.json")
        self.policy = rolling.extend(base, date(2026, 11, 1), dict.fromkeys(rolling.FX, "0" * 64))
        (self.runs / "search-policy.json").write_text(json.dumps(self.policy))
        self.profile = policy_profile_sha256(self.policy)

    def record(self, key="1", *, trades=70, net=15, outcome=None, passed=False):
        return {
            "run_id": key, "outcome_sha256": outcome or key,
            "generated_at_utc": "2026-12-28T00:00:00+00:00",
            "status": "keep" if passed else "discard",
            "production_release_sha": self.policy["production_baseline_sha"],
            "validation_profile_sha256": self.profile,
            "candidate": {"name": "parent-" + key, "parameters": dict(grid0657.CENTRE),
                          "description": "Original idea."},
            "acceptance_gates": {"passed": passed, "checks": {
                "maximum_overall_drawdown_r": passed, "neighbourhood_robustness": passed,
            }},
            "objective": {"total_trades": trades, "total_net_r": net, "overall_profit_factor": 1.6,
                          "negative_overall_drawdown_r": -3, "worst_fold_net_r": -1},
        }

    def test_rank_uses_only_current_positive_sufficient_distinct_search_outcomes(self):
        good = self.record()
        bad = [self.record("small", trades=59), self.record("negative", net=-1),
               self.record("duplicate", net=8, outcome="1"),
               dict(self.record("old"), validation_profile_sha256="stale"),
               dict(self.record("old-release"), production_release_sha="stale")]
        self.assertEqual(adaptive.parents([good, *bad], self.policy), [good])
        other = self.record("other")
        other["candidate"]["parameters"]["exit_rule"] = "half"
        choices = adaptive.generate([good, other], self.policy, self.book, 20)
        self.assertEqual(len(choices), 20)
        good["forward_check"] = {"net_r": -999}
        self.assertEqual(choices, adaptive.generate([good, other], self.policy, self.book, 20))
        self.assertEqual(sum(not item["parents"] for item in choices), 4)
        self.assertTrue(any(len(item["parents"]) == 2 for item in choices))
        self.assertTrue(all(key in ("1", "other") for item in choices for key in item["parent_run_ids"]))

    def test_refill_even_without_static_grid_or_profitable_seed(self):
        with patch.object(nightly_batch, "proposal_space", return_value=[]):
            self.assertTrue(continuous.ready(self.root, "", "42"))
            for _ in range(3):
                plan = nightly_batch.plan_proposals(
                    self.log, 20, self.book, policy=self.policy, incumbent_objective=None,
                    optimizer_policy=None, adaptive_search=True,
                )
                self.assertEqual(plan.optimizer["generated"], 20)
                for trial in plan.proposals:
                    evaluator.validate_parameters(trial.parameters)
                    row = self.record(trial.name, net=-3)
                    row["candidate"]["parameters"] = trial.parameters
                    _append_ledger(self.log, row)
            records, _ = _read_ledger(self.log)
            self.assertEqual(len({adaptive.fingerprint(r["candidate"]["parameters"]) for r in records}), 60)

    def test_manual_exclusions_and_explicit_defaults_do_not_create_duplicates(self):
        self.book.write_text("## Do not try\n- target: pause\n- protective-stop: pause\n")
        proposals = adaptive.generate([self.record()], self.policy, self.book, 20)
        self.assertEqual(len(proposals), 20)
        for item in proposals:
            self.assertFalse({"target", "protective-stop"} &
                             set(attempts.parameter_categories(item["parameters"])))
        self.assertEqual(adaptive.fingerprint(grid0657.SEED),
                         adaptive.fingerprint(dict(grid0657.ANCHOR, reward_risk=2)))
        self.assertFalse(adaptive.generate([], {}, self.book, 20))

    def summary(self):
        row = self.record(passed=True)
        return {
            "optimizer": {"generated": 1},
            "best_experiment": {**row, "candidate": row["candidate"]["name"],
                                "parameters": grid0657.CENTRE, "overall": {"net_r": 15}},
            "forward_check": {
                "start_utc": "2026-11-02", "end_utc_exclusive": "2026-12-27",
                "challenger": {"name": "parent-1", "parameters": grid0657.CENTRE,
                               "fx": {"trades": 20, "net_r": 2, "ambiguous_exits": 0}},
            },
        }

    def test_search_net_profit_alone_or_mismatched_holdout_cannot_stop_search(self):
        self.assertIsNotNone(adaptive.finalist(self.summary()))
        for key, value in (("net_r", 0), ("net_r", -1), ("trades", 0), ("ambiguous_exits", 1)):
            summary = self.summary()
            summary["forward_check"]["challenger"]["fx"][key] = value
            self.assertIsNone(adaptive.finalist(summary))
        for key, value in (("status", "discard"), ("candidate", "wrong"), ("parameters", {}),
                           ("acceptance_gates", {"passed": True, "checks": {"some_gate": True}})):
            summary = self.summary()
            summary["best_experiment"][key] = value
            self.assertIsNone(adaptive.finalist(summary))

    def test_verified_winner_halts_remaining_batches_and_future_handoffs(self):
        def run_batch(argv, *, forward_loader, checkpoint):
            row = self.record(passed=True)
            report = copy.deepcopy(row)
            row["report_sha256"] = evaluator.report_digest(report)
            checkpoint["reports"]["1"] = report
            checkpoint["summaries"].append(self.summary())
            _append_ledger(self.log, row)
            return 0

        with patch.object(nightly_batch, "_run_batch", side_effect=run_batch) as run:
            state = continuous.run(self.root, [], "42", 4)
            self.assertEqual(run.call_count, 1)
        self.assertFalse(state["continue"])
        self.assertEqual(state["winner"]["candidate"], "parent-1")
        self.assertTrue((self.runs / "winner.json").is_file())
        self.assertIn("1", history.load(self.runs / state["archive"])["reports"])
        self.assertFalse(continuous.ready(self.root, "42", "43"))
        self.assertFalse(continuous.ready(self.root, "", "44"))

    def test_rotation_preserves_chain_counts_and_both_logs(self):
        book = self.root / "attempts.log"
        for i in range(3):
            _append_ledger(self.log, self.record(str(i)))
            records, digest = _read_ledger(self.log)
            attempts.sync_attempts_from_ledger(book, records)
            history.rotate(self.root, limit=1)
            self.assertEqual((records, digest), _read_ledger(self.log))
            self.assertEqual(_ledger_trial_count(self.log), i + 1)
            self.assertEqual(len(attempts.read_attempts(book)), i + 1)
        with history.writer(self.log, records, digest):
            _append_ledger(self.log, self.record("4"))
            self.assertEqual(_ledger_trial_count(self.log), 4)
        self.assertEqual(len(_read_ledger(self.log)[0]), 4)
        history.segments(self.root)[1].rename(self.runs / "missing")
        with self.assertRaisesRegex(ValueError, "segment"):
            _read_ledger(self.log)
        self.assertEqual(verify(["autoresearch/runs/history/00000001.json.gz",
                                 "autoresearch/runs/batches/2026-12-28/42.json.gz",
                                 "autoresearch/runs/forbidden.json.gz"]),
                         ["autoresearch/runs/forbidden.json.gz"])
