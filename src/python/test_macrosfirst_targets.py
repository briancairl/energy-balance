"""Unit tests for macrosfirst_targets.py (synthetic data only)."""

import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(__file__))
import macrosfirst_targets as mt  # noqa: E402


def t(kcal, p=150, c=300, f=70):
    return {"calories": kcal, "protein": p, "carbs": c, "fat": f}


FULL_WEEK = {wd: t(2000) for wd in mt.WEEKDAYS}


class CleanTests(unittest.TestCase):
    def test_rejects_missing_negative_nan_bool(self):
        self.assertIsNone(mt.clean_targets({"calories": 2000, "protein": 1, "carbs": 1}))
        self.assertIsNone(mt.clean_targets(t(-1)))
        self.assertIsNone(mt.clean_targets(t(float("nan"))))
        self.assertIsNone(mt.clean_targets(t(True)))

    def test_rounds(self):
        self.assertEqual(mt.clean_targets(t(2000.6, 150.04)), {"calories": 2001, "protein": 150.0, "carbs": 300.0, "fat": 70.0})

    def test_plan_drops_bad_dates_and_entries(self):
        plan = mt.clean_target_plan({"2026-12-03": t(2500), "nope": t(1), "2026-12-04": {"calories": 1}})
        self.assertEqual(list(plan), ["2026-12-03"])


class BuildScheduleTests(unittest.TestCase):
    def test_overlays_dates_on_their_weekday(self):
        today = date(2026, 12, 3)  # Thursday
        plan = {"2026-12-03": t(2500), "2026-12-07": t(3100), "2026-12-02": t(9999), "2026-12-10": t(8888)}
        sched, pushed = mt.build_week_schedule(FULL_WEEK, plan, today)
        self.assertEqual(sched["thu"]["calories"], 2500)
        self.assertEqual(sched["mon"]["calories"], 3100)
        self.assertEqual(sched["wed"]["calories"], 2000)  # yesterday: outside window, untouched
        self.assertEqual(pushed, {"2026-12-03": "thu", "2026-12-07": "mon"})

    def test_missing_weekday_raises(self):
        current = dict(FULL_WEEK, sat={"calories": None, "protein": None, "carbs": None, "fat": None})
        with self.assertRaises(ValueError):
            mt.build_week_schedule(current, {"2026-12-03": t(2500)}, date(2026, 12, 3))
        # ...unless this app fills it
        sched, _ = mt.build_week_schedule(current, {"2026-12-05": t(2600)}, date(2026, 12, 3))
        self.assertEqual(sched["sat"]["calories"], 2600)

    def test_schedules_equal(self):
        self.assertTrue(mt.schedules_equal(FULL_WEEK, {k: dict(v) for k, v in FULL_WEEK.items()}))
        self.assertFalse(mt.schedules_equal(FULL_WEEK, dict(FULL_WEEK, sun=t(2100))))


if __name__ == "__main__":
    unittest.main()
