#!/usr/bin/env python3
"""
VERQEL - build the data for the public website.

GitHub Actions runs this every night (.github/workflows/nightly.yml).
You can also run it on your Mac:
    python3 build_site_data.py

What it does:
    1. Runs the single-company engine for every ticker in tickers.txt
       (latest quarter vs the same quarter one year earlier)
       -> data/companies.json
    2. Lists the 10-Qs, 10-Ks and 8-K earnings releases (Item 2.02) those
       companies filed in the last 14 days, newest first
       -> data/what_changed.json
    3. Runs the market scan for the latest well-covered calendar quarter:
       the 25 largest year-over-year revenue changes among companies with
       revenue over $10B
       -> data/market_scan.json

A file is only rewritten when its figures changed. So "last_updated" is the
time (UTC) the data last changed, and git only sees real changes.

The SEC contact email comes from the VERQEL_CONTACT_EMAIL environment
variable (a repository secret on GitHub). It is never written in the code.
About 80 SEC requests in total, at most 5 per second (see verqel.fetch_json).
Only Python's standard library is used.

VERQEL shows public financial data for research and education.
It is not investment advice.
"""

import json
import sys
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

import verqel

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
TICKERS_FILE = ROOT / "tickers.txt"

RECENT_DAYS = 14                         # "What changed": filings from the last 14 days
SCAN_MIN_REVENUE = 10_000_000_000        # market scan: revenue over $10B in the quarter
SCAN_TOP = 25
SCAN_TITLE = "Largest year-over-year revenue changes, revenue over $10B"
CALENDAR_NOTE = ("Calendar quarters (CY) are SEC frames: for each company, the reported quarter closest "
                 "to the calendar quarter, which can differ from its fiscal quarter. Revenue is read from "
                 "every standard revenue tag a company uses. Large companies missing from a frame are read "
                 "from their own filings: a fiscal Q4 that is only in a 10-K is derived as full year minus "
                 "nine months (marked \"derived Q4\"). Companies that report in other currencies are not included.")
SOURCE = "SEC EDGAR (data.sec.gov), official company filings"
FORM_NAMES = {
    "10-Q": "Quarterly report (10-Q)",
    "10-K": "Annual report (10-K)",
    "8-K": "Earnings release (8-K, Item 2.02)",
}
# Problems reaching the SEC (HTTPError is a URLError; bad JSON is a ValueError).
NETWORK_ERRORS = (urllib.error.URLError, OSError, ValueError)


# ---------------------------------------------------------------------------
# 1. Small helpers
# ---------------------------------------------------------------------------

def read_tickers(path=TICKERS_FILE):
    """Tickers from tickers.txt: one per line, '#' starts a comment, duplicates skipped."""
    tickers = []
    for line in path.read_text(encoding="utf-8").splitlines():
        ticker = line.split("#")[0].strip().upper()
        if ticker and ticker not in tickers:
            tickers.append(ticker)
    return tickers


def tidy(value):
    """Round decimals (percentages) to 2 places so the files stay small and stable."""
    if isinstance(value, float):
        return round(value, 2)
    if isinstance(value, dict):
        return {key: tidy(item) for key, item in value.items()}
    if isinstance(value, list):
        return [tidy(item) for item in value]
    return value


def load_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_json(name, payload, now):
    """Write data/<name> only if the figures changed. Return True if it was written."""
    path = DATA_DIR / name
    payload = json.loads(json.dumps(tidy(dict(payload, source=SOURCE, disclaimer=verqel.DISCLAIMER))))
    old = load_json(path) or {}
    old.pop("last_updated", None)
    if old == payload:
        print(f"{name}: no change")
        return False
    payload = {"last_updated": now.strftime("%Y-%m-%dT%H:%M:%SZ"), **payload}
    DATA_DIR.mkdir(exist_ok=True)
    path.write_text(json.dumps(payload, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{name}: updated")
    return True


# ---------------------------------------------------------------------------
# 2. One company: the comparison and its recent filings
# ---------------------------------------------------------------------------

def recent_filings(cik, submissions, since):
    """10-Qs, 10-Ks and 8-K earnings releases (Item 2.02) filed on or after `since`."""
    recent = submissions["filings"]["recent"]
    found = []
    for form, filed, items, accession, report_date in zip(
            recent["form"], recent["filingDate"], recent["items"],
            recent["accessionNumber"], recent["reportDate"]):
        if filed < since:
            continue
        if form in ("10-Q", "10-K") or (form == "8-K" and "2.02" in items.split(",")):
            found.append({
                "filed": filed,
                "form": form,
                "description": FORM_NAMES[form],
                "period_end": report_date if form != "8-K" and report_date else None,
                "link": verqel.filing_link(cik, accession),
            })
    return found


def company_entry(ticker, tickers_table, since):
    """Return (entry for companies.json, recent filings for what_changed.json)."""
    cik, name = verqel.find_company(ticker, tickers_table)
    cik10 = f"{cik:010d}"
    facts = verqel.fetch_json(verqel.FACTS_URL.format(cik=cik10))
    submissions = verqel.fetch_json(verqel.SUBMISSIONS_URL.format(cik=cik10))

    entry = {"ticker": ticker, "name": name, "cik": cik10,
             "filings_link": verqel.EDGAR_COMPANY_URL.format(cik=cik10)}
    try:
        entry.update(verqel.compare_latest(facts, cik))
    except verqel.VerqelError as error:
        entry["error"] = str(error)
    release = verqel.newer_earnings_release(cik, submissions)
    entry["newer_earnings_release"] = {"filed": release[0], "link": release[1]} if release else None

    filings = [dict(f, ticker=ticker, name=name) for f in recent_filings(cik, submissions, since)]
    return entry, filings


# ---------------------------------------------------------------------------
# 3. Market scan (SEC Frames API)
# ---------------------------------------------------------------------------

def market_scan(tickers_table, today):
    """The 25 largest revenue changes (YoY %) among companies with revenue over $10B."""
    frames = {}

    def get_frame(tag, period):           # download each frame only once per run
        if (tag, period) not in frames:
            frames[(tag, period)] = verqel.fetch_frame(tag, period)
        return frames[(tag, period)]

    periods = verqel.ended_calendar_quarters(today, 5)
    period = verqel.well_covered_period(periods, lambda p: verqel.frame_coverage(get_frame, p))
    rows = verqel.scan_frames(period, get_frame, tickers_table)
    # Large companies missing from the frames: read from their own filings
    # (a fiscal Q4 only in a 10-K is derived), or listed as not yet available.
    extra, missing = verqel.complete_scan(period, rows, get_frame, tickers_table,
                                          verqel.fetch_concept, verqel.fetch_submissions)
    rows = rows + extra

    large = [r for r in rows if r["revenue"] >= SCAN_MIN_REVENUE]
    with_growth = [r for r in large if r["revenue_growth_pct"] is not None]
    top = sorted(with_growth, key=lambda r: (-r["revenue_growth_pct"], r["company"]))[:SCAN_TOP]
    return {
        "title": SCAN_TITLE,
        "period": period,
        "period_label": verqel.period_label(period),
        "min_revenue_usd": SCAN_MIN_REVENUE,
        "sorted_by": "Revenue growth vs the same calendar quarter one year earlier (%), highest first",
        "companies_scanned": len(rows),
        "companies_over_min_revenue": len(large),
        "companies_with_year_earlier_revenue": len(with_growth),
        "companies_with_derived_q4": len(extra),
        "note": CALENDAR_NOTE,
        "rows": top,
        "not_yet_in_structured_data": missing,
    }


# ---------------------------------------------------------------------------
# 4. The main program
# ---------------------------------------------------------------------------

def main():
    if "@" not in verqel.CONTACT_EMAIL:
        print("The SEC asks for a contact email. Set the VERQEL_CONTACT_EMAIL environment variable "
              "(on GitHub: a repository secret with that name).")
        return 1
    print(verqel.DISCLAIMER)
    now = datetime.now(timezone.utc)
    since = (now.date() - timedelta(days=RECENT_DAYS)).isoformat()
    tickers = read_tickers()

    try:
        tickers_table = verqel.fetch_json(verqel.TICKERS_URL)
    except NETWORK_ERRORS as error:
        print(f"Could not download the SEC ticker list ({error}). Nothing was changed.")
        return 1

    # Last run's files: used for a company if the SEC cannot be reached for it this time.
    old_companies = {c["ticker"]: c for c in (load_json(DATA_DIR / "companies.json") or {}).get("companies", [])}
    old_filings = (load_json(DATA_DIR / "what_changed.json") or {}).get("filings", [])

    companies, filings, unreachable = [], [], 0
    for ticker in tickers:
        try:
            entry, found = company_entry(ticker, tickers_table, since)
        except verqel.VerqelError as error:          # e.g. a typo in tickers.txt
            entry, found = {"ticker": ticker, "error": str(error)}, []
        except NETWORK_ERRORS as error:
            unreachable += 1
            print(f"{ticker}: could not reach the SEC ({error}); keeping last run's data.")
            entry = old_companies.get(ticker, {"ticker": ticker, "error": "The SEC data could not be downloaded."})
            found = [f for f in old_filings if f["ticker"] == ticker and f["filed"] >= since]
        companies.append(entry)
        filings += found
        print(f"{ticker}: {entry.get('error') or entry['current']['label']}")

    if unreachable == len(tickers):
        print("The SEC could not be reached for any company. Nothing was changed.")
        return 1

    filings.sort(key=lambda f: (f["filed"], f["ticker"], f["form"]), reverse=True)
    save_json("companies.json", {"tickers_file": "tickers.txt", "companies": companies}, now)
    save_json("what_changed.json", {"days": RECENT_DAYS, "filings": filings}, now)

    try:
        scan = market_scan(tickers_table, now.date())
    except NETWORK_ERRORS as error:
        print(f"Market scan skipped: could not reach the SEC ({error}). Keeping last run's scan.")
    else:
        print(f"Market scan {scan['period']}: {scan['companies_scanned']:,} companies scanned, "
              f"{scan['companies_over_min_revenue']:,} with revenue over $10B.")
        save_json("market_scan.json", scan, now)

    print(verqel.DISCLAIMER)
    return 0


if __name__ == "__main__":
    sys.exit(main())
