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
from scripts.system_health import verify_search_policy


class CrossFeedTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        base = evaluator.load_policy(nightly_batch.HERE / "walk_forward_policy.json")
        self.policy = rolling.extend(base, date(2026, 11, 1), dict.fromkeys(rolling.FX, "0"*64))
        hashes = json.loads(Path(cal.__file__).with_name("calendar_2025.json").read_bytes())
        hashes["Dukascopy"].update(cal.MINUTE_HASHES)
        hashes["FXOpen"] = cal.fxopen_hashes()
        with patch.object(cal, "full_manifest", return_value=hashes):
            self.policy[cf.KEY] = cf.profile(self.root)
        self.settings = self.policy[cf.KEY]
        self.trades = [dict(pair=pair, order_id=str(i), exit_time_utc=f"2025-{month:02}-05T01:00:00+00:00",
                            net_r_after_costs=1 if month <= 9 else -1, ambiguous=False)
                       for month in range(1, 13) for i, pair in enumerate(cal.FULL)]
        self.year = cf.compare(self.trades, self.trades, self.trades, self.policy)

    def test_health_verifies_generated_profile_and_catches_policy_drift(self):
        base = evaluator.load_policy(nightly_batch.HERE / "walk_forward_policy.json")
        self.assertEqual(verify_search_policy(base, self.policy), policy_profile_sha256(self.policy))
        for change in ("symbol", "hash", "gate", "seed", "fold"):
            p = json.loads(json.dumps(self.policy))
            if change == "symbol":
                p[cf.KEY]["matched_pairs"].pop()
            if change == "hash":
                p[cf.KEY]["hashes"]["Dukascopy"]["USDCHF"] = "0" * 64
            if change == "gate":
                p[cf.KEY]["minimum_profitable_months"] = 1
            if change == "seed":
                p[cf.KEY]["seed"]["parameters"]["reward_risk"] = 3
            if change == "fold":
                p["folds"].pop()
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "protected settings"):
                verify_search_policy(base, p)
        self.policy.pop(cf.KEY)
        self.assertEqual(verify_search_policy(base, self.policy), policy_profile_sha256(self.policy))

    def test_shortlist_includes_originals_once(self):
        self.assertEqual(len(cf.SHORTLIST), 40)
        self.assertEqual(cf.SHORTLIST[cf.SEED_RUN]["name"], cf.SEED_NAME)
        self.assertEqual(len(set(cf.REPLAYS)), 39)
        self.assertNotIn(cf.SEED_RUN, cf.REPLAYS)
        self.assertIn("fbe0e9c98e432632", cf.REPLAYS)

    def test_all_twenty_one_histories_are_reused_across_experiments(self):
        cf._prices.cache_clear()
        self.addCleanup(cf._prices.cache_clear)
        with patch.object(cal, "read", return_value=([], [])) as read:
            for _ in range(2):
                cf.evaluate(self.root, self.policy, cf.SEED)
            self.assertEqual(read.call_count, 21)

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

    def test_one_strong_feed_cannot_hide_losses_or_thin_coverage(self):
        bad = [dict(t, net_r_after_costs=-1) for t in self.trades]
        for weak in (cf.compare(bad, self.trades, self.trades, self.policy),
                     cf.compare(self.trades, bad, self.trades, self.policy),
                     cf.compare(self.trades, self.trades, bad, self.policy),
                     cf.compare(self.trades[:8], self.trades, self.trades, self.policy),
                     cf.compare(self.trades, self.trades, self.trades[:8], self.policy)):
            self.assertFalse(weak["consistent"])
            self.assertIsNone(rb.pick([self.record(weak)], self.policy))
            self.assertFalse(adaptive.parents([self.record(weak)], self.policy))
        self.assertTrue(self.year["consistent"])
        self.assertEqual(self.year["joint_profitable_months"], 9)
        self.assertEqual(self.year["exness"]["early_net_r"], 49)

    def test_consistency_and_earlier_period_influence_ranking_without_later_prices(self):
        late = [dict(t, net_r_after_costs=-1 if t["exit_time_utc"][5:7] <= "07" else 2)
                for t in self.trades]
        weak = cf.compare(late, self.trades, self.trades, self.policy)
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
            cf.compare([dict(self.trades[0], exit_time_utc="2026-11-01T00:00:00+00:00")], [], [], self.policy)

    def test_third_feed_limits_score_and_joint_months_and_must_be_verified(self):
        # Move one positive month to October on the third feed only.
        changed = [dict(t, net_r_after_costs=-t["net_r_after_costs"]
                        if t["exit_time_utc"][5:7] in ("09", "10") else t["net_r_after_costs"])
                   for t in self.trades]
        year = cf.compare(self.trades, self.trades, changed, self.policy)
        self.assertEqual(year["joint_profitable_months"], 8)
        self.assertTrue(year["consistent"])
        self.assertIn("FXOpen", cf.line(year))
        self.assertLess(cf.score(year, 100), cf.score(self.year, 100))
        self.assertLess(cf.score(dict(year, fxopen=dict(year["fxopen"], net_r=1)), 100),
                        cf.score(year, 100))
        year.pop("fxopen")
        self.assertIsNone(cf.score(year, 100))
        self.assertIsNone(rb.pick([self.record(year)], self.policy))
        self.settings["hashes"].pop("FXOpen")
        with self.assertRaisesRegex(ValueError, "protected settings"):
            verify_search_policy(evaluator.load_policy(nightly_batch.HERE / "walk_forward_policy.json"),
                                 self.policy)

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

    def test_replays_supply_new_parents_without_writing_or_rescoring_the_old_ledger(self):
        args = SimpleNamespace(runs=self.root, data_root=self.root, ledger=self.root / "results.jsonl")
        source = self.record(self.year, name=cf.REPLAYS[0])
        source["candidate"] = dict(name="earlier", description="original",
                                   parameters=dict(cf.SEED, reward_risk=1.3), source_sha256="0"*64)
        source["validation_profile_sha256"] = "stale"

        def replay(candidate, data_root, policy):
            result = self.record(self.year)
            result.update(candidate=vars(candidate), production_baseline_sha=policy["production_baseline_sha"],
                          folds={}, overall={"net_r": 10 if candidate.name == "earlier" else 6})
            result["validation"]["profile_sha256"] = policy_profile_sha256(policy)
            if candidate.name == cf.SEED_NAME:
                result["objective"]["total_net_r"] = -5
            return result

        with patch.object(evaluator, "evaluate", side_effect=replay) as evaluate, \
                patch.object(nightly_batch, "_read_ledger", return_value=([source], "hash")):
            rows = nightly_batch._calendar_replays(args, self.policy)
            self.assertEqual([r["run_id"] for r in rows], [source["run_id"]])
            self.assertEqual(adaptive.parents([source, *rows], self.policy), rows)
            snapshot = nightly_batch._research_snapshot(args, self.policy, None, rows)
            self.assertTrue(snapshot["calendar_replay"])
            self.assertEqual(snapshot["name"], "earlier")
            self.assertEqual(nightly_batch._calendar_replays(args, self.policy), rows)
            self.assertEqual(evaluate.call_count, 2)
            self.assertEqual(source["validation_profile_sha256"], "stale")
            self.assertFalse(args.ledger.exists())
            self.assertIsNone(rb.pick([source], self.policy))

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
