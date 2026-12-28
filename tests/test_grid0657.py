from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import no_wick_research as engine
from autoresearch import evaluator, grid0657 as grid, nightly_batch, rolling
from autoresearch.phase1_validation import neighbour_parameter_sets
from autoresearch.phase2_optimizer import parameter_distance

T = datetime(2026, 7, 6, 0, tzinfo=timezone.utc)


def candle(i, low=1.0998, high=1.1002, close=1.1):
    return engine.Bar(T + timedelta(minutes=i * 15), 1.1, high, low, close)


def order(side="BUY"):
    direction = 1 if side == "BUY" else -1
    return engine.PendingOrder(
        order_id="abc", instrument="eurusd", side=side, pattern="wickless",
        signal_index=0, signal_time_utc=T.isoformat(), entry=1.1,
        stop=1.1 - direction * .001, target=1.1 + direction * .002, risk=.001,
        signal_trend=direction, atr_15m=.001, risk_pips=10, stop_distance_atr=1,
        origin_zone_low=1.0999, origin_zone_high=1.1001, zone_touched=False,
        touch_bar_number=None, body_ratio=.9, wick_size_ticks=0,
        wickless_range_atr=1, close_location=.1, quality_score=95,
    )


class StudyTests(unittest.TestCase):
    def test_legacy_protection_bounds_and_managed_targets(self):
        for params in (
            {"reward_risk": 1.5}, {"stop_mode": "confirmed_pivot"},
            {"exit_rule": "half"}, {"session_filter": "london"},
            *({**grid.SEED, **p} for p in [
                {"reward_risk": 3.1}, {"reward_risk": .8}, {"stop_buffer_ticks": 6},
                {"exit_rule": "half", "reward_risk": 1}, {"use_session": False},
                {"entry_model": "zone_reclaim"}, {"slippage_ticks": 0},
                {"maximum_cost_to_risk_ratio": .5}, {"confirm_tf": "m5"},
            ]),
        ):
            with self.subTest(params=params), self.assertRaises(evaluator.CandidateError):
                evaluator.validate_parameters(params)
        candidate = evaluator.Candidate("study", "test", grid.SEED, "hash")
        with self.assertRaisesRegex(evaluator.CandidateError, "rolling policy"):
            evaluator.evaluate(candidate, data_root=Path("."))
        safety = evaluator.safety_for(grid.SEED)
        self.assertEqual(set(evaluator.IMMUTABLE_SAFETY) - set(safety),
                         {"reward_risk", "stop_mode", "stop_buffer_ticks"})

    def test_seed_first_then_single_changes_then_optimizer_without_repeats(self):
        rows = list(grid.study_parameters())
        self.assertEqual(len(rows), 822)
        self.assertEqual(grid.INITIAL_COUNT, 20)
        self.assertEqual(rows[0], grid.SEED)
        self.assertTrue(all(len(r) == 4 for r in rows[1:20]))
        self.assertEqual({k for r in rows[1:20] for k in r if k not in grid.SEED},
                         {name for name, _ in grid.AXES})
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            def plan(expanded=True):
                return nightly_batch.plan_proposals(
                    root / "log", 20, root / "book",
                    policy={"research_profile": grid.PROFILE} if expanded else {},
                    incumbent_objective=None, optimizer_policy=None,
                ).proposals

            self.assertTrue(all("research_track" not in p.parameters for p in plan(False)))
            self.assertEqual([p.parameters for p in plan()], rows[:20])
            signatures = {nightly_batch.parameter_signature(r) for r in rows[:20]}
            with patch.object(nightly_batch, "tested_signatures", return_value=signatures):
                self.assertTrue(all(p.parameters in rows[20:] for p in plan()))
            (root / "book").write_text("## Do not try\n- target: paused.\n", encoding="utf-8")
            self.assertTrue(all("reward_risk" not in p.parameters for p in plan()))

    def test_validation_and_optimizer_vary_real_parameters(self):
        params = dict(grid.SEED, reward_risk=1.5, session_filter="london")
        candidate = evaluator.Candidate("study", "test", params, "hash")
        variants = neighbour_parameter_sets(evaluator, candidate, 4)
        self.assertEqual({v["research_track"] for v in variants}, {"grid-0657"})
        self.assertEqual({v["reward_risk"] for v in variants}, {1.25, 1.5, 1.75})
        self.assertIn("union", {v["session_filter"] for v in variants})
        self.assertGreater(parameter_distance({}, params, params), 0)

    def test_refinements_are_novel_and_start_with_isolated_changes(self):
        first = list(grid.study_parameters())
        self.assertEqual(first[666], grid.CENTRE)
        extra = list(grid.refinements())
        self.assertEqual(len(extra), 8849)
        def effective(row):
            return grid.ResearchConfig(**row)

        original = {effective(row) for row in first}
        settings = {effective(row) for row, _ in extra}
        self.assertFalse(original.intersection(settings))
        self.assertEqual(len(settings), len(extra))
        near = [p for p, distance in extra if distance == 1]
        self.assertEqual(len(near), 20)
        for row in near:
            centre = vars(effective(grid.CENTRE))
            self.assertEqual(sum(v != centre[k] for k, v in vars(effective(row)).items()), 1)

        tried = {nightly_batch.parameter_signature(p) for p in first}
        with TemporaryDirectory() as tmp, patch.object(
            nightly_batch, "tested_signatures", return_value=tried
        ):
            def plan():
                return nightly_batch.plan_proposals(
                    Path(tmp) / "ledger", 20, Path(tmp) / "book",
                    policy={"research_profile": grid.PROFILE},
                    incumbent_objective=None, optimizer_policy=None,
                )
            self.assertEqual([p.parameters for p in plan().proposals], near)
            tried.update(nightly_batch.parameter_signature(p) for p in near)
            next_batch = plan().proposals
            self.assertEqual(len(next_batch), 20)
            self.assertTrue(all(p.name.startswith("g0657-ref-") for p in next_batch))
            self.assertTrue(all(nightly_batch.parameter_signature(p.parameters) not in tried
                                for p in next_batch))

    def test_ten_of_fifteen_months_no_special_month_no_reduction_to_total(self):
        base = evaluator.load_policy(nightly_batch.HERE / "walk_forward_policy.json")
        policy = rolling.extend(base, date(2026, 11, 1), dict.fromkeys(rolling.FX, "a" * 64))
        reports = {f["name"]: {"metrics": {"trades": 6 if i < 10 else 0, "net_r": 0}}
                   for i, f in enumerate(policy["folds"])}
        overall = dict(trades=60, profit_factor=2, maximum_drawdown_r=2,
                       maximum_pair_trade_share=.25, distinct_pairs=5, ambiguous_exits=0)

        def gates():
            return evaluator.acceptance_gates(fold_reports=reports, overall=overall, policy=policy)

        self.assertTrue(gates()["passed"])
        self.assertNotIn("june_2026_minimum_trades", gates()["checks"])
        self.assertNotIn("july_2026_minimum_trades", gates()["checks"])
        reports["august_2025"]["metrics"]["trades"] = 1
        reports["september_2025"]["metrics"]["trades"] = 11
        self.assertFalse(gates()["checks"]["minimum_active_months"])
        overall["trades"] = 59
        self.assertFalse(gates()["checks"]["minimum_total_trades"])

    def test_session_subsets_use_independent_dst_clocks(self):
        for session, expected in (("london", [True, True, False]),
                                  ("new_york", [False, True, True])):
            study = grid.Study(grid.ResearchConfig(**grid.SEED, session_filter=session))
            study.prepare([], [])
            self.assertEqual([study.allows(0, candle(i * 4), 1) for i in (7, 12, 17)], expected)
            winter = replace(candle(28), timestamp=T.replace(month=1, hour=7))
            self.assertFalse(study.allows(0, winter, 1))

    def test_confirmation_waits_for_complete_utc_groups(self):
        for tf, hours in (("h1", 1), ("h4", 4)):
            width = hours * 4
            bars = [candle(i, high=1.2, close=1.1 + i * .001) for i in range(width * 3)]
            study = grid.Study(grid.ResearchConfig(confirm_tf=tf, ema_length=2, ema_slope_lookback=1))
            study.prepare(bars, [])
            self.assertFalse(study.allows(0, bars[2 * width - 2], 1))
            self.assertTrue(study.allows(0, bars[2 * width - 1], 1))
            self.assertFalse(study.allows(0, bars[2 * width - 1], -1))
            bars.pop(width + 1)
            study.prepare(bars, [])
            self.assertFalse(study.allows(0, bars[2 * width - 2], 1))

    def test_atr_and_efficiency_use_only_completed_pre_signal_bars(self):
        trend = [candle(i, high=1.3, close=1.1 + i * .001) for i in range(121)]
        study = grid.Study(grid.ResearchConfig(volatility_filter="high", min_efficiency=.2))
        study.prepare(trend, [1.] * 119 + [1.21, .001])
        self.assertTrue(study.allows(120, trend[120], 1))
        study.prepare(trend, [1.] * 120 + [2.])
        self.assertFalse(study.allows(120, trend[120], 1))
        flat = [candle(i) for i in range(121)]
        study.prepare(flat, [1.] * 119 + [1.5, 2.])
        self.assertFalse(study.allows(120, flat[120], 1))

    def test_long_half_then_breakeven_next_bar_with_slippage_and_reset(self):
        study = grid.Study(grid.ResearchConfig(exit_rule="half_be"))
        touch = candle(1, low=1.0995, high=1.1011)
        self.assertEqual(study.exit(order(), T, touch, touch), (None, False))
        trade, ambiguous = study.exit(order(), T, candle(2), candle(2))
        self.assertFalse(ambiguous)
        self.assertEqual((trade.gross_r, trade.net_r_after_costs), (.5, .48))
        self.assertAlmostEqual(trade.partial_price, 1.101)
        self.assertEqual(trade.final_price, 1.1)
        self.assertEqual(trade.exit_reason, "HALF_THEN_BREAKEVEN")
        self.assertIsNone(study.trigger)

    def test_short_uses_ask_and_one_trade_for_two_targets(self):
        study = grid.Study(grid.ResearchConfig(exit_rule="half"))
        drop = candle(1, low=1.0978)
        self.assertEqual(study.exit(order("SELL"), T, drop, candle(1)), (None, False))
        trade, ambiguous = study.exit(order("SELL"), T, drop, drop)
        self.assertFalse(ambiguous)
        self.assertEqual((trade.gross_r, trade.net_r_after_costs), (1.5, 1.48))

    def test_stop_precedes_ambiguous_partial_and_final(self):
        study = grid.Study(grid.ResearchConfig(exit_rule="half_be"))
        for high in (1.1011, 1.1021):
            both = candle(1, low=1.0989, high=high)
            trade, ambiguous = study.exit(order(), T, both, both)
            self.assertTrue(ambiguous)
            self.assertIsNone(trade.partial_price)
            self.assertEqual(trade.net_r_after_costs, -1.02)
            self.assertIsNone(study.trigger)
