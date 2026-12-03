#!/usr/bin/env python3
"""
VERQEL - SEC data engine.

Usage:
    python3 verqel.py NVDA
    python3 verqel.py NVDA AAPL MSFT

What it does:
    1. Looks up each ticker's SEC company number (CIK).
    2. Downloads the company's official XBRL figures from the SEC's free
       companyfacts API (data.sec.gov).
    3. Finds quarterly revenue and operating income.
    4. Compares the latest quarter with the SAME quarter one year earlier.
    5. Prints a summary and saves the figures to data/results.csv.
    6. Warns if the company has announced newer results in an 8-K earnings
       release (Item 2.02) that are not yet in the structured SEC data.

Before the first run, set the contact email the SEC asks for:
    export VERQEL_CONTACT_EMAIL="you@example.com"

VERQEL shows public financial data for research and education.
It is not investment advice.
"""

import csv
import gzip
import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

# ---------------------------------------------------------------------------
# 1. Settings
# ---------------------------------------------------------------------------

# The SEC requires every program to say who it is and how to contact them.
# The email is read from an environment variable so it is never stored in
# the public code on GitHub.
CONTACT_EMAIL = os.environ.get("VERQEL_CONTACT_EMAIL", "").strip()
USER_AGENT = f"VERQEL Mohamed Ifri {CONTACT_EMAIL}"

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
FILING_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{folder}/{accession}-index.htm"

# SEC rule: no more than 10 requests per second. Waiting at least 0.2 seconds
# between requests keeps us at 5 per second at most, well under the limit.
SECONDS_BETWEEN_REQUESTS = 0.2

RESULTS_FILE = Path(__file__).resolve().parent / "data" / "results.csv"
CSV_COLUMNS = ["ticker", "metric", "period", "fiscal_label", "currency", "value", "source_link"]

# Companies use different XBRL "tags" (names) for revenue. We try these in order.
REVENUE_TAGS = [
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "SalesRevenueNet",
    "RevenuesNetOfInterestExpense",     # used by banks such as JPMorgan
    "RegulatedAndUnregulatedOperatingRevenue",   # used by utilities such as Xcel Energy
]
OPERATING_INCOME_TAG = "OperatingIncomeLoss"   # banks usually do not report this
NET_INCOME_TAG = "NetIncomeLoss"
EPS_DILUTED_TAG = "EarningsPerShareDiluted"    # unit: USD per share

# Cash flow (reported year-to-date in 10-Qs) and balance sheet (a value on one date).
OPERATING_CASH_FLOW_TAG = "NetCashProvidedByUsedInOperatingActivities"
CAPEX_TAGS = ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"]
EQUITY_TAG = "StockholdersEquity"
# Long-term debt including the part due within a year: first tag found wins.
LONG_TERM_DEBT_TAGS = ["LongTermDebt", "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"]
# ...or, if neither is reported, noncurrent + current parts added together.
LONG_TERM_DEBT_PARTS = [("LongTermDebtNoncurrent", "LongTermDebtCurrent"),
                        ("LongTermDebtAndCapitalLeaseObligations",
                         "LongTermDebtAndCapitalLeaseObligationsCurrent")]
SHORT_TERM_DEBT_TAGS = ["ShortTermBorrowings", "CommercialPaper"]

# Only figures from these official reports are used.
ALLOWED_FORMS = {"10-Q", "10-K", "10-Q/A", "10-K/A"}

DISCLAIMER = ("VERQEL shows public financial data for research and education. "
              "It is not investment advice.")
ACCURACY_NOTE = "Figures come from SEC filings and may contain errors; always check the linked SEC filing."

# SEC Frames API: one figure for ALL companies in one calendar quarter (e.g. CY2026Q3).
FRAME_URL = "https://data.sec.gov/api/xbrl/frames/us-gaap/{tag}/USD/{period}.json"
# One tag's full history for one company (much smaller than all its facts).
CONCEPT_URL = "https://data.sec.gov/api/xbrl/companyconcept/CIK{cik}/us-gaap/{tag}.json"
# "Large company" in the market scan: revenue over $10 billion last calendar year.
LARGE_COMPANY_REVENUE = 10_000_000_000
EDGAR_COMPANY_URL = "https://www.sec.gov/edgar/browse/?CIK={cik}"
CALENDAR_MONTHS = {1: "Jan–Mar", 2: "Apr–Jun", 3: "Jul–Sep", 4: "Oct–Dec"}


class VerqelError(Exception):
    """A problem we can explain to the user in plain words."""


# ---------------------------------------------------------------------------
# 2. Downloading from the SEC (polite and rate limited)
# ---------------------------------------------------------------------------

_last_request_time = 0.0
_request_lock = threading.Lock()   # one request at a time, even in a web app


def fetch_json(url):
    """Download a URL from the SEC and return the JSON data as Python objects."""
    global _last_request_time

    # Requests START at least 0.2 seconds apart (at most 5 per second), even
    # when several downloads run at the same time (the market scan does that).
    with _request_lock:
        wait = SECONDS_BETWEEN_REQUESTS - (time.monotonic() - _last_request_time)
        if wait > 0:
            time.sleep(wait)
        _last_request_time = time.monotonic()

    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept-Encoding": "gzip",   # ask for compressed data: faster downloads
    })
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read()
        if response.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
    return json.loads(body)


# ---------------------------------------------------------------------------
# 3. Small helpers
# ---------------------------------------------------------------------------

def to_date(text):
    return date.fromisoformat(text)


def length_in_days(start, end):
    return (to_date(end) - to_date(start)).days + 1


def filing_link(cik, accession):
    """Build the link to the filing on sec.gov, e.g. a 10-Q index page."""
    return FILING_URL.format(cik=int(cik), folder=accession.replace("-", ""), accession=accession)


def find_company(ticker, tickers_table):
    """Return (cik, company name) for a ticker, using the SEC's ticker list."""
    sec_ticker = ticker.replace(".", "-")     # SEC writes BRK.B as BRK-B
    for row in tickers_table.values():
        if row["ticker"].upper() == sec_ticker:
            return row["cik_str"], row["title"]
    raise VerqelError(f"Ticker {ticker} was not found in the SEC's company list.")


# ---------------------------------------------------------------------------
# 4. Turning the raw SEC facts into quarters
# ---------------------------------------------------------------------------

def collect_periods(facts, tag, unit="USD"):
    """
    Return (currency, periods) for one XBRL tag.

    `unit` is the unit we want: "USD" for amounts, "USD/shares" for EPS.
    If the company did not use it, the unit with the most recent data is used.

    periods maps (start, end) -> {"newest": record, "oldest": record}
      - "newest" is the most recently filed figure (it includes any corrections,
        and the newest report shows this year and last year side by side).
      - "oldest" is the report that first published the period; its fiscal
        year (fy) and period (fp) tell us the period's correct label.
    """
    tag_data = facts.get("facts", {}).get("us-gaap", {}).get(tag)
    if not tag_data:
        return None, {}

    units = tag_data["units"]
    if unit in units:
        currency = unit
    else:
        currency = max(units, key=lambda u: max(r["end"] for r in units[u]))

    periods = {}
    for record in units[currency]:
        if "start" not in record or record.get("form") not in ALLOWED_FORMS:
            continue
        key = (record["start"], record["end"])
        if key not in periods:
            periods[key] = {"newest": record, "oldest": record}
            continue
        if record["filed"] > periods[key]["newest"]["filed"]:
            periods[key]["newest"] = record
        if record["filed"] < periods[key]["oldest"]["filed"]:
            periods[key]["oldest"] = record
    return currency, periods


def fiscal_year_anchor(periods):
    """
    (end date, fiscal year) of the newest full year reported in a 10-K, or None.

    Each SEC record has a fiscal-year field ("fy") filled in by the company,
    and in 10-Qs it is sometimes wrong (e.g. Oracle's Q1 FY2027 10-Q says 2026).
    The 10-K's own year is reliable, so quarter labels are counted from it.
    """
    annual = [(end, recs["oldest"]["fy"]) for (start, end), recs in periods.items()
              if 350 <= length_in_days(start, end) <= 380 and recs["oldest"].get("fp") == "FY"
              and recs["oldest"].get("fy")]
    return max(annual) if annual else None


def fiscal_year_of(end, anchor, reported_fy):
    """
    Fiscal year of a period ending on `end`, counted from the 10-K anchor:
    a quarter that ends up to 10 days after the 10-K's year end is in that
    fiscal year; one that ends later is in the next one, and so on.
    (10 days allows for 52/53-week years.) Without an anchor, use the
    company's own fiscal-year field.
    """
    if anchor is None:
        return reported_fy
    anchor_end, anchor_fy = anchor
    days_after = (to_date(end) - to_date(anchor_end)).days
    return anchor_fy + math.ceil((days_after - 10) / 365.25)


def build_quarters(periods, cik, derive_q4=True):
    """
    Return {end date: quarter} for every quarter we can find.

    Most quarters are reported directly in a 10-Q (about 3 months long).
    The 4th quarter usually is not: the 10-K only reports the full year.
    So Q4 = full year (10-K) minus the first 9 months (Q3 10-Q).
    Use derive_q4=False for per-share figures such as EPS: they cannot be
    subtracted like that, because the number of shares changes during the year.
    """
    quarters = {}
    anchor = fiscal_year_anchor(periods)

    # a) Quarters reported directly (80 to 100 days long).
    for (start, end), recs in periods.items():
        if 80 <= length_in_days(start, end) <= 100:
            oldest = recs["oldest"]
            quarter_name = "Q4" if oldest["fp"] == "FY" else oldest["fp"]
            quarters[end] = {
                "start": start,
                "end": end,
                "value": recs["newest"]["val"],
                "quarter": quarter_name,
                "fiscal_year": fiscal_year_of(end, anchor, oldest["fy"]),
                "source": filing_link(cik, recs["newest"]["accn"]),
                "derived": False,
            }

    # b) Q4 worked out from the full year minus the first nine months.
    for (start, end), year in periods.items():
        if not derive_q4:
            break
        if not 350 <= length_in_days(start, end) <= 380 or end in quarters:
            continue
        for (start9, end9), nine in periods.items():
            same_start = start9 == start
            if same_start and 250 <= length_in_days(start9, end9) <= 290 and end9 < end:
                quarters[end] = {
                    "start": (to_date(end9) + timedelta(days=1)).isoformat(),
                    "end": end,
                    "value": year["newest"]["val"] - nine["newest"]["val"],
                    "quarter": "Q4",
                    "fiscal_year": fiscal_year_of(end, anchor, year["oldest"]["fy"]),
                    "source": (filing_link(cik, year["newest"]["accn"]) + " minus "
                               + filing_link(cik, nine["newest"]["accn"])),
                    "derived": True,
                }
                break
    return quarters


def build_quarters_from_ytd(periods, cik):
    """
    Return {end date: quarter} for cash-flow figures.

    In 10-Qs the cash-flow statement is year-to-date: 3, 6, 9 and then 12
    months from the start of the fiscal year. So each quarter is
    "this year-to-date total minus the previous one", e.g. Q2 = 6 months - 3 months.
    """
    by_start = {}
    for (start, end), recs in periods.items():
        if 80 <= length_in_days(start, end) <= 380:
            by_start.setdefault(start, []).append((end, recs))

    quarters = {}
    anchor = fiscal_year_anchor(periods)
    for start, items in by_start.items():
        items.sort(key=lambda item: item[0])
        previous_end, previous = None, None
        for end, recs in items:
            quarter_start = start if previous is None else (to_date(previous_end) + timedelta(days=1)).isoformat()
            # Each step must be about one quarter (up to 16 weeks); otherwise a
            # year-to-date figure is missing and later quarters cannot be worked out.
            if not 80 <= length_in_days(quarter_start, end) <= 120:
                break
            source = filing_link(cik, recs["newest"]["accn"])
            if previous:
                source += " minus " + filing_link(cik, previous["newest"]["accn"])
            fp = recs["oldest"]["fp"]
            quarters.setdefault(end, {
                "start": quarter_start,
                "end": end,
                "value": recs["newest"]["val"] - (previous["newest"]["val"] if previous else 0),
                "quarter": "Q4" if fp == "FY" else fp,
                "fiscal_year": fiscal_year_of(end, anchor, recs["oldest"]["fy"]),
                "source": source,
                "derived": previous is not None,
            })
            previous_end, previous = end, recs
    return quarters


def collect_instants(facts, tag, cik, unit="USD"):
    """
    Return {date: {"value", "source"}} for a balance-sheet tag (a value on one
    date, e.g. shareholders' equity on 30 Sept). The newest filing wins.
    """
    tag_data = facts.get("facts", {}).get("us-gaap", {}).get(tag)
    if not tag_data or unit not in tag_data["units"]:
        return {}
    newest = {}
    for record in tag_data["units"][unit]:
        if "start" in record or record.get("form") not in ALLOWED_FORMS:
            continue
        if record["end"] not in newest or record["filed"] > newest[record["end"]]["filed"]:
            newest[record["end"]] = record
    return {end: {"value": r["val"], "source": filing_link(cik, r["accn"])} for end, r in newest.items()}


def latest_tag_quarters(facts, cik, tags, builder=None):
    """Try each tag and keep the one whose quarters reach the most recent date."""
    builder = builder or (lambda periods: build_quarters(periods, cik))
    chosen_tag, chosen = None, {}
    for tag in tags:
        quarters = builder(collect_periods(facts, tag)[1])
        if quarters and (not chosen or max(quarters) > max(chosen)):
            chosen_tag, chosen = tag, quarters
    return chosen_tag, chosen


def revenue_quarters(facts, cik):
    """Try each revenue tag and keep the one with the most recent quarter."""
    chosen = None
    for tag in REVENUE_TAGS:
        currency, periods = collect_periods(facts, tag)
        quarters = build_quarters(periods, cik)
        if not quarters:
            continue
        latest = max(quarters)
        if chosen is None or latest > chosen[3]:
            chosen = (tag, currency, quarters, latest)
    if chosen is None:
        raise VerqelError("No quarterly revenue was found in the SEC data.")
    return chosen[0], chosen[1], chosen[2]


def newer_earnings_release(cik, submissions=None):
    """
    Check the company's filing list for an earnings release that is newer
    than its latest 10-Q or 10-K.

    Companies usually announce results first in an 8-K under Item 2.02
    ("Results of Operations and Financial Condition"). The structured
    companyfacts data only updates later, when the 10-Q or 10-K is filed.

    `submissions` is the company's filing list; if it is not given, it is
    downloaded (the web app passes in its cached copy).
    Return (filing date, link) of that 8-K, or None if there is none.
    """
    if submissions is None:
        submissions = fetch_json(SUBMISSIONS_URL.format(cik=f"{cik:010d}"))
    recent = submissions["filings"]["recent"]

    latest_report_date = ""     # filing date of the newest 10-Q or 10-K
    newest_release = None       # (filing date, accession number) of the newest Item 2.02 8-K
    for form, filed, items, accession in zip(recent["form"], recent["filingDate"],
                                             recent["items"], recent["accessionNumber"]):
        if form in ("10-Q", "10-K") and filed > latest_report_date:
            latest_report_date = filed
        if form == "8-K" and "2.02" in items.split(","):
            if newest_release is None or filed > newest_release[0]:
                newest_release = (filed, accession)

    # Only warn when the 8-K came strictly after the latest 10-Q/10-K.
    # (Many companies file both on the same day; then the data is up to date.)
    if newest_release and newest_release[0] > latest_report_date:
        return newest_release[0], filing_link(cik, newest_release[1])
    return None


def same_quarter_last_year(quarter_ends, latest_end):
    """Find the quarter that ended about 365 days before latest_end (within 10 days)."""
    target = to_date(latest_end) - timedelta(days=365)
    chosen_end, chosen_gap = None, None
    for end in quarter_ends:
        gap = abs((to_date(end) - target).days)
        if gap <= 10 and (chosen_gap is None or gap < chosen_gap):
            chosen_end, chosen_gap = end, gap
    return chosen_end


# ---------------------------------------------------------------------------
# 5. The calculations (tested in tests/test_calculations.py)
# ---------------------------------------------------------------------------

def growth_pct(new, old):
    """Growth in %: (new - old) / |old| x 100. None if a figure is missing or old is 0."""
    if new is None or old in (None, 0):
        return None
    return (new - old) / abs(old) * 100


def margin_pct(income, revenue):
    """Margin in %: income / revenue x 100. None if a figure is missing or revenue is not positive."""
    if income is None or revenue is None or revenue <= 0:
        return None
    return income / revenue * 100


def margin_change_pp(new_margin, old_margin):
    """Change in percentage points (pp), e.g. 30% -> 25% is -5 pp. None if a margin is missing."""
    if new_margin is None or old_margin is None:
        return None
    return new_margin - old_margin


def compare_latest(facts, cik):
    """
    Compare the latest quarter with the same quarter one year earlier.

    Return a dict with "current" and "previous" quarters (dates, label,
    revenue, operating income, margin, source links), the revenue growth %
    and the operating margin change in pp. Operating income is optional
    (banks usually do not report it); if it is missing those figures are None.
    """
    revenue_tag, currency, revenue = revenue_quarters(facts, cik)
    op_currency, op_periods = collect_periods(facts, OPERATING_INCOME_TAG)
    operating = build_quarters(op_periods, cik) if op_currency == currency else {}

    latest_end = max(revenue)
    prior_end = same_quarter_last_year(revenue, latest_end)
    if prior_end is None:
        raise VerqelError(f"The same quarter one year before {latest_end} was not found.")

    def quarter(end):
        rev, op = revenue[end], operating.get(end)
        income = op["value"] if op else None
        return {
            "start": rev["start"],
            "end": end,
            "derived": rev["derived"] or bool(op and op["derived"]),
            "revenue": rev["value"],
            "revenue_source": rev["source"],
            "operating_income": income,
            "operating_income_source": op["source"] if op else None,
            "operating_margin_pct": margin_pct(income, rev["value"]),
        }

    current, previous = quarter(latest_end), quarter(prior_end)
    # The label comes from the latest quarter, e.g. "Q3 FY2027" -> "Q3 FY2026".
    latest = revenue[latest_end]
    current["label"] = f"{latest['quarter']} FY{latest['fiscal_year']}"
    previous["label"] = f"{latest['quarter']} FY{latest['fiscal_year'] - 1}"
    return {
        "revenue_tag": revenue_tag,
        "currency": currency,
        "current": current,
        "previous": previous,
        "revenue_growth_pct": growth_pct(current["revenue"], previous["revenue"]),
        "margin_change_pp": margin_change_pp(current["operating_margin_pct"],
                                             previous["operating_margin_pct"]),
    }


# ---------------------------------------------------------------------------
# 6. Market scan (SEC Frames API: one figure for all companies at once)
# ---------------------------------------------------------------------------

def ended_calendar_quarters(today, count):
    """Calendar quarters that have already ended, newest first: ['CY2026Q3', 'CY2026Q2', ...]."""
    year, quarter = today.year, (today.month - 1) // 3 + 1      # the current, unfinished quarter
    periods = []
    for _ in range(count):
        quarter -= 1
        if quarter == 0:
            year, quarter = year - 1, 4
        periods.append(f"CY{year}Q{quarter}")
    return periods


def period_label(period):
    """'CY2026Q3' -> 'CY2026Q3 (Jul–Sep 2026)'."""
    return f"{period} ({CALENDAR_MONTHS[int(period[-1])]} {period[2:6]})"


def year_earlier(period):
    """'CY2026Q3' -> 'CY2025Q3'."""
    return f"CY{int(period[2:6]) - 1}Q{period[-1]}"


def fetch_frame(tag, period):
    """One figure (tag) for ALL companies in one calendar quarter. [] if the SEC has none."""
    try:
        return fetch_json(FRAME_URL.format(tag=tag, period=period)).get("data", [])
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return []
        raise


def frame_coverage(get_frame, period):
    """How many companies reported revenue (the two most used tags) for a calendar quarter."""
    return len({e["cik"] for tag in REVENUE_TAGS[:2] for e in get_frame(tag, period)})


def well_covered_period(periods, coverage):
    """
    The newest quarter whose coverage is at least 80% of the largest one.
    (The newest quarter is often incomplete, and Q4 is thin because most
    companies report Q4 only inside a full-year 10-K.)
    `coverage` is a function: period -> number of companies.
    """
    counts = {p: coverage(p) for p in periods}
    largest = max(counts.values()) or 1
    return next(p for p in periods if counts[p] >= 0.8 * largest)


def calendar_period(end):
    """
    The calendar quarter whose end is closest to a quarter's end date, the
    rule the SEC uses for its frames: '2026-09-26' -> 'CY2026Q3' (Apple's
    fiscal Q4), '2026-10-25' -> 'CY2026Q3' (NVIDIA's fiscal Q3).
    """
    day = to_date(end)
    candidates = []
    for year in (day.year - 1, day.year, day.year + 1):
        for quarter, (month, last) in enumerate([(3, 31), (6, 30), (9, 30), (12, 31)], start=1):
            candidates.append((abs((date(year, month, last) - day).days), year, quarter))
    _, year, quarter = min(candidates)
    return f"CY{year}Q{quarter}"


def previous_period(period):
    """'CY2026Q1' -> 'CY2025Q4'."""
    year, quarter = int(period[2:6]), int(period[-1])
    return f"CY{year - 1}Q4" if quarter == 1 else f"CY{year}Q{quarter - 1}"


def period_end(period):
    """'CY2026Q3' -> '2026-09-30'."""
    month, last = [(3, 31), (6, 30), (9, 30), (12, 31)][int(period[-1]) - 1]
    return date(int(period[2:6]), month, last).isoformat()


def merged_revenue(get_frame, period):
    """
    {cik: frame entry + "tag"} for every company that reported revenue for
    `period` under ANY of the revenue tags. When a company reported several
    tags, the first one in REVENUE_TAGS wins ("Revenues" is the total).
    `period` can be a quarter ('CY2026Q3') or a year ('CY2025').
    """
    revenue = {}
    for tag in REVENUE_TAGS:
        for entry in get_frame(tag, period):
            revenue.setdefault(entry["cik"], dict(entry, tag=tag))
    return revenue


def year_earlier_revenue(prior_by_tag, cik, tag):
    """
    The year-earlier revenue entry for one company: the SAME tag if it has
    one, otherwise the first other revenue tag the company used then (some
    companies switched tags, e.g. from SalesRevenueNet). Returns (entry, tag).
    """
    for candidate in [tag] + [t for t in REVENUE_TAGS if t != tag]:
        entry = prior_by_tag.get(candidate, {}).get(cik)
        if entry:
            return entry, candidate
    return None, None


def primary_tickers(tickers_table):
    """{cik: ticker}, using the first (main) ticker the SEC lists for each company."""
    tickers = {}
    for row in tickers_table.values():
        tickers.setdefault(row["cik_str"], row["ticker"])
    return tickers


def scan_frames(period, get_frame, tickers_table):
    """
    One row (dict) per company that reported revenue in USD for `period`.
    `get_frame(tag, period)` returns a Frames API list (the web app passes
    a cached version). Revenue growth compares with the same calendar
    quarter one year earlier, with the same revenue tag when possible.
    """
    def by_cik(tag, p):
        return {e["cik"]: e for e in get_frame(tag, p)}

    revenue = merged_revenue(get_frame, period)
    prior = {tag: by_cik(tag, year_earlier(period)) for tag in REVENUE_TAGS}
    operating = by_cik(OPERATING_INCOME_TAG, period)
    net = by_cik(NET_INCOME_TAG, period)
    tickers = primary_tickers(tickers_table)

    rows = []
    for cik, rev in revenue.items():
        def same_period(entry):
            return entry if entry and entry["end"] == rev["end"] else None

        def link(entry):
            return filing_link(cik, entry["accn"]) if entry else None

        op, ni = same_period(operating.get(cik)), same_period(net.get(cik))
        before, before_tag = year_earlier_revenue(prior, cik, rev["tag"])
        rows.append(scan_row(
            cik, rev["entityName"], tickers.get(cik, ""), rev.get("start", ""), rev["end"],
            revenue=(rev["val"], rev["tag"], link(rev)),
            prior=(before["end"], before["val"], before_tag, link(before)) if before else None,
            operating=(op["val"], link(op)) if op else None,
            net=(ni["val"], link(ni)) if ni else None,
            derived=False,
        ))
    return rows


def scan_row(cik, company, ticker, start, end, revenue, prior, operating, net, derived):
    """
    One market-scan row. revenue = (value, tag, source); prior = (end, value,
    tag, source) or None; operating / net = (value, source) or None.
    A source is a link to the filing, or "10-K link minus 10-Q link" for a derived Q4.
    """
    value, tag, source = revenue
    return {
        "company": company,
        "ticker": ticker,
        "cik": f"{cik:010d}",
        "start": start,
        "end": end,
        "derived": derived,
        "revenue": value,
        "operating_income": operating[0] if operating else None,
        "operating_margin_pct": margin_pct(operating[0] if operating else None, value),
        "net_income": net[0] if net else None,
        "prior_end": prior[0] if prior else None,
        "prior_revenue": prior[1] if prior else None,
        "revenue_growth_pct": growth_pct(value, prior[1]) if prior else None,
        "revenue_tag": tag,
        "prior_revenue_tag": prior[2] if prior else None,
        "revenue_source": source,
        "prior_revenue_source": prior[3] if prior else None,
        "operating_income_source": operating[1] if operating else None,
        "net_income_source": net[1] if net else None,
        "filings_link": EDGAR_COMPANY_URL.format(cik=f"{cik:010d}"),
    }


def large_companies_missing(period, rows, get_frame, tickers_table, min_revenue=LARGE_COMPANY_REVENUE):
    """
    Large companies that file quarterly reports but are NOT in the scan for
    `period`. Large = revenue over $10B in the previous calendar year (SEC
    annual frame) or, when the SEC has no full-year figure for the company,
    over a quarter of that in its latest quarter. Quarterly filer = it is in
    the frame for one of the three quarters before, or for the same quarter
    a year earlier (companies with 12- and 16-week quarters, like Costco,
    are not in every frame). Only companies with a ticker. Largest first.
    """
    annual = merged_revenue(get_frame, f"CY{int(period[2:6]) - 1}")
    quarters, before = [], period
    for _ in range(3):
        before = previous_period(before)
        quarters.append(before)
    quarters.append(year_earlier(period))
    quarterly_frames = [merged_revenue(get_frame, p) for p in quarters]   # newest first
    tickers = primary_tickers(tickers_table)
    have = {int(r["cik"]) for r in rows}

    found = []
    for cik in set().union(*quarterly_frames):
        if cik in have or cik not in tickers:
            continue
        quarterly = next(frame[cik] for frame in quarterly_frames if cik in frame)
        if cik in annual:
            size = annual[cik]["val"]
            large = size >= min_revenue
        else:
            size = quarterly["val"] * 4
            large = quarterly["val"] >= min_revenue / 4
        if large:
            found.append({"cik": cik, "ticker": tickers[cik], "company": quarterly["entityName"],
                          "annual_revenue": size, "tag": quarterly["tag"]})
    return sorted(found, key=lambda c: (-c["annual_revenue"], c["ticker"]))


def fetch_concept(cik, tag):
    """
    One tag's full history for one company (SEC companyconcept API), in the
    same shape as companyfacts so collect_periods can read it. {} if the
    company never used the tag.
    """
    try:
        concept = fetch_json(CONCEPT_URL.format(cik=f"{cik:010d}", tag=tag))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return {}
        raise
    return {"facts": {"us-gaap": {tag: concept}}}


def quarter_for_period(quarters, period):
    """The quarter (from build_quarters) that falls in calendar quarter `period`, or None."""
    matches = [q for end, q in quarters.items() if calendar_period(end) == period]
    if not matches:
        return None
    target = to_date(period_end(period))
    return min(matches, key=lambda q: abs((to_date(q["end"]) - target).days))


def scan_row_from_filings(period, company, get_concept, tags=None):
    """
    A scan row for a company that is missing from the SEC frame, built from
    its own filings (companyconcept). This is how a fiscal Q4 that is only
    inside a 10-K (e.g. Apple's quarter ending in September) gets in:
    Q4 = full year (10-K) minus the first nine months (Q3 10-Q), marked
    derived. Returns None if the company has not reported the quarter yet.
    `company` is one entry from large_companies_missing. `tags` are the
    revenue tags to try in order (default: the tag the company used last);
    the year-earlier quarter may come from an earlier tag in that list
    (Costco switched tags in 2026).
    """
    cik = company["cik"]
    tags = tags or [company["tag"]]
    built = {}

    def quarters_of(tag):
        if tag not in built:
            built[tag] = build_quarters(collect_periods(get_concept(cik, tag), tag)[1], cik)
        return built[tag]

    for position, tag in enumerate(tags):
        quarter = quarter_for_period(quarters_of(tag), period)
        if quarter:
            break
    else:
        return None

    prior = None
    for prior_tag in [tag] + tags[:position]:          # only tags already downloaded
        prior_end = same_quarter_last_year(quarters_of(prior_tag), quarter["end"])
        if prior_end:
            found = quarters_of(prior_tag)[prior_end]
            prior = (prior_end, found["value"], prior_tag, found["source"])
            break

    def same_end(other_tag):
        _, other = collect_periods(get_concept(cik, other_tag), other_tag)
        match = build_quarters(other, cik).get(quarter["end"])
        return (match["value"], match["source"]) if match else None

    return scan_row(
        cik, company["company"], company["ticker"], quarter["start"], quarter["end"],
        revenue=(quarter["value"], tag, quarter["source"]),
        prior=prior,
        operating=same_end(OPERATING_INCOME_TAG),
        net=same_end(NET_INCOME_TAG),
        derived=quarter["derived"],
    )


def latest_filing_for_period(period, submissions):
    """
    For a company whose figures for `period` are not in the structured data:
    the sign that it has reported, from its filing list. Returns
    (form, filing date, link):
      - the 10-Q or 10-K for its quarter that falls in `period`, or else
      - its earnings release for that quarter: the first 8-K under Item 2.02
        filed AFTER the report for the quarter before (that one belongs to
        the previous quarter) and at most 100 days after the calendar quarter, or
      - None if there is neither yet.
    """
    recent = submissions["filings"]["recent"]
    cik = int(submissions["cik"])
    end = to_date(period_end(period))
    earliest = (end - timedelta(days=45)).isoformat()
    latest = (end + timedelta(days=100)).isoformat()
    filings = list(zip(recent["form"], recent["filingDate"], recent["reportDate"], recent["items"],
                       recent["accessionNumber"]))
    report, release = None, None
    for form, filed, report_date, items, accession in filings:
        if form not in ("10-Q", "10-K") or not report_date:
            continue
        quarter = calendar_period(report_date)
        if quarter == period and (report is None or filed < report[1]):
            report = (form, filed, accession)
        if quarter == previous_period(period):
            earliest = max(earliest, filed)
    for form, filed, report_date, items, accession in filings:
        if form == "8-K" and "2.02" in items.split(",") and earliest < filed <= latest:
            if release is None or filed < release[1]:
                release = ("8-K", filed, accession)
    chosen = report or release
    if chosen is None:
        return None
    return chosen[0], chosen[1], filing_link(cik, chosen[2])


def complete_scan(period, rows, get_frame, tickers_table, get_concept, get_submissions):
    """
    Fill gaps in a frame scan for large companies (see large_companies_missing).
    Returns (extra rows, still missing). Each still-missing entry has ticker,
    company, cik, annual_revenue, and either a filing (form, date, link) that
    shows the company has reported (not yet in the SEC's structured data) or
    None, with its EDGAR page as the link.
    About 2 to 4 small SEC requests per missing company (one or two more when
    a company has filed but its usual revenue tag has nothing for the quarter).
    """
    downloaded = {}

    def concept(cik, tag):                  # download each tag only once
        if (cik, tag) not in downloaded:
            downloaded[(cik, tag)] = get_concept(cik, tag)
        return downloaded[(cik, tag)]

    def check(company):
        row = scan_row_from_filings(period, company, concept)
        if row:
            return row, None
        filing = latest_filing_for_period(period, get_submissions(company["cik"]))
        if filing and filing[0] in ("10-Q", "10-K"):
            # The report is filed: the company may have switched to one of the two
            # most used revenue tags (as Costco did in 2026). Try those too.
            others = [t for t in REVENUE_TAGS[:2] if t != company["tag"]]
            row = scan_row_from_filings(period, company, concept, tags=[company["tag"]] + others)
            if row:
                return row, None
        return None, filing

    companies = large_companies_missing(period, rows, get_frame, tickers_table)
    # Four downloads at a time; fetch_json still starts at most 5 requests per second.
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(check, companies))

    extra, missing = [], []
    for company, (row, filing) in zip(companies, results):
        if row:
            extra.append(row)
            continue
        missing.append({
            "ticker": company["ticker"],
            "company": company["company"],
            "cik": f"{company['cik']:010d}",
            "annual_revenue": company["annual_revenue"],
            "filing_form": filing[0] if filing else None,
            "filing_date": filing[1] if filing else None,
            "link": filing[2] if filing else EDGAR_COMPANY_URL.format(cik=f"{company['cik']:010d}"),
        })
    return extra, missing


def fetch_submissions(cik):
    """The company's filing list (SEC submissions API)."""
    return fetch_json(SUBMISSIONS_URL.format(cik=f"{cik:010d}"))


# ---------------------------------------------------------------------------
# 7. Analysing one company (command line)
# ---------------------------------------------------------------------------

def analyse(ticker, tickers_table):
    """Download, compare and print one company. Return the rows for the CSV."""
    cik, name = find_company(ticker, tickers_table)
    facts = fetch_json(FACTS_URL.format(cik=f"{cik:010d}"))
    result = compare_latest(facts, cik)
    print_summary(ticker, name, cik, result)

    # Warn if newer results were already announced in an 8-K press release.
    # This check is extra information, so a problem here should not stop the run.
    try:
        release = newer_earnings_release(cik)
    except (urllib.error.URLError, OSError, KeyError, ValueError) as error:
        print(f"(Could not check for newer 8-K earnings releases: {error})")
        release = None
    if release:
        release_date, release_link = release
        print(f"WARNING: Newer results announced on {release_date} in an 8-K, "
              "not yet in the structured SEC data.")
        print(f"         {release_link}")

    now, old, currency = result["current"], result["previous"], result["currency"]

    def period(q):
        return f"{q['start']} to {q['end']}"

    def fiscal_label(q):
        return q["label"] + (" (derived: full year minus 9 months)" if q["derived"] else "")

    comparison = f"{period(now)} vs {period(old)}"
    labels = f"{fiscal_label(now)} vs {fiscal_label(old)}"
    rows = [
        [ticker, "Revenue", period(now), fiscal_label(now), currency, now["revenue"], now["revenue_source"]],
        [ticker, "Revenue", period(old), fiscal_label(old), currency, old["revenue"], old["revenue_source"]],
    ]
    if now["operating_income"] is not None and old["operating_income"] is not None:
        rows += [
            [ticker, "Operating income", period(now), fiscal_label(now), currency,
             now["operating_income"], now["operating_income_source"]],
            [ticker, "Operating income", period(old), fiscal_label(old), currency,
             old["operating_income"], old["operating_income_source"]],
        ]
    rows.append([ticker, "Revenue growth YoY (%)", comparison, labels, "%",
                 round(result["revenue_growth_pct"], 2), "calculated from the revenue rows above"])
    if result["margin_change_pp"] is not None:
        rows.append([ticker, "Operating margin change (percentage points)", comparison, labels, "pp",
                     round(result["margin_change_pp"], 2),
                     "calculated from the revenue and operating income rows above"])
    # Save the 8-K warning too.
    if release:
        rows.append([ticker, "Newer 8-K earnings release", release_date,
                     "Not yet in the structured SEC data", "", "", release_link])
    return [dict(zip(CSV_COLUMNS, row)) for row in rows]


def millions(value):
    return "not reported" if value is None else f"{value / 1_000_000:,.0f}"


def percent(value, sign=False, suffix="%"):
    if value is None:
        return "not reported"
    return f"{value:+.1f}{suffix}" if sign else f"{value:.1f}{suffix}"


def print_summary(ticker, name, cik, result):
    now, old = result["current"], result["previous"]
    line = "=" * 72
    print(line)
    print(f"{name} ({ticker})   SEC CIK {cik:010d}")
    print(f"Latest quarter : {now['label']}   {now['start']} to {now['end']}"
          + ("   (derived: full year minus 9 months)" if now["derived"] else ""))
    print(f"Compared with  : {old['label']}   {old['start']} to {old['end']}")
    print("                 (the same quarter one year earlier)")
    print("-" * 72)
    print(f"{'In ' + result['currency'] + ' millions':<28}{'Latest':>20}{'Year earlier':>20}")
    print(f"{'Revenue':<28}{millions(now['revenue']):>20}{millions(old['revenue']):>20}")
    print(f"{'Operating income':<28}{millions(now['operating_income']):>20}"
          f"{millions(old['operating_income']):>20}")
    print(f"{'Operating margin':<28}{percent(now['operating_margin_pct']):>20}"
          f"{percent(old['operating_margin_pct']):>20}")
    print("-" * 72)
    print(f"Revenue growth, year over year : {percent(result['revenue_growth_pct'], sign=True)}")
    print(f"Operating margin change        : "
          f"{percent(result['margin_change_pp'], sign=True, suffix=' percentage points')}")
    print(f"Revenue XBRL tag used          : {result['revenue_tag']}")
    print(f"Source (latest quarter)        : {now['revenue_source']}")
    if old["revenue_source"] != now["revenue_source"]:
        print(f"Source (year earlier)          : {old['revenue_source']}")


# ---------------------------------------------------------------------------
# 8. Saving to data/results.csv
# ---------------------------------------------------------------------------

def save_rows(new_rows, tickers_done):
    """Write the results, replacing any older rows for the same tickers."""
    RESULTS_FILE.parent.mkdir(parents=True, exist_ok=True)

    kept_rows = []
    if RESULTS_FILE.exists():
        with open(RESULTS_FILE, newline="", encoding="utf-8") as f:
            kept_rows = [row for row in csv.DictReader(f) if row.get("ticker") not in tickers_done]

    with open(RESULTS_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(kept_rows + new_rows)


# ---------------------------------------------------------------------------
# 9. The main program
# ---------------------------------------------------------------------------

def main():
    tickers = [t.strip().upper() for t in sys.argv[1:] if t.strip()]
    if not tickers:
        print("Usage: python3 verqel.py TICKER [TICKER ...]   e.g. python3 verqel.py NVDA")
        return 1
    if "@" not in CONTACT_EMAIL:
        print("The SEC asks for a contact email in every request. Set yours first:")
        print('    export VERQEL_CONTACT_EMAIL="you@example.com"')
        return 1

    print(DISCLAIMER)
    try:
        tickers_table = fetch_json(TICKERS_URL)
    except (urllib.error.URLError, OSError) as error:
        print(f"Could not download the SEC ticker list: {error}")
        return 1

    all_rows, done = [], []
    for ticker in tickers:
        try:
            all_rows += analyse(ticker, tickers_table)
            done.append(ticker)
        except VerqelError as error:
            print(f"{ticker}: {error}")
        except urllib.error.HTTPError as error:
            print(f"{ticker}: the SEC returned an error ({error.code} {error.reason}).")
        except (urllib.error.URLError, OSError) as error:
            print(f"{ticker}: could not reach the SEC ({error}).")

    if all_rows:
        save_rows(all_rows, done)
        print("=" * 72)
        print(f"Saved {len(all_rows)} rows for {', '.join(done)} to {RESULTS_FILE}")
    print(DISCLAIMER)
    return 0 if len(done) == len(tickers) else 1


if __name__ == "__main__":
    sys.exit(main())
