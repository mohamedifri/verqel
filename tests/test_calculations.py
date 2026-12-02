"""
Automated tests for VERQEL's key calculations.

They use small made-up figures, so they run in a second and need no internet.
Run them from the project folder:
    python3 -m unittest discover -s tests -v

The nightly GitHub Actions workflow runs them first: if any test fails,
the new data is not published.
"""

import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))   # the project folder

import verqel  # noqa: E402

CIK = 1234


def record(start, end, val, fy, fp, form="10-Q", filed="2026-01-01", accn="0000000000-26-000001"):
    """One SEC record, shaped like the companyfacts API."""
    return {"start": start, "end": end, "val": val, "fy": fy, "fp": fp,
            "form": form, "filed": filed, "accn": accn}


def facts_with(tag, records):
    return {"facts": {"us-gaap": {tag: {"units": {"USD": records}}}}}


class SameQuarterLastYear(unittest.TestCase):
    def test_calendar_quarter(self):
        ends = ["2025-06-30", "2025-09-30", "2025-12-31", "2026-09-30"]
        self.assertEqual(verqel.same_quarter_last_year(ends, "2026-09-30"), "2025-09-30")

    def test_52_53_week_year(self):
        # NVIDIA-style quarters end on a Sunday: 364 days apart, not 365.
        ends = ["2025-07-27", "2025-10-26", "2026-07-26"]
        self.assertEqual(verqel.same_quarter_last_year(ends, "2026-07-26"), "2025-07-27")

    def test_leap_year(self):
        ends = ["2023-03-31", "2024-03-31"]
        self.assertEqual(verqel.same_quarter_last_year(ends, "2024-03-31"), "2023-03-31")

    def test_closest_wins(self):
        ends = ["2025-09-24", "2025-09-29", "2026-09-30"]
        self.assertEqual(verqel.same_quarter_last_year(ends, "2026-09-30"), "2025-09-29")

    def test_no_match_more_than_10_days_away(self):
        ends = ["2025-06-30", "2025-09-15", "2026-09-30"]
        self.assertIsNone(verqel.same_quarter_last_year(ends, "2026-09-30"))


class DerivedQ4(unittest.TestCase):
    def periods(self, with_q4=False):
        records = [
            record("2025-01-01", "2025-03-31", 200, 2025, "Q1"),
            record("2025-04-01", "2025-06-30", 250, 2025, "Q2"),
            record("2025-07-01", "2025-09-30", 250, 2025, "Q3"),
            record("2025-01-01", "2025-09-30", 700, 2025, "Q3"),          # nine months
            record("2025-01-01", "2025-12-31", 1000, 2025, "FY", form="10-K", filed="2026-02-01",
                   accn="0000000000-26-000002"),
        ]
        if with_q4:
            records.append(record("2025-10-01", "2025-12-31", 333, 2025, "FY", form="10-K"))
        return verqel.collect_periods(facts_with("Revenues", records), "Revenues")[1]

    def test_q4_is_full_year_minus_nine_months(self):
        q4 = verqel.build_quarters(self.periods(), CIK)["2025-12-31"]
        self.assertEqual(q4["value"], 1000 - 700)
        self.assertEqual(q4["start"], "2025-10-01")
        self.assertEqual((q4["quarter"], q4["fiscal_year"]), ("Q4", 2025))
        self.assertTrue(q4["derived"])
        self.assertEqual(len(q4["source"].split(" minus ")), 2)      # both filings are linked

    def test_reported_q4_is_not_replaced(self):
        q4 = verqel.build_quarters(self.periods(with_q4=True), CIK)["2025-12-31"]
        self.assertEqual(q4["value"], 333)
        self.assertFalse(q4["derived"])

    def test_no_q4_for_per_share_figures(self):
        self.assertNotIn("2025-12-31", verqel.build_quarters(self.periods(), CIK, derive_q4=False))

    def test_cash_flow_quarters_from_year_to_date(self):
        records = [
            record("2025-01-01", "2025-03-31", 100, 2025, "Q1"),
            record("2025-01-01", "2025-06-30", 250, 2025, "Q2"),
            record("2025-01-01", "2025-09-30", 450, 2025, "Q3"),
        ]
        periods = verqel.collect_periods(facts_with("Cash", records), "Cash")[1]
        quarters = verqel.build_quarters_from_ytd(periods, CIK)
        self.assertEqual([quarters[e]["value"] for e in sorted(quarters)], [100, 150, 200])


class FiscalYearLabels(unittest.TestCase):
    def test_counted_from_the_10k(self):
        anchor = ("2026-05-31", 2026)        # Oracle: fiscal year 2026 ended 31 May 2026
        self.assertEqual(verqel.fiscal_year_of("2026-08-31", anchor, 2026), 2027)   # its 10-Q said 2026
        self.assertEqual(verqel.fiscal_year_of("2026-05-31", anchor, 2026), 2026)
        self.assertEqual(verqel.fiscal_year_of("2025-08-31", anchor, 2026), 2026)
        self.assertEqual(verqel.fiscal_year_of("2025-05-31", anchor, 2025), 2025)

    def test_52_53_week_year_end(self):
        anchor = ("2026-01-25", 2026)        # NVIDIA: fiscal 2026 ended 25 Jan 2026
        self.assertEqual(verqel.fiscal_year_of("2027-01-31", anchor, 2027), 2027)  # a 53-week year
        self.assertEqual(verqel.fiscal_year_of("2026-10-25", anchor, 2027), 2027)

    def test_no_10k_uses_reported_year(self):
        self.assertEqual(verqel.fiscal_year_of("2026-08-31", None, 2026), 2026)


class GrowthAndMargin(unittest.TestCase):
    def test_growth_pct(self):
        self.assertAlmostEqual(verqel.growth_pct(120, 100), 20.0)
        self.assertAlmostEqual(verqel.growth_pct(80, 100), -20.0)
        self.assertAlmostEqual(verqel.growth_pct(-25, -50), 50.0)    # a smaller loss is growth
        self.assertIsNone(verqel.growth_pct(100, 0))
        self.assertIsNone(verqel.growth_pct(None, 100))

    def test_margin_pct(self):
        self.assertAlmostEqual(verqel.margin_pct(30, 120), 25.0)
        self.assertIsNone(verqel.margin_pct(None, 120))
        self.assertIsNone(verqel.margin_pct(30, 0))

    def test_margin_change_in_percentage_points(self):
        # 30% now vs 25% a year earlier = +5 percentage points (not +20%).
        self.assertAlmostEqual(verqel.margin_change_pp(30.0, 25.0), 5.0)
        self.assertAlmostEqual(verqel.margin_change_pp(25.0, 30.0), -5.0)
        self.assertIsNone(verqel.margin_change_pp(None, 25.0))


class CompareLatest(unittest.TestCase):
    """End to end on made-up facts: Q3 2026 vs Q3 2025."""

    def facts(self, with_operating_income=True):
        revenue = [record("2025-07-01", "2025-09-30", 80, 2025, "Q3"),
                   record("2026-04-01", "2026-06-30", 90, 2026, "Q2"),
                   record("2026-07-01", "2026-09-30", 100, 2026, "Q3")]
        operating = [record("2025-07-01", "2025-09-30", 20, 2025, "Q3"),
                     record("2026-07-01", "2026-09-30", 30, 2026, "Q3")]
        tags = {"Revenues": {"units": {"USD": revenue}}}
        if with_operating_income:
            tags[verqel.OPERATING_INCOME_TAG] = {"units": {"USD": operating}}
        return {"facts": {"us-gaap": tags}}

    def test_growth_and_margin_change(self):
        result = verqel.compare_latest(self.facts(), CIK)
        self.assertEqual(result["current"]["end"], "2026-09-30")
        self.assertEqual(result["previous"]["end"], "2025-09-30")
        self.assertEqual((result["current"]["label"], result["previous"]["label"]), ("Q3 FY2026", "Q3 FY2025"))
        self.assertAlmostEqual(result["revenue_growth_pct"], 25.0)      # 80 -> 100
        self.assertAlmostEqual(result["margin_change_pp"], 5.0)         # 25% -> 30%

    def test_without_operating_income(self):
        result = verqel.compare_latest(self.facts(with_operating_income=False), CIK)
        self.assertAlmostEqual(result["revenue_growth_pct"], 25.0)
        self.assertIsNone(result["current"]["operating_income"])
        self.assertIsNone(result["margin_change_pp"])


class CalendarQuarters(unittest.TestCase):
    def test_ended_quarters(self):
        self.assertEqual(verqel.ended_calendar_quarters(date(2026, 12, 3), 3),
                         ["CY2026Q3", "CY2026Q2", "CY2026Q1"])
        self.assertEqual(verqel.ended_calendar_quarters(date(2027, 1, 15), 2), ["CY2026Q4", "CY2026Q3"])

    def test_year_earlier(self):
        self.assertEqual(verqel.year_earlier("CY2026Q3"), "CY2025Q3")

    def test_well_covered_period_skips_thin_quarters(self):
        counts = {"CY2026Q3": 500, "CY2026Q2": 3800, "CY2026Q1": 4000}
        self.assertEqual(verqel.well_covered_period(list(counts), counts.get), "CY2026Q2")


if __name__ == "__main__":
    unittest.main()
