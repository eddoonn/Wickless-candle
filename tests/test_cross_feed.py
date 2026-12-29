import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from autoresearch import adaptive, calendar_data as cal, cross_feed as cf
from autoresearch import evaluator, nightly_batch, research_benchmark as rb, rolling
from autoresearch.phase1_validation import policy_profile_sha256


class PairedTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        base = evaluator.load_policy(nightly_batch.HERE / "walk_forward_policy.json")
        self.policy = rolling.extend(base, date(2026, 11, 1), dict.fromkeys(rolling.FX, "0"*64))
        hashes = json.loads(Path(cal.__file__).with_name("calendar_2025.json").read_bytes())
        with patch.object(cal, "manifest", return_value=hashes):
            self.policy[cf.KEY] = cf.profile(self.root)
        self.settings = self.policy[cf.KEY]
        self.trades = [dict(pair=pair, order_id=str(i), exit_time_utc=f"2025-{month:02}-05T01:00:00+00:00",
                            net_r_after_costs=1 if month <= 9 else -1, ambiguous=False)
                       for month in range(1, 13) for i, pair in enumerate(cal.COMMON)]
        self.year = cf.compare(self.trades, self.trades, self.policy)

    def record(self, year, name="test"):
        return {
            "run_id": name, "candidate": {"parameters": cf.SEED, "name": name},
            "effect": "trade-changed", "outcome_sha256": name,
            "objective": {"total_net_r": 18, "total_trades": 75, "worst_fold_net_r": -1,
                          "negative_overall_drawdown_r": -3},
            "validation": {"diagnostics": {"fold_count": 15, "profitable_fold_count": 11},
                           cf.KEY: year},
            "acceptance_gates": {"checks": dict.fromkeys(rb.COVERAGE, True)},
            "validation_profile_sha256": policy_profile_sha256(self.policy),
            "production_release_sha": self.policy["production_baseline_sha"],
        }

    def test_one_strong_feed_or_unmatched_profit_cannot_hide_losses(self):
        bad = [dict(t, net_r_after_costs=-1) for t in self.trades]
        extra = [dict(t, pair="USDCHF", net_r_after_costs=25) for t in self.trades[:6]]
        mismatch = cf.compare(bad+extra, self.trades, self.policy)
        self.assertGreater(mismatch["exness"]["net_r"], 0)
        self.assertLess(mismatch["exness_matched"]["net_r"], 0)
        for weak in (mismatch, cf.compare(self.trades, bad, self.policy),
                     cf.compare(self.trades[:8], self.trades, self.policy)):
            self.assertFalse(weak["consistent"])
            self.assertIsNone(rb.pick([self.record(weak)], self.policy))
            self.assertFalse(adaptive.parents([self.record(weak)], self.policy))
        self.assertTrue(self.year["consistent"])
        self.assertEqual(self.year["joint_profitable_months"], 9)
        self.assertEqual(self.year["exness"]["early_net_r"], 35)

    def test_consistency_and_earlier_period_influence_ranking_without_later_prices(self):
        late = [dict(t, net_r_after_costs=-1 if t["exit_time_utc"][5:7] <= "07" else 2)
                for t in self.trades]
        weak = cf.compare(late, self.trades, self.policy)
        self.assertTrue(weak["positive"] and weak["covered"])
        self.assertFalse(weak["consistent"] or weak["early_positive"])
        first = self.record(weak, "weak")
        first["forward_check"] = {"net_r": 1000}
        best = self.record(self.year, "stable")
        best["forward_check"] = {"net_r": -1000}
        self.assertIs(rb.pick([first, best], self.policy), best)
        self.assertEqual(adaptive.parents([first, best], self.policy), [best, first])
        self.assertGreater(cf.score(self.year, 1), cf.score({**self.year, "joint_profitable_months": 2}, 1))
        old = dict(best, validation_profile_sha256="other")
        self.assertIsNone(rb.pick([old], self.policy))
        self.assertFalse(adaptive.parents([dict(best, effect="no-effect")], self.policy))
        with self.assertRaisesRegex(ValueError, "outside"):
            cf.compare([dict(self.trades[0], exit_time_utc="2026-11-01T00:00:00+00:00")], [], self.policy)

    def test_new_profile_seeds_first_batch_and_retains_exploration(self):
        old = dict(self.record(self.year), validation_profile_sha256="old")
        path = self.root / "playbook.md"
        path.write_text("")
        for records, count in (([old], 12), ([old, self.record(self.year)], 8)):
            plan = adaptive.generate(records, self.policy, path, 16)
            self.assertEqual(sum(t["selection"] == "benchmark variation" for t in plan), count)
            self.assertEqual(sum(not t["parents"] for t in plan), 4)
            self.assertEqual(plan[0]["parents"], [cf.SEED_NAME])
            ids = {adaptive.fingerprint(t["parameters"]) for t in plan}
            self.assertEqual(len(ids), 16)
            self.assertNotIn(adaptive.fingerprint(cf.SEED), ids)
            reserved = [p["parameters"] for p in plan]
            nxt = adaptive.generate(records, self.policy, path, 16, reserved=reserved)
            self.assertFalse(ids.intersection(adaptive.fingerprint(p["parameters"]) for p in nxt))

    def test_frozen_reference_replayed_once_per_profile_and_verified(self):
        args = SimpleNamespace(runs=self.root, data_root=self.root)

        def replay(candidate, data_root, policy):
            return {"candidate": {"name": candidate.name, "parameters": candidate.parameters},
                    "validation": {"profile_sha256": policy_profile_sha256(policy)}}

        with patch.object(evaluator, "evaluate", side_effect=replay) as evaluate:
            first = nightly_batch._seed_report(args, self.policy)
            self.assertEqual(first, nightly_batch._seed_report(args, self.policy))
            evaluate.assert_called_once()
            self.settings["minimum_profitable_months"] = 8
            second = nightly_batch._seed_report(args, self.policy)
            self.assertNotEqual(first, second)
            self.assertEqual(evaluate.call_count, 2)
            path = args.runs / "calendar-seed.json"
            saved = json.loads(path.read_bytes())
            saved["report"]["candidate"]["parameters"]["reward_risk"] = 3
            path.write_text(json.dumps(saved))
            with self.assertRaisesRegex(ValueError, "Invalid calendar benchmark"):
                nightly_batch._seed_report(args, self.policy)

    def test_paired_check_is_required_in_strict_validation_and_finalist(self):
        fail = dict(self.year, consistent=False)
        with patch.object(evaluator, "_load_fold_data", return_value=(
                {pair: ([], []) for pair in evaluator.FOREX_MAJORS}, [])), \
                patch("autoresearch.phase1_validation._ledger_trial_count", return_value=1), \
                patch.object(cf, "evaluate", return_value=fail) as evaluate:
            r = evaluator.evaluate(evaluator.Candidate("example", "test", cf.SEED, "0"*64),
                                   data_root=self.root, policy=self.policy)
        evaluate.assert_called_once()
        self.assertFalse(r["acceptance_gates"]["checks"]["calendar_2025_consistency"])
        self.assertEqual(r["validation"][cf.KEY], fail)
        self.assertEqual(r["overall"]["trades"], 0)
        self.assertEqual(r["overall"]["net_r"], 0)
        best = self.record(fail)
        best.update(status="keep", overall={"net_r": 4}, parameters={}, candidate="example",
                    acceptance_gates={"passed": True, "checks": {"calendar_2025_consistency": True,
                                                                 "neighbourhood_robustness": True}})
        summary = {"best_experiment": best, "forward_check": {
            "challenger": {"name": "example", "parameters": {},
                           "fx": {"trades": 5, "net_r": 4, "ambiguous_exits": 0}},
            "start_utc": "2026-11-02", "end_utc_exclusive": "2026-12-28"}}
        self.assertIsNone(adaptive.finalist(summary))
        best["validation"][cf.KEY] = self.year
        self.assertIsNotNone(adaptive.finalist(summary))
