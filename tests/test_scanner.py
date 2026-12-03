"""
Tests for the market scanner: calendar quarters, all revenue tags, derived
Q4 for large companies missing from the SEC frames, and the list of large
companies that are not yet in the SEC's structured data.

They use small made-up figures, so they need no internet.
Run them from the project folder:
    python3 -m unittest discover -s tests -v
"""

import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))   # the project folder

import verqel  # noqa: E402

B = 1_000_000_000   # one billion dollars

# Made-up SEC ticker list: CIK 1 = AAA, 2 = BBB, ...
TICKERS = {str(i): {"cik_str": cik, "ticker": t, "title": t + " Inc"}
           for i, (cik, t) in enumerate([(1, "AAA"), (2, "BBB"), (3, "CCC"), (4, "DDD"), (4, "DDD-PA")])}


def entry(cik, val, end="2026-09-30", start="2026-07-01", accn="0000000001-26-000001", name=None):
    """One Frames API entry."""
    return {"cik": cik, "val": val, "end": end, "start": start, "accn": accn,
            "entityName": name or f"Company {cik}"}


def frames(table):
    """get_frame for a dict {(tag, period): [entries]}; [] when the SEC has none."""
    return lambda tag, period: table.get((tag, period), [])


REV, CONTRACT = "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax"
UTILITY = "RegulatedAndUnregulatedOperatingRevenue"


class CalendarQuarters(unittest.TestCase):
    def test_nearest_calendar_quarter(self):
        self.assertEqual(verqel.calendar_period("2026-09-30"), "CY2026Q3")
        self.assertEqual(verqel.calendar_period("2026-09-26"), "CY2026Q3")   # Apple's fiscal Q4
        self.assertEqual(verqel.calendar_period("2026-10-25"), "CY2026Q3")   # NVIDIA's fiscal Q3
        self.assertEqual(verqel.calendar_period("2026-07-26"), "CY2026Q2")   # NVIDIA's fiscal Q2
        self.assertEqual(verqel.calendar_period("2026-01-25"), "CY2025Q4")

    def test_previous_period_and_end(self):
        self.assertEqual(verqel.previous_period("CY2026Q1"), "CY2025Q4")
        self.assertEqual(verqel.previous_period("CY2026Q3"), "CY2026Q2")
        self.assertEqual(verqel.period_end("CY2026Q3"), "2026-09-30")
        self.assertEqual(verqel.period_end("CY2025Q4"), "2025-12-31")


class AllRevenueTags(unittest.TestCase):
    def test_utilities_revenue_tag_is_read(self):
        self.assertIn(UTILITY, verqel.REVENUE_TAGS)
        get = frames({(UTILITY, "CY2026Q3"): [entry(1, 4 * B)]})
        self.assertEqual(verqel.merged_revenue(get, "CY2026Q3")[1]["tag"], UTILITY)

    def test_first_tag_wins_when_a_company_reports_several(self):
        get = frames({(REV, "CY2026Q3"): [entry(1, 10 * B)], (CONTRACT, "CY2026Q3"): [entry(1, 9 * B)]})
        revenue = verqel.merged_revenue(get, "CY2026Q3")
        self.assertEqual((revenue[1]["tag"], revenue[1]["val"]), (REV, 10 * B))

    def test_growth_falls_back_to_the_tag_used_a_year_earlier(self):
        # The company switched tags: Revenues now, the contract tag a year ago.
        get = frames({(REV, "CY2026Q3"): [entry(1, 12 * B)],
                      (CONTRACT, "CY2025Q3"): [entry(1, 10 * B, end="2025-09-30")]})
        row = verqel.scan_frames("CY2026Q3", get, TICKERS)[0]
        self.assertAlmostEqual(row["revenue_growth_pct"], 20.0)
        self.assertEqual((row["revenue_tag"], row["prior_revenue_tag"]), (REV, CONTRACT))
        self.assertFalse(row["derived"])
        self.assertEqual(row["ticker"], "AAA")

    def test_same_tag_is_preferred(self):
        get = frames({(REV, "CY2026Q3"): [entry(1, 12 * B)],
                      (REV, "CY2025Q3"): [entry(1, 6 * B, end="2025-09-30")],
                      (CONTRACT, "CY2025Q3"): [entry(1, 10 * B, end="2025-09-30")]})
        row = verqel.scan_frames("CY2026Q3", get, TICKERS)[0]
        self.assertEqual(row["prior_revenue_tag"], REV)
        self.assertAlmostEqual(row["revenue_growth_pct"], 100.0)


class LargeCompaniesMissing(unittest.TestCase):
    def setUp(self):
        self.get = frames({
            # Last calendar year (annual frame): 1 and 2 are large, 3 is small.
            (REV, "CY2025"): [entry(1, 400 * B, "2025-12-31", "2025-01-01"),
                              entry(2, 50 * B, "2025-12-31", "2025-01-01"),
                              entry(3, 9 * B, "2025-12-31", "2025-01-01")],
            # Previous quarter: 1, 2, 3 and 4 (4 has no annual figure: 3B x 4 = 12B).
            (REV, "CY2026Q2"): [entry(c, v, "2026-06-30", "2026-04-01")
                                for c, v in ((1, 90 * B), (2, 12 * B), (3, 2 * B), (4, 3 * B), (99, 50 * B))],
        })

    def test_only_large_quarterly_filers_with_a_ticker_that_are_missing(self):
        rows = [{"cik": f"{2:010d}"}]        # company 2 is already in the scan
        found = verqel.large_companies_missing("CY2026Q3", rows, self.get, TICKERS)
        # 1 (largest first), then 4 (12B from its quarter); not 2 (in the scan),
        # not 3 (small), not 99 (no ticker).
        self.assertEqual([c["ticker"] for c in found], ["AAA", "DDD"])
        self.assertEqual(found[0]["annual_revenue"], 400 * B)
        self.assertEqual(found[0]["tag"], REV)


def concept(tag, records):
    return {"facts": {"us-gaap": {tag: {"units": {"USD": records}}}}}


def rec(start, end, val, fy, fp, form, filed, accn):
    return {"start": start, "end": end, "val": val, "fy": fy, "fp": fp, "form": form,
            "filed": filed, "accn": accn}


# An Apple-like company: fiscal year ends in late September, Q4 is only inside the 10-K.
K26, Q326 = "0000000001-26-000040", "0000000001-26-000030"
K25, Q325 = "0000000001-25-000040", "0000000001-25-000030"
APPLE_LIKE = {
    CONTRACT: concept(CONTRACT, [
        rec("2024-09-29", "2025-09-27", 416 * B, 2025, "FY", "10-K", "2025-10-31", K25),
        rec("2024-09-29", "2025-06-28", 313.5 * B, 2025, "Q3", "10-Q", "2025-08-01", Q325),
        rec("2025-09-28", "2026-09-26", 470 * B, 2026, "FY", "10-K", "2026-10-30", K26),
        rec("2025-09-28", "2026-06-27", 355.5 * B, 2026, "Q3", "10-Q", "2026-07-31", Q326),
        rec("2026-03-29", "2026-06-27", 100 * B, 2026, "Q3", "10-Q", "2026-07-31", Q326),
    ]),
    "OperatingIncomeLoss": concept("OperatingIncomeLoss", [
        rec("2025-09-28", "2026-09-26", 150 * B, 2026, "FY", "10-K", "2026-10-30", K26),
        rec("2025-09-28", "2026-06-27", 114.35 * B, 2026, "Q3", "10-Q", "2026-07-31", Q326),
    ]),
}


def apple_concepts(cik, tag):
    return APPLE_LIKE.get(tag, {})


class DerivedQ4(unittest.TestCase):
    company = {"cik": 1, "ticker": "AAA", "company": "AAA Inc", "annual_revenue": 416 * B, "tag": CONTRACT}

    def test_q4_is_full_year_minus_nine_months(self):
        row = verqel.scan_row_from_filings("CY2026Q3", self.company, apple_concepts)
        self.assertTrue(row["derived"])
        self.assertEqual(row["end"], "2026-09-26")
        self.assertEqual(row["start"], "2026-06-28")
        self.assertAlmostEqual(row["revenue"], 114.5 * B)                 # 470 - 355.5
        self.assertAlmostEqual(row["prior_revenue"], 102.5 * B)           # 416 - 313.5
        self.assertAlmostEqual(row["revenue_growth_pct"], 12 / 102.5 * 100)
        self.assertAlmostEqual(row["operating_income"], 35.65 * B)        # 150 - 114.35
        self.assertAlmostEqual(row["operating_margin_pct"], 35.65 / 114.5 * 100)
        self.assertIsNone(row["net_income"])                              # not reported
        # The source names both filings: the 10-K minus the Q3 10-Q.
        self.assertIn(K26.replace("-", ""), row["revenue_source"].split(" minus ")[0])
        self.assertIn(Q326.replace("-", ""), row["revenue_source"].split(" minus ")[1])

    def test_company_that_switched_revenue_tags(self):
        # Costco-like: the usual tag ("Revenues") stops; the 10-K uses the contract tag.
        company = dict(self.company, tag=REV)
        concepts = dict(APPLE_LIKE, **{REV: concept(REV, [
            rec("2024-09-29", "2025-09-27", 416 * B, 2025, "FY", "10-K", "2025-10-31", K25)])})
        subs = submissions(1, [("10-K", "2026-10-30", "2026-09-26", "", K26)])
        get = frames({(REV, "CY2026Q2"): [entry(1, 100 * B, "2026-06-27", "2026-03-29")],
                      (REV, "CY2025"): [entry(1, 416 * B, "2025-09-27", "2024-09-29")]})
        extra, missing = verqel.complete_scan("CY2026Q3", [], get, TICKERS,
                                              lambda cik, tag: concepts.get(tag, {}), lambda cik: subs)
        self.assertEqual(missing, [])
        self.assertEqual(extra[0]["revenue_tag"], CONTRACT)
        self.assertAlmostEqual(extra[0]["revenue"], 114.5 * B)

    def test_quarter_not_reported_yet(self):
        self.assertIsNone(verqel.scan_row_from_filings("CY2026Q4", self.company, apple_concepts))


def submissions(cik, filings):
    """A made-up SEC submissions file: filings = [(form, filed, reportDate, items, accession)]."""
    forms, filed, report, items, accn = (list(x) for x in zip(*filings)) if filings else ([],) * 5
    return {"cik": str(cik), "filings": {"recent": {"form": forms, "filingDate": filed,
                                                    "reportDate": report, "items": items,
                                                    "accessionNumber": accn}}}


class NotYetInStructuredData(unittest.TestCase):
    def test_earnings_release_for_this_quarter_not_the_previous_one(self):
        # NVIDIA-like: Q2 (ends 26 July) release and 10-Q in August, Q3 release on 17 November.
        subs = submissions(2, [
            ("8-K", "2026-11-17", "2026-11-17", "2.02,9.01", "0000000002-26-000090"),
            ("10-Q", "2026-08-26", "2026-07-26", "", "0000000002-26-000075"),
            ("8-K", "2026-08-26", "2026-08-26", "2.02,9.01", "0000000002-26-000073"),
        ])
        form, filed, link = verqel.latest_filing_for_period("CY2026Q3", subs)
        self.assertEqual((form, filed), ("8-K", "2026-11-17"))
        self.assertIn("000000000226000090", link)

    def test_filed_10q_wins(self):
        subs = submissions(3, [
            ("10-Q", "2026-11-05", "2026-09-30", "", "0000000003-26-000051"),
            ("8-K", "2026-11-04", "2026-11-04", "2.02", "0000000003-26-000050"),
        ])
        self.assertEqual(verqel.latest_filing_for_period("CY2026Q3", subs)[:2], ("10-Q", "2026-11-05"))

    def test_nothing_yet(self):
        subs = submissions(4, [("10-Q", "2026-09-05", "2026-08-02", "", "0000000004-26-000020")])
        self.assertIsNone(verqel.latest_filing_for_period("CY2026Q3", subs))

    def test_complete_scan(self):
        get = frames({
            (REV, "CY2025"): [entry(1, 416 * B, "2025-09-27", "2024-09-29"),
                              entry(2, 130 * B, "2026-01-25", "2025-01-27")],
            (CONTRACT, "CY2026Q2"): [entry(1, 100 * B, "2026-06-27", "2026-03-29")],
            (REV, "CY2026Q2"): [entry(2, 46 * B, "2026-07-26", "2026-04-27")],
        })
        subs = submissions(2, [("8-K", "2026-11-17", "2026-11-17", "2.02", "0000000002-26-000090")])
        extra, missing = verqel.complete_scan("CY2026Q3", [], get, TICKERS, apple_concepts, lambda cik: subs)
        self.assertEqual([r["ticker"] for r in extra], ["AAA"])
        self.assertTrue(extra[0]["derived"])
        self.assertEqual(len(missing), 1)
        self.assertEqual((missing[0]["ticker"], missing[0]["filing_form"], missing[0]["filing_date"]),
                         ("BBB", "8-K", "2026-11-17"))


class FairAccess(unittest.TestCase):
    def test_requests_start_at_least_0_2_seconds_apart_even_in_parallel(self):
        starts = []

        class Response:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b"{}"

        def fake_urlopen(request, timeout):
            starts.append(time.monotonic())
            return Response()

        with mock.patch.object(verqel.urllib.request, "urlopen", fake_urlopen):
            threads = [threading.Thread(target=verqel.fetch_json, args=("https://data.sec.gov/x",))
                       for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        starts.sort()
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        self.assertEqual(len(starts), 4)
        self.assertTrue(all(gap >= verqel.SECONDS_BETWEEN_REQUESTS - 0.01 for gap in gaps), gaps)


if __name__ == "__main__":
    unittest.main()
