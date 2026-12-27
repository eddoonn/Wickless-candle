import io
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from autoresearch import evaluator, exness_history as history, rolling
from autoresearch.phase1_validation import policy_profile_sha256
from autoresearch.phase2_optimizer import comparable_observations


ROOT = Path(__file__).resolve().parents[1]
HEADER = '"Exness","Symbol","Timestamp","Bid","Ask"\n'


def tick(time, bid, ask):
    return f'"exness","EURUSD","2026-08-03 {time}.000Z",{bid},{ask}\n'


class ExnessHistoryTests(unittest.TestCase):
    def test_preserve_instrument_precision(self):
        self.assertEqual(history.quoted_prices([1.1537600000000001], 5), [1.15376])
        with self.assertRaises(ValueError):
            history.quoted_prices([1.153761], 5)

    def test_tick_order_prices_and_empty_minutes(self):
        text = HEADER + tick("08:00:00", 1, 2) + tick("08:00:01", 4, 5)
        text += tick("08:00:01", 2, 3) + tick("08:02:59", 1, 2)
        rows = list(history.minute_rows(io.StringIO(text), "EURUSD", date(2026, 8, 1)))
        self.assertEqual(rows, [
            ("2026-08-03 08:00", 1, 4, 1, 2, 2, 5, 2, 3),
            ("2026-08-03 08:02", 1, 1, 1, 1, 2, 2, 2, 2),
        ])

    def test_reject_bad_ticks(self):
        good = tick("08:00:00", 1, 2)
        for bad in [tick("08:01:00", 2, 1), tick("08:01:00", 1, "inf"),
                    tick("07:59:00", 1, 2), good.replace("EURUSD", "GBPUSD"),
                    good.replace("2026-08", "2026-09")]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                list(history.minute_rows(io.StringIO(HEADER + good + bad), "EURUSD", date(2026, 8, 1)))

    def test_archive_roundtrip_and_missing_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            raw = HEADER + "".join(
                tick(f"{i // 60:02}:{i % 60:02}:00", 1, 2) for i in range(1440) if i != 23
            )
            with ZipFile(path / "Exness_EURUSD_2026_08.zip", "w") as z:
                z.writestr("Exness_EURUSD_2026_08.csv", raw)
            out = path / "data"
            start = date(2026, 8, 1)
            history.build(["EURUSD"], start, date(2026, 8, 4), path / "cache", out, path)
            source = evaluator._resolve_source(out, "EURUSD")
            bids, asks, rejected = evaluator._resample_m15(evaluator._read_m1(source))
            self.assertEqual((len(bids), len(asks), rejected), (95, 95, 1))
            self.assertEqual((bids[0].close, asks[0].close), (1, 2))
            self.assertFalse(list((path / "cache").glob("*.gz")))
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                history.build(["EURUSD"], start, date(2026, 9, 1), path / "cache", out, path)
            self.assertFalse(list((path / "cache").glob("*.gz")))


class RollingResearchTests(unittest.TestCase):
    def setUp(self):
        self.base = evaluator.load_policy(ROOT / "autoresearch/walk_forward_policy.json")
        self.hashes = {p: "0" * 64 for p in rolling.FX}
        self.policy = rolling.extend(self.base, date(2026, 11, 1), self.hashes)

    def test_calendar_rollover_and_protected_base(self):
        self.assertEqual(rolling.holdout_start(date(2027, 1, 4)), date(2026, 12, 1))
        self.assertEqual(rolling.holdout_start(date(2026, 12, 27)), date(2026, 11, 1))
        folds = self.policy["folds"]
        self.assertEqual(len(folds), 15)
        self.assertEqual(folds[:12], [dict(f, minimum_trades=0) for f in self.base["folds"]])
        self.assertEqual([f["minimum_trades"] for f in self.base["folds"][-2:]], [10, 10])
        self.assertEqual([f["name"] for f in folds[12:]], ["august_2026", "september_2026", "october_2026"])
        self.assertEqual(self.policy["acceptance"], {
            **self.base["acceptance"], "minimum_active_month_fraction": 2 / 3,
            "minimum_trades_in_active_month": 2,
        })
        self.assertEqual(len(self.base["folds"]), 12)
        for prev, nxt in zip(folds, folds[1:]):
            self.assertEqual(prev["end_utc_exclusive"], nxt["start_utc"])
        with self.assertRaises(ValueError):
            rolling.extend(self.base, date(2026, 11, 1), {})

    def test_changed_data_cannot_train_on_previous_profile(self):
        changed = rolling.extend(self.base, date(2026, 11, 1), {**self.hashes, "USDJPY": "1" * 64})
        record = {"candidate": {"parameters": {}}, "acceptance_gates": {"checks": {}},
                  "objective": dict.fromkeys(self.base["objective_order"], 0),
                  "validation_profile_sha256": policy_profile_sha256(self.policy)}
        self.assertEqual(len(comparable_observations([record], self.policy)), 1)
        self.assertFalse(comparable_observations([record], changed))
        self.assertFalse(comparable_observations([record], self.base))

    @patch("autoresearch.rolling.build")
    def test_holdout_never_silently_reuses_old_profile(self, build):
        summary = {"best_experiment": None, "benchmark": {
            "validation": {"profile_sha256": policy_profile_sha256(self.base)}}}
        with self.assertRaisesRegex(ValueError, "matching search"):
            rolling.check(summary, self.policy, ROOT, ROOT, date(2026, 12, 27))
        build.assert_not_called()

    @patch("autoresearch.rolling.forward_metrics")
    @patch("autoresearch.rolling.evaluator._resample_m15")
    @patch("autoresearch.rolling.evaluator._read_m1")
    @patch("autoresearch.rolling.evaluator._resolve_source")
    @patch("autoresearch.rolling.build")
    def test_only_frozen_challenger_and_defaults_see_later_prices(self, build, resolve, read, resample, score):
        profile = policy_profile_sha256(self.policy)
        best = {"candidate": "grid-0020", "parameters": {"ema_length": 55},
                "validation_profile_sha256": profile}
        summary = {"best_experiment": best, "experiments": [best, {"candidate": "ignored"}],
                   "benchmark": {"validation": {"profile_sha256": profile}}}
        before = json.dumps(summary)
        build.return_value = {**self.hashes, "XAUUSD": "1" * 64}
        bar = evaluator.Bar(rolling.midnight(date(2026, 11, 3)), 1, 1, 1, 1)
        resample.return_value = ([bar], [bar], 0)
        check = rolling.check(summary, self.policy, ROOT, ROOT, date(2026, 12, 27))
        self.assertEqual(check["start_utc"], "2026-11-02")
        self.assertTrue(check["diagnostic_only"])
        self.assertEqual([len(c.args[0]) for c in score.call_args_list], [7, 1, 7, 1])
        self.assertEqual([c.args[1] for c in score.call_args_list], [{}, {}, best["parameters"], best["parameters"]])
        self.assertEqual(json.dumps(summary), before)
