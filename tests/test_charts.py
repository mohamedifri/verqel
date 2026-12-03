"""
Tests for the chart helpers in charts.py.

They need altair and pandas (installed with the app). The nightly data
workflow does not install them, so there these tests are skipped.
Run them from the project folder:
    .venv/bin/python -m unittest discover -s tests -v
"""

import importlib.util
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))   # the project folder

HAS_CHART_LIBS = all(importlib.util.find_spec(m) for m in ("altair", "pandas"))
if HAS_CHART_LIBS:
    import pandas as pd

    import charts


def points(values, derived=None, series="AAA", start_month=3):
    ends = ["2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31", "2026-03-31", "2026-06-30"][:len(values)]
    return pd.DataFrame({"series": series, "end": ends, "value": values,
                         "derived": derived or [False] * len(values), "fiscal": "Q1 FY2025"})


@unittest.skipUnless(HAS_CHART_LIBS, "altair/pandas not installed")
class CalendarQuarters(unittest.TestCase):
    def test_nearest_calendar_quarter(self):
        self.assertEqual(charts.calendar_quarter("2025-09-30"), ("2025Q3", "Q3 '25"))
        self.assertEqual(charts.calendar_quarter("2025-09-27"), ("2025Q3", "Q3 '25"))   # Apple, 52/53 weeks
        self.assertEqual(charts.calendar_quarter("2026-10-02"), ("2026Q3", "Q3 '26"))   # Coca-Cola
        self.assertEqual(charts.calendar_quarter("2026-07-26"), ("2026Q2", "Q2 '26"))   # NVIDIA
        self.assertEqual(charts.calendar_quarter("2025-01-26"), ("2024Q4", "Q4 '24"))

    def test_period_text(self):
        self.assertEqual(charts.period_text(["2026-06-30", "2025-09-30"]), "Q3 '25 to Q2 '26")


@unittest.skipUnless(HAS_CHART_LIBS, "altair/pandas not installed")
class Colours(unittest.TestCase):
    def test_same_colour_in_every_chart(self):
        memory = {}
        first = charts.assign_colors(["NVDA", "AMD"], memory)
        self.assertEqual(first, {"NVDA": 0, "AMD": 1})
        # AMD alone, or with a new company, keeps its colour (colour follows the company).
        self.assertEqual(charts.assign_colors(["AMD"], memory), {"AMD": 1})
        self.assertEqual(charts.assign_colors(["INTC", "AMD"], memory), {"INTC": 0, "AMD": 1})

    def test_no_two_companies_share_a_colour(self):
        memory = {"A": 0, "B": 0}
        slots = charts.assign_colors(["A", "B", "C"], memory)
        self.assertEqual(len(set(slots.values())), 3)

    def test_palettes_have_four_colours_per_mode(self):
        for mode in ("light", "dark"):
            self.assertEqual(len(charts.PALETTES[mode]), 4)


@unittest.skipUnless(HAS_CHART_LIBS, "altair/pandas not installed")
class LineChart(unittest.TestCase):
    def build(self, values, derived=None):
        return charts.line_chart(points(values, derived), title="Operating margin, last 6 quarters (%)",
                                 subtitle="test", colors={"AAA": "#257de0"}).to_dict()

    def test_zero_line_only_when_values_go_negative(self):
        rules = lambda spec: [l for l in spec["layer"] if l["mark"]["type"] == "rule" and "zero" in json.dumps(l)]
        self.assertEqual(len(rules(self.build([-1.7, 5, 8, 10]))), 1)
        self.assertEqual(len(rules(self.build([4, 5, 8, 10]))), 0)

    def test_latest_value_and_high_low_labels(self):
        spec = json.dumps(self.build([10, 30, 5, 20]))
        self.assertIn("20.0%", spec)          # latest value at the end of the line
        self.assertIn("high 30.0%", spec)
        self.assertIn("low 5.0%", spec)

    def test_derived_points_are_hollow(self):
        spec = self.build([10, 30, 5, 20], derived=[False, False, False, True])
        hollow = [l for l in spec["layer"] if l["mark"].get("filled") is False]
        self.assertEqual(len(hollow), 1)
        self.assertIn("datum.derived", json.dumps(hollow[0]))

    def test_end_labels_do_not_overlap(self):
        placed = charts.spread_labels({"A": 10.0, "B": 10.5, "C": 30.0}, min_gap=2.0)
        self.assertGreaterEqual(placed["B"] - placed["A"], 2.0)
        self.assertEqual(placed["C"], 30.0)


@unittest.skipUnless(HAS_CHART_LIBS, "altair/pandas not installed")
class PngExport(unittest.TestCase):
    def test_png_spec_has_source_line_and_title(self):
        chart = charts.bar_chart(points([1.5, 2.0, 2.5]).drop(columns="series"), title="Quarterly revenue",
                                 subtitle="test", color="#257de0")
        spec = json.dumps(charts.png_spec(chart, "dark"))
        self.assertIn(charts.SOURCE_LINE, spec)
        self.assertIn(charts.DISCLAIMER, spec)          # the full sentence, on every chart picture
        self.assertIn("may contain errors", spec)
        self.assertIn("Quarterly revenue", spec)
        self.assertIn(charts.SURFACES["dark"]["background"], spec)

    def test_chart_disclaimer_matches_verqel(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import verqel
        self.assertEqual(charts.DISCLAIMER, verqel.DISCLAIMER)


if __name__ == "__main__":
    unittest.main()
