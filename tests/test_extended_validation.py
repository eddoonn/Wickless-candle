import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from autoresearch.extended_validation import check_coverage, months_before
from oanda_feed import history
from wickless_bot import INSTRUMENTS
from wickless_ml import phase3_training as ml
from wickless_ml.training import DatasetRow, chronological_split

ROOT = Path(__file__).resolve().parents[1]
UTC = timezone.utc


def sample(i, moment, fold, hours=1):
    return DatasetRow(
        timestamp_utc=moment.isoformat(), fold=fold, pair="EURUSD", order_id=str(i),
        label=int(i % 3 == 0), realized_r=1.9 if i % 3 == 0 else -1.05,
        features={name: float((i + j) % 11) / 11 for j, name in enumerate(ml.FEATURE_NAMES)},
        exit_time_utc=(moment + timedelta(hours=hours)).isoformat(),
    )


class ValidationTests(unittest.TestCase):
    def test_sparse_last_month_keeps_groups_intact_and_purges_late_labels(self):
        start = datetime(2026, 4, 1, tzinfo=UTC)
        rows = [sample(i, start + timedelta(days=i if i < 18 else i + 12),
                       "apr" if i < 18 else "may") for i in range(20)]
        rows[9] = sample(9, start + timedelta(days=9), "apr", hours=48)
        rows[11] = sample(11, start + timedelta(days=10), "apr")
        fit, selection = ml.calibration_subsplit(rows, ["apr", "may"])
        self.assertEqual((len(fit), len(selection)), (9, 10))
        self.assertLess(max(row.exit_time_utc for row in fit), selection[0].timestamp_utc)
        self.assertEqual(selection[0].timestamp_utc, selection[1].timestamp_utc)

    def test_labels_resolved_in_holdout_are_excluded_from_calibration(self):
        rule = json.loads((ROOT / "autoresearch/walk_forward_policy.json").read_text())
        row = sample(1, datetime(2026, 5, 31, 23, tzinfo=UTC), "may_2026", hours=2)
        self.assertEqual(chronological_split([row], rule)[:3], ([], [], []))

    def test_unusable_threshold_cannot_win_even_on_a_good_holdout(self):
        stamp = datetime(2025, 8, 1, tzinfo=UTC)
        rows = [sample(i, stamp + timedelta(days=i), "sample") for i in range(90)]
        policy = json.loads((ROOT / "wickless_ml/policy.json").read_text())
        policy["training"].update(iterations=10, boosting_estimators=3)
        with patch.object(ml, "_decision", return_value="REJECT"):
            result, model = ml.evaluate_splits(
                rows[:50], rows[50:60], rows[60:70], rows[70:],
                validation_policy={}, learning_policy=policy, qa=[], generated=stamp,
            )
        self.assertEqual(result["status"], "REJECT")
        self.assertFalse(result["historical_validation"]["gates"]["selection_threshold_validated"])
        self.assertEqual(result["baseline_breakdown"]["all"]["trades"], 90)
        with tempfile.TemporaryDirectory(dir=ml.HERE) as temp:
            root = Path(temp)
            ml._register(result, model, stamp, policy, root / "registry.json",
                         root / "models", root / "reports")
            self.assertIsNone(json.loads((root / "registry.json").read_text())["champion"])

    def test_three_year_window_includes_a_warmup_month_and_rejects_short_history(self):
        end = months_before(datetime(2026, 12, 27, tzinfo=UTC), 0)
        self.assertEqual(months_before(end, 37), datetime(2023, 11, 1, tzinfo=UTC))
        self.assertEqual(months_before(end, 3), datetime(2026, 9, 1, tzinfo=UTC))
        with self.assertRaises(ValueError):
            check_coverage([], [], end)

    @patch("oanda_feed._credentials", return_value=("api-fxpractice.oanda.com", "100", "fixture"))
    @patch("oanda_feed._get")
    def test_historical_paging_excludes_duplicate_endpoints(self, get, credentials):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        def page(*days):
            return {"instrument": "EUR_USD", "granularity": "M15", "candles": [
                {"time": (start + timedelta(days=i)).isoformat(), "complete": True,
                 "bid": dict.fromkeys("ohlc", "1.1"), "ask": dict.fromkeys("ohlc", "1.2")}
                for i in days
            ]}
        get.side_effect = [page(0, 35), page(35, 40)]
        bids, asks = history(INSTRUMENTS["eurusd"], start, start + timedelta(days=40))
        self.assertEqual([r.timestamp for r in bids], [start, start + timedelta(days=35)])
        self.assertEqual(len(asks), 2)
        self.assertTrue(all("/candles?" in c.args[1] for c in get.call_args_list))
