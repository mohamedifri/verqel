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
import os
import sys
import threading
import time
import urllib.error
import urllib.request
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

    with _request_lock:
        # Wait if the previous request was less than 0.2 seconds ago.
        wait = SECONDS_BETWEEN_REQUESTS - (time.monotonic() - _last_request_time)
        if wait > 0:
            time.sleep(wait)

        request = urllib.request.Request(url, headers={
            "User-Agent": USER_AGENT,
            "Accept-Encoding": "gzip",   # ask for compressed data: faster downloads
        })
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                body = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
        finally:
            _last_request_time = time.monotonic()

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
                "fiscal_year": oldest["fy"],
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
                    "fiscal_year": year["oldest"]["fy"],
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
                "fiscal_year": recs["oldest"]["fy"],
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
# 5. Analysing one company
# ---------------------------------------------------------------------------

def analyse(ticker, tickers_table):
    """Download, compare and print one company. Return the rows for the CSV."""
    cik, name = find_company(ticker, tickers_table)
    facts = fetch_json(FACTS_URL.format(cik=f"{cik:010d}"))

    revenue_tag, currency, revenue = revenue_quarters(facts, cik)
    op_currency, op_periods = collect_periods(facts, OPERATING_INCOME_TAG)
    operating = build_quarters(op_periods, cik)
    if not operating:
        raise VerqelError("No quarterly operating income was found in the SEC data.")
    if op_currency != currency:
        raise VerqelError(f"Revenue is in {currency} but operating income is in {op_currency}.")

    # Only use quarters where we have BOTH revenue and operating income.
    common_ends = sorted(set(revenue) & set(operating))
    if not common_ends:
        raise VerqelError("Revenue and operating income have no quarter in common.")
    latest_end = common_ends[-1]
    prior_end = same_quarter_last_year(common_ends, latest_end)
    if prior_end is None:
        raise VerqelError(f"The same quarter one year before {latest_end} was not found.")

    now_rev, old_rev = revenue[latest_end], revenue[prior_end]
    now_op, old_op = operating[latest_end], operating[prior_end]

    # The label comes from the latest quarter, e.g. "Q3 FY2027" -> "Q3 FY2026".
    now_label = f"{now_rev['quarter']} FY{now_rev['fiscal_year']}"
    old_label = f"{now_rev['quarter']} FY{now_rev['fiscal_year'] - 1}"
    if now_rev["derived"]:
        now_label += " (derived: full year minus 9 months)"
        old_label += " (derived: full year minus 9 months)"

    # The calculations.
    revenue_growth = (now_rev["value"] - old_rev["value"]) / abs(old_rev["value"]) * 100
    now_margin = now_op["value"] / now_rev["value"] * 100
    old_margin = old_op["value"] / old_rev["value"] * 100
    margin_change = now_margin - old_margin

    print_summary(ticker, name, cik, revenue_tag, currency, now_label, old_label,
                  now_rev, old_rev, now_op, old_op,
                  now_margin, old_margin, revenue_growth, margin_change)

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

    def period(q):
        return f"{q['start']} to {q['end']}"

    comparison = f"{period(now_rev)} vs {period(old_rev)}"
    rows = [
        [ticker, "Revenue", period(now_rev), now_label, currency, now_rev["value"], now_rev["source"]],
        [ticker, "Revenue", period(old_rev), old_label, currency, old_rev["value"], old_rev["source"]],
        [ticker, "Operating income", period(now_op), now_label, currency, now_op["value"], now_op["source"]],
        [ticker, "Operating income", period(old_op), old_label, currency, old_op["value"], old_op["source"]],
        [ticker, "Revenue growth YoY (%)", comparison, f"{now_label} vs {old_label}",
         "%", round(revenue_growth, 2), "calculated from the revenue rows above"],
        [ticker, "Operating margin change (percentage points)", comparison,
         f"{now_label} vs {old_label}", "pp", round(margin_change, 2),
         "calculated from the revenue and operating income rows above"],
    ]
    # Save the 8-K warning too, so the website can show it.
    if release:
        rows.append([ticker, "Newer 8-K earnings release", release_date,
                     "Not yet in the structured SEC data", "", "", release_link])
    return [dict(zip(CSV_COLUMNS, row)) for row in rows]


def millions(value):
    return f"{value / 1_000_000:,.0f}"


def print_summary(ticker, name, cik, revenue_tag, currency, now_label, old_label,
                  now_rev, old_rev, now_op, old_op,
                  now_margin, old_margin, revenue_growth, margin_change):
    line = "=" * 72
    print(line)
    print(f"{name} ({ticker})   SEC CIK {cik:010d}")
    print(f"Latest quarter : {now_label}   {now_rev['start']} to {now_rev['end']}")
    print(f"Compared with  : {old_label}   {old_rev['start']} to {old_rev['end']}")
    print("                 (the same quarter one year earlier)")
    print("-" * 72)
    print(f"{'In ' + currency + ' millions':<28}{'Latest':>20}{'Year earlier':>20}")
    print(f"{'Revenue':<28}{millions(now_rev['value']):>20}{millions(old_rev['value']):>20}")
    print(f"{'Operating income':<28}{millions(now_op['value']):>20}{millions(old_op['value']):>20}")
    print(f"{'Operating margin':<28}{now_margin:>19.1f}%{old_margin:>19.1f}%")
    print("-" * 72)
    print(f"Revenue growth, year over year : {revenue_growth:+.1f}%")
    print(f"Operating margin change        : {margin_change:+.1f} percentage points")
    print(f"Revenue XBRL tag used          : {revenue_tag}")
    print(f"Source (latest quarter)        : {now_rev['source']}")
    if old_rev["source"] != now_rev["source"]:
        print(f"Source (year earlier)          : {old_rev['source']}")


# ---------------------------------------------------------------------------
# 6. Saving to data/results.csv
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
# 7. The main program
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
