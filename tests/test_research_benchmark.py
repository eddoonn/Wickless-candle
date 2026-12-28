import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from autoresearch import adaptive, evaluator, grid0657, history, nightly_batch, research_benchmark as research, rolling
from autoresearch.phase1_validation import policy_profile_sha256


class ResearchBenchmarkTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.runs = Path(folder.name)
        base = evaluator.load_policy(nightly_batch.HERE / "walk_forward_policy.json")
        self.policy = rolling.extend(base, date(2026, 11, 1), dict.fromkeys(rolling.FX, "0" * 64))
        self.profile = policy_profile_sha256(self.policy)
        self.reference = self.report("production-baseline", -22.84, 31.39, 187, 4, 15)
        self.tested = self.report("adapt-bbe0cbc8c130aea6", 15.638144, 4.094167, 64, 9, 12)
        self.stronger = self.report("adapt-0c7b9f27a15eb6d1", 23.356207, 3.364657, 76, 11, 13)

    def report(self, name, net, dd, trades, months, active):
        checks = {key: True for key in research.COVERAGE}
        checks.update(maximum_ambiguous_exits=False, maximum_overall_drawdown_r=dd <= 4,
                      minimum_overall_profit_factor=net > 20, neighbourhood_robustness=False)
        return {
            "production_baseline_sha": self.policy["production_baseline_sha"],
            "candidate": {"name": name, "description": name, "parameters": {"research_track": "grid-0657"}},
            "acceptance_gates": {"passed": False, "checks": checks},
            "validation": {"profile_sha256": self.profile,
                           "diagnostics": {"profitable_fold_count": months, "fold_count": 15},
                           "neighbourhood_robustness": {"status": "not-run-base-gates-failed"}},
            "objective": {"total_net_r": net, "negative_overall_drawdown_r": -dd,
                          "total_trades": trades, "worst_fold_net_r": -3},
            "overall": {"net_r": net, "maximum_drawdown_r": dd, "trades": trades,
                        "profit_factor": 1.49574578, "ambiguous_exits": 1},
            "folds": {str(i): {"metrics": {"trades": 3 if i < active else 1,
                                          "net_r": 1 if i < months else -1}} for i in range(15)},
        }

    def row(self, report):
        return {**report, "production_release_sha": self.policy["production_baseline_sha"],
                "validation_profile_sha256": self.profile, "status": "discard", "effect": "trade-changed",
                "run_id": report["candidate"]["name"], "outcome_sha256": report["candidate"]["name"],
                "report_sha256": evaluator.report_digest(report)}

    def test_replay_picks_profitable_challenger_without_lifting_strict_veto(self):
        before = research.snapshot([], self.policy, self.runs, self.reference)
        row = self.row(self.tested)
        after = research.snapshot([row], self.policy, self.runs, self.reference,
                                  {"reports": {row["run_id"]: self.tested}})
        self.assertIsNone(before["score"])
        self.assertAlmostEqual(after["score"], 2.29176934)
        self.assertEqual(after["source_run_id"], row["run_id"])
        output = {**row, **research.summary(self.tested), "candidate": row["run_id"]}
        outputs = [output]
        selection = research.selection(outputs, self.policy, before, after)
        self.assertTrue(output["research_pick"] and output["new_research_benchmark"])
        self.assertEqual(output["status"], "discard")
        summary = {"benchmark": research.summary(self.reference), "incumbent": research.summary(self.reference),
                   "tested": 1, "trade_changed": 1, "funnel_only": 0, "no_effect": 0, "kept": 0,
                   "london_date": "2026-12-28", "experiments": outputs, "research_selection": selection,
                   "best_experiment": nightly_batch.select_best_experiment(outputs, self.policy)}
        self.assertIs(summary["best_experiment"], output)
        message = nightly_batch.discord_summary(summary)
        for text in ("New research benchmark **adapt-bbe0cbc8c130aea6**", "+38.48R", "4.0942R",
                     "1.4957", "9/15 profitable months", "neighbour check pending"):
            self.assertIn(text, message)
        self.assertNotIn("DISCARD", message)
        summary["forward_check"] = {"challenger": {"name": output["candidate"],
                                    "parameters": output["parameters"], "fx": {"net_r": 50}}}
        self.assertIsNone(adaptive.finalist(summary))

    def test_full_history_retains_stronger_leader_and_recovers_verified_archive(self):
        good, best = self.row(self.tested), self.row(self.stronger)
        history.store(self.runs / "batches/2026-12-28/100.json.gz",
                      {"reports": {best["run_id"]: self.stronger}})
        rows = [best, good]
        saved = research.snapshot(rows, self.policy, self.runs, self.reference)
        self.assertEqual(saved["report"], self.stronger)
        self.assertEqual(adaptive.parents(rows, self.policy, limit=1), [best])
        chosen = {**good, "candidate": good["run_id"]}
        result = research.selection([chosen], self.policy, saved, saved)
        self.assertFalse(result["changed"])
        self.assertEqual(result["batch_pick"], chosen["candidate"])
        self.assertFalse(chosen["new_research_benchmark"])
        (self.runs / research.FILE).write_text(json.dumps({**saved, "report": self.tested}))
        with self.assertRaisesRegex(ValueError, "Cannot verify"):
            research.snapshot(rows, self.policy, self.runs, self.reference)

    def test_excludes_incompatible_sparse_and_failed_coverage_results(self):
        row = self.row(self.tested)
        invalid = [{**row, "production_release_sha": "old"}, {**row, "validation_profile_sha256": "old"},
                   {**row, "category": "baseline"}, {**row, "effect": "no-effect"},
                   {**row, "effect": "funnel-only"}, {**row, "validation": None}, self.row(self.reference)]
        for change in ({"total_trades": 59}, {"total_net_r": 0}, {"total_net_r": float("nan")}):
            invalid.append({**row, "objective": {**row["objective"], **change}})
        for key in research.COVERAGE:
            checks = {**row["acceptance_gates"]["checks"], key: False}
            invalid.append({**row, "acceptance_gates": {"checks": checks}})
        self.assertIsNone(research.pick(invalid, self.policy))
        self.assertEqual(research.snapshot(invalid, self.policy, self.runs, self.reference)["report"],
                         self.reference)

    def test_near_passes_cannot_crowd_out_first_parent_or_use_later_results(self):
        row = self.row(self.tested)
        other = self.row(self.report("nearly-passed", 5, 3, 180, 10, 15))
        other["acceptance_gates"]["checks"]["minimum_overall_profit_factor"] = True
        other["later_fx"] = {"net_r": 1000}
        row["later_fx"] = {"net_r": -1000}
        tie = {**row, "run_id": "later"}
        self.assertIs(research.pick([other, row, tie], self.policy), row)
        self.assertEqual(adaptive.parents([other, row, tie], self.policy), [row, other])
        self.assertGreater(research.rank(self.row(self.stronger), self.policy), research.rank(row, self.policy))

    def test_worker_retries_best_parent_if_first_proposal_was_already_tested(self):
        best, other = self.row(self.stronger), self.row(self.tested)
        best["candidate"]["parameters"] = dict(grid0657.CENTRE)
        other["candidate"]["parameters"] = dict(grid0657.CENTRE, exit_rule="half")
        book = self.runs / "playbook.md"
        book.write_text("")
        first = adaptive.generate([other, best], self.policy, book, 16)[0]
        fresh = adaptive.generate([other, best], self.policy, book, 16, reserved=[first["parameters"]])
        self.assertNotEqual(first["parameters"], fresh[0]["parameters"])
        self.assertEqual(fresh[0]["parent_run_ids"], [best["run_id"]])
        self.assertEqual(sum(not proposal["parents"] for proposal in fresh), 4)

    def test_saturated_neighbourhood_still_uses_remaining_benchmark_variation(self):
        row = self.row(self.stronger)
        params = row["candidate"]["parameters"] = adaptive.canonical({
            "ema_slope_lookback": 3, "min_efficiency": 0.1, "stop_buffer_ticks": 2,
            "session_filter": "london", "reward_risk": 1.4,
        })
        book = self.runs / "playbook.md"
        book.write_text("")
        variants = list(adaptive._leader_variants(params))
        # This configuration has 25 nearby single changes and 273 pairs.
        # Reserve every nearby setting except the very last pair.
        self.assertEqual(len({adaptive.fingerprint(v) for v in variants[:298]}), 298)
        for tested in (297, 298):
            first = adaptive.generate([row], self.policy, book, 16, reserved=variants[:tested])[0]
            self.assertEqual(first["parent_run_ids"], [row["run_id"]])
            self.assertEqual(first["parameters"], variants[tested])


if __name__ == "__main__":
    unittest.main()
