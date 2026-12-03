"""
VERQEL research app (Streamlit).

Two views:
  - Single company: type any US ticker and see 8 quarters of official SEC
    data, the latest quarter against the same quarter one year earlier, the
    newest filings, and a source link for every number.
  - Compare companies: type 2 to 4 tickers and compare operating margin and
    revenue growth over the last 8 quarters, with a table, a plain-English
    summary (numbers only) and a CSV download.
  - Market scanner: one calendar quarter for ALL SEC filers at once (SEC
    Frames API), with filters, sorting, the top 50 and a CSV download.

Run it on your Mac:
    .venv/bin/streamlit run app.py

The SEC asks for a contact email. The app reads it from Streamlit secrets
(VERQEL_CONTACT_EMAIL). On your own Mac it can also come from the
environment variable with the same name. It is never written in the code.

VERQEL shows public financial data for research and education.
It is not investment advice.
"""

import importlib.util
import json
import os
import re
import sys
import urllib.error
from datetime import date
from pathlib import Path

import altair as alt          # chart library that comes with Streamlit
import pandas as pd
import streamlit as st

APP_FOLDER = Path(__file__).resolve().parent


def load_local(name):
    """
    Load one of this app's own files (verqel.py, charts.py) by its path.

    A plain `import verqel` is not safe here: the repository folder is also
    called "verqel" (Streamlit Cloud clones it into .../verqel/), so Python
    can pick up the FOLDER as an empty package instead of verqel.py, which
    fails with "AttributeError: module 'verqel' has no attribute ...".
    A loaded file is kept between reruns (verqel.py holds the SEC rate
    limiter) and loaded again only if it changed on disk.
    """
    path = APP_FOLDER / f"{name}.py"
    changed = path.stat().st_mtime
    module = sys.modules.get(name)
    if module is not None and getattr(module, "__file__", None) == str(path) \
            and getattr(module, "_loaded_mtime", None) == changed:
        return module
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    module._loaded_mtime = changed
    return module


verqel = load_local("verqel")
charts = load_local("charts")

QUARTERS_TO_SHOW = 8
CACHE_SECONDS = 60 * 60          # keep SEC answers for 1 hour
EDGAR_COMPANY_URL = verqel.EDGAR_COMPANY_URL
TICKER_PATTERN = re.compile(r"[A-Z0-9.\-]{1,10}")
CSV_NOTICE = "Data: SEC EDGAR (data.sec.gov). " + verqel.ACCURACY_NOTE + " " + verqel.DISCLAIMER
FRAME_CACHE_SECONDS = 24 * 60 * 60   # keep Frames answers for 24 hours
SCANNER_TOP = 50

st.set_page_config(page_title="VERQEL research", layout="wide")


# ---------------------------------------------------------------------------
# 1. The contact email for the SEC (from secrets, never from the code)
# ---------------------------------------------------------------------------

def contact_email():
    try:
        email = st.secrets["VERQEL_CONTACT_EMAIL"]
    except Exception:   # no secrets file on this computer: use the environment variable
        email = os.environ.get("VERQEL_CONTACT_EMAIL", "")
    return str(email).strip()


# ---------------------------------------------------------------------------
# 2. Downloading, with a 1-hour cache
# ---------------------------------------------------------------------------

@st.cache_data(ttl=CACHE_SECONDS, max_entries=64, show_spinner=False)
def sec_json(url):
    """Download from the SEC once, then reuse the answer for 1 hour.
    verqel.fetch_json also keeps every request at least 0.2 s apart."""
    return verqel.fetch_json(url)


@st.cache_data(ttl=FRAME_CACHE_SECONDS, max_entries=64, show_spinner=False)
def sec_frame(tag, period):
    """One figure (tag) for ALL companies in one calendar quarter, e.g. CY2026Q3.
    One request per tag and quarter, kept for 24 hours. [] if the SEC has none."""
    return verqel.fetch_frame(tag, period)


# ---------------------------------------------------------------------------
# Charts: theme, colours per company, source line and PNG download
# ---------------------------------------------------------------------------

def theme_mode():
    """'dark' or 'light', following the app's current theme."""
    try:
        return "dark" if st.context.theme.type == "dark" else "light"
    except AttributeError:
        return "light"


def company_colors(tickers):
    """The same colour for a company in every chart during this visit."""
    slots = charts.assign_colors(tickers, st.session_state.setdefault("chart_colors", {}))
    return charts.colors_for(slots, theme_mode())


@st.cache_data(max_entries=64, show_spinner=False)
def chart_png(spec_json):
    """PNG bytes for a chart spec (made once, then reused), or None without vl-convert."""
    return charts.png_from_spec(spec_json)


def show_chart(chart, file_name, derived=False):
    """Draw a chart with its source line underneath and a PNG download button."""
    st.altair_chart(chart)
    st.caption(charts.SOURCE_LINE + (" " + charts.DERIVED_NOTE if derived else ""))
    png = chart_png(json.dumps(charts.png_spec(chart, theme_mode())))
    if png:
        st.download_button("Download chart (PNG)", data=png, file_name=file_name, mime="image/png",
                           key="png_" + file_name)


# ---------------------------------------------------------------------------
# 3. Turning SEC facts into quarters
# ---------------------------------------------------------------------------

def links_of(quarter):
    """A quarter's source as a list: one filing, or two for a derived Q4."""
    return quarter["source"].split(" minus ") if quarter else []


growth_pct = verqel.growth_pct     # (new - old) / |old| x 100, shared with the nightly site build


def collect_metrics(facts, cik):
    """Return {metric name: {end date: quarter}} for the five figures."""
    try:
        revenue_tag, _, revenue = verqel.revenue_quarters(facts, cik)
    except verqel.VerqelError:
        revenue_tag, revenue = None, {}

    def quarters(tag, unit="USD", derive_q4=True):
        _, periods = verqel.collect_periods(facts, tag, unit)
        return verqel.build_quarters(periods, cik, derive_q4=derive_q4)

    metrics = {
        "Revenue": revenue,
        "Operating income": quarters(verqel.OPERATING_INCOME_TAG),
        "Net income": quarters(verqel.NET_INCOME_TAG),
        # EPS is per share, so Q4 cannot be worked out as full year minus 9 months.
        "EPS (diluted)": quarters(verqel.EPS_DILUTED_TAG, unit="USD/shares", derive_q4=False),
    }
    return revenue_tag, metrics


def value(metrics, name, end):
    quarter = metrics[name].get(end)
    return quarter["value"] if quarter else None


def label(metrics, end):
    for name in ("Revenue", "Operating income", "Net income", "EPS (diluted)"):
        quarter = metrics[name].get(end)
        if quarter:
            return f"{quarter['quarter']} FY{quarter['fiscal_year']}"
    return end


def margin(metrics, end):
    income, revenue = value(metrics, "Operating income", end), value(metrics, "Revenue", end)
    if income is None or not revenue:
        return None
    return income / revenue * 100


def revenue_growth(metrics, end):
    """Revenue growth % against the same quarter one year earlier (by actual dates)."""
    revenue_ends = sorted(metrics["Revenue"])
    if end not in metrics["Revenue"]:
        return None
    year_ago = verqel.same_quarter_last_year(revenue_ends, end)
    if year_ago is None:
        return None
    return growth_pct(value(metrics, "Revenue", end), value(metrics, "Revenue", year_ago))


def millions(amount):
    return None if amount is None else amount / 1_000_000


def load_company(ticker):
    """Download (from the 1-hour cache when possible) and organise one company.
    Problems are raised as VerqelError with a plain-English message."""
    try:
        cik, name = verqel.find_company(ticker, sec_json(verqel.TICKERS_URL))
        cik10 = f"{cik:010d}"
        facts = sec_json(verqel.FACTS_URL.format(cik=cik10))
        submissions = sec_json(verqel.SUBMISSIONS_URL.format(cik=cik10))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise verqel.VerqelError(f"The SEC has no structured financial data for {ticker}.")
        raise verqel.VerqelError(f"The SEC returned an error for {ticker} "
                                 f"({error.code} {error.reason}). Try again in a minute.")
    except (urllib.error.URLError, OSError) as error:
        raise verqel.VerqelError(f"Could not reach the SEC ({error}).")

    revenue_tag, metrics = collect_metrics(facts, cik)
    all_ends = set(metrics["Revenue"]) | set(metrics["Operating income"]) | set(metrics["Net income"])
    return {
        "ticker": ticker, "cik": cik, "cik10": cik10, "name": name, "facts": facts,
        "submissions": submissions, "revenue_tag": revenue_tag, "metrics": metrics,
        "ends": sorted(all_ends)[-QUARTERS_TO_SHOW:],      # oldest -> newest
    }


def show_release_warning(company):
    release = verqel.newer_earnings_release(company["cik"], company["submissions"])
    if release:
        st.warning(f"{company['ticker']}: newer results announced on {release[0]} in an 8-K, "
                   f"not yet in the structured SEC data. [Open the 8-K ↗]({release[1]})")


# ---------------------------------------------------------------------------
# 4. Single company view
# ---------------------------------------------------------------------------

def render_single():
    ticker = st.text_input("Type a US stock ticker", value="NVDA", max_chars=10,
                           help="For example NVDA, KO or JPM").strip().upper()
    if not TICKER_PATTERN.fullmatch(ticker):
        st.info("Type a ticker such as NVDA, KO or JPM.")
        return

    try:
        with st.spinner(f"Getting {ticker} from the SEC…"):
            company = load_company(ticker)
    except verqel.VerqelError as error:
        st.error(str(error))
        return
    cik, cik10, metrics, ends = company["cik"], company["cik10"], company["metrics"], company["ends"]

    # --- Company -----------------------------------------------------------
    st.header(f"{company['name']} ({ticker})")
    st.markdown(f"SEC CIK **{cik10}** · [All SEC filings for this company ↗]"
                f"({EDGAR_COMPANY_URL.format(cik=cik10)})")
    show_release_warning(company)

    if not ends:
        st.error("No quarterly revenue or income was found in the SEC data for this company.")
        return

    # --- Latest quarter vs the same quarter one year earlier -----------------
    revenue_ends = sorted(metrics["Revenue"]) or ends
    latest = revenue_ends[-1]
    year_ago = verqel.same_quarter_last_year(revenue_ends, latest)

    st.subheader("Latest quarter vs the same quarter one year earlier")
    if year_ago is None:
        st.info(f"The same quarter one year before {label(metrics, latest)} was not found.")
    else:
        st.write(f"**{label(metrics, latest)}** ({latest}) compared with "
                 f"**{label(metrics, year_ago)}** ({year_ago})")

        def show(number, unit):
            return "n/a" if number is None else f"{number:+.1f}{unit}"

        margin_change = None
        if margin(metrics, latest) is not None and margin(metrics, year_ago) is not None:
            margin_change = margin(metrics, latest) - margin(metrics, year_ago)

        columns = st.columns(4)
        columns[0].metric("Revenue growth",
                          show(growth_pct(value(metrics, "Revenue", latest),
                                          value(metrics, "Revenue", year_ago)), "%"))
        columns[1].metric("Operating margin change", show(margin_change, " pp"))
        columns[2].metric("Net income growth",
                          show(growth_pct(value(metrics, "Net income", latest),
                                          value(metrics, "Net income", year_ago)), "%"))
        columns[3].metric("Diluted EPS growth",
                          show(growth_pct(value(metrics, "EPS (diluted)", latest),
                                          value(metrics, "EPS (diluted)", year_ago)), "%"))
        st.caption("Growth % = (latest − year earlier) ÷ year earlier × 100. "
                   "Margin change = latest operating margin − year-earlier operating margin, "
                   "in percentage points (pp). n/a = not reported.")

    # --- 8-quarter table and chart -------------------------------------------
    st.subheader(f"Last {len(ends)} quarters")
    rows = []
    for end in reversed(ends):                           # newest first
        revenue_links = links_of(metrics["Revenue"].get(end) or metrics["Net income"].get(end))
        rows.append({
            "Quarter": label(metrics, end),
            "Period end": end,
            "Revenue ($M)": millions(value(metrics, "Revenue", end)),
            "Operating income ($M)": millions(value(metrics, "Operating income", end)),
            "Operating margin (%)": margin(metrics, end),
            "Net income ($M)": millions(value(metrics, "Net income", end)),
            "EPS diluted ($)": value(metrics, "EPS (diluted)", end),
            "Source": revenue_links[0] if revenue_links else None,
        })
    st.dataframe(
        pd.DataFrame(rows), hide_index=True, width="stretch",
        column_config={
            "Revenue ($M)": st.column_config.NumberColumn(format="localized"),
            "Operating income ($M)": st.column_config.NumberColumn(format="localized"),
            "Net income ($M)": st.column_config.NumberColumn(format="localized"),
            "Operating margin (%)": st.column_config.NumberColumn(format="%.1f%%"),
            "EPS diluted ($)": st.column_config.NumberColumn(format="%.2f"),
            "Source": st.column_config.LinkColumn(display_text="SEC filing ↗"),
        },
    )
    notes = ["None = not reported in the SEC data for that quarter (banks, for example, "
             "do not report operating income)."]
    if any(q["derived"] for q in metrics["Revenue"].values() if q["end"] in ends):
        notes.append("Q4 = full year (10-K) minus the first nine months (Q3 10-Q); "
                     "EPS is not worked out for Q4, because it cannot be subtracted that way.")
    if company["revenue_tag"]:
        notes.append(f"Revenue tag used: {company['revenue_tag']}.")
    st.caption(" ".join(notes))

    render_single_charts(company)

    # --- Source for every number ---------------------------------------------
    with st.expander("Source link for every number"):
        source_rows = []
        for end in reversed(ends):
            for metric_name, quarters in metrics.items():
                quarter = quarters.get(end)
                if not quarter:
                    continue
                links = links_of(quarter)
                source_rows.append({
                    "Quarter": label(metrics, end),
                    "Figure": metric_name,
                    "Value": (f"{quarter['value']:.2f} USD per share" if metric_name == "EPS (diluted)"
                              else f"{quarter['value'] / 1_000_000:,.0f} USD millions"),
                    "Source filing": links[0],
                    "Minus (9-month 10-Q)": links[1] if len(links) > 1 else None,
                })
        st.dataframe(
            pd.DataFrame(source_rows), hide_index=True, width="stretch",
            column_config={
                "Source filing": st.column_config.LinkColumn(display_text="Open ↗"),
                "Minus (9-month 10-Q)": st.column_config.LinkColumn(display_text="Open ↗"),
            },
        )

    render_cash_and_balance(company)

    # --- Latest 10 filings -----------------------------------------------------
    st.subheader("Latest 10 filings")
    recent = company["submissions"]["filings"]["recent"]
    filings = pd.DataFrame({
        "Form": recent["form"][:10],
        "Filed": recent["filingDate"][:10],
        "Description": recent["primaryDocDescription"][:10],
        "Link": [verqel.filing_link(cik, accession) for accession in recent["accessionNumber"][:10]],
    })
    st.dataframe(filings, hide_index=True, width="stretch",
                 column_config={"Link": st.column_config.LinkColumn(display_text="Open ↗")})


def total_debt(instants, end):
    """Total debt on one date = long-term debt (including the part due within a
    year) + short-term borrowings or commercial paper. Returns (value, parts)."""
    parts = []
    for tag in verqel.LONG_TERM_DEBT_TAGS:
        if end in instants[tag]:
            parts.append(("Long-term debt incl. current portion", instants[tag][end]))
            break
    else:
        for noncurrent, current in verqel.LONG_TERM_DEBT_PARTS:
            if end in instants[noncurrent]:
                parts.append(("Long-term debt, noncurrent", instants[noncurrent][end]))
                if end in instants[current]:
                    parts.append(("Long-term debt, current portion", instants[current][end]))
                break
    for tag, name in zip(verqel.SHORT_TERM_DEBT_TAGS, ("Short-term borrowings", "Commercial paper")):
        if end in instants[tag]:
            parts.append((name, instants[tag][end]))
            break
    if not parts:
        return None, []
    return sum(point["value"] for _, point in parts), parts


def render_cash_and_balance(company):
    """Operating cash flow, capex, free cash flow, total debt, equity and ROE."""
    facts, cik, metrics, ends = company["facts"], company["cik"], company["metrics"], company["ends"]
    ytd = lambda periods: verqel.build_quarters_from_ytd(periods, cik)
    cash_flow = ytd(verqel.collect_periods(facts, verqel.OPERATING_CASH_FLOW_TAG)[1])
    capex_tag, capex = verqel.latest_tag_quarters(facts, cik, verqel.CAPEX_TAGS, builder=ytd)
    debt_tags = (verqel.LONG_TERM_DEBT_TAGS + [t for pair in verqel.LONG_TERM_DEBT_PARTS for t in pair]
                 + verqel.SHORT_TERM_DEBT_TAGS)
    instants = {tag: verqel.collect_instants(facts, tag, cik) for tag in debt_tags + [verqel.EQUITY_TAG]}
    equity = instants[verqel.EQUITY_TAG]

    rows, sources = [], []
    for end in reversed(ends):                                   # newest first
        ocf, cap = cash_flow.get(end), capex.get(end)
        debt, debt_parts = total_debt(instants, end)
        eq = equity.get(end)
        fcf = ocf["value"] - cap["value"] if ocf and cap else None
        rows.append({
            "Quarter": label(metrics, end),
            "Period end": end,
            "Operating cash flow ($M)": millions(ocf["value"]) if ocf else None,
            "Capital expenditures ($M)": millions(cap["value"]) if cap else None,
            "Free cash flow ($M)": millions(fcf),
            "Total debt ($M)": millions(debt),
            "Shareholders' equity ($M)": millions(eq["value"]) if eq else None,
        })
        figures = [("Operating cash flow", ocf), ("Capital expenditures", cap)]
        figures += [(name, point) for name, point in debt_parts] + [("Shareholders' equity", eq)]
        for name, point in figures:
            if point:
                links = point["source"].split(" minus ")
                sources.append({"Quarter": label(metrics, end), "Figure": name,
                                "Value": f"{point['value'] / 1e6:,.0f} USD millions",
                                "Source filing": links[0],
                                "Minus (earlier year-to-date)": links[1] if len(links) > 1 else None})

    st.subheader("Cash flow and balance sheet")
    if not sources:
        st.info("No cash flow or balance sheet figures were found in the SEC data for this company.")
        return

    # Return on equity: net income over the last 4 quarters ÷ average shareholders' equity.
    net = metrics["Net income"]
    last4 = sorted(net)[-4:]
    if len(last4) == 4 and 350 <= verqel.length_in_days(net[last4[0]]["start"], last4[-1]) <= 380 \
            and last4[-1] in equity:
        ttm = sum(net[e]["value"] for e in last4)
        year_ago = verqel.same_quarter_last_year(sorted(equity), last4[-1])
        points = [equity[last4[-1]]["value"]] + ([equity[year_ago]["value"]] if year_ago else [])
        average = sum(points) / len(points)
        if average > 0:
            st.metric("Return on equity (ROE), last 4 quarters", f"{ttm / average * 100:.1f}%")
            st.caption(f"ROE = net income of the last 4 quarters ({ttm / 1e6:,.0f}) ÷ average shareholders' "
                       f"equity ({average / 1e6:,.0f}, the average of {last4[-1]}"
                       + (f" and {year_ago}" if year_ago else "") + "), in USD millions. "
                       "Sources: net income in the table above; equity below.")
        else:
            st.caption("ROE is not shown because shareholders' equity is zero or negative.")

    st.dataframe(
        pd.DataFrame(rows), hide_index=True, width="stretch",
        column_config={c: st.column_config.NumberColumn(format="localized")
                       for c in rows[0] if c.endswith("($M)")},
    )
    st.caption("Cash flows are reported year-to-date, so each quarter = this year-to-date total minus "
               "the previous one. Free cash flow = operating cash flow − capital expenditures. "
               "Total debt = long-term debt including its current portion + short-term borrowings "
               "(or commercial paper); leases are not included. None = not reported with these tags."
               + (f" Capex tag used: {capex_tag}." if capex_tag else ""))
    with st.expander("Source link for every cash flow and balance sheet number"):
        st.dataframe(
            pd.DataFrame(sources), hide_index=True, width="stretch",
            column_config={
                "Source filing": st.column_config.LinkColumn(display_text="Open ↗"),
                "Minus (earlier year-to-date)": st.column_config.LinkColumn(display_text="Open ↗"),
            },
        )


def render_single_charts(company):
    """Quarterly revenue ($B, bars) next to operating margin (%, line)."""
    ticker, metrics, ends = company["ticker"], company["metrics"], company["ends"]
    color = company_colors([ticker])[ticker]
    mode = theme_mode()

    def derived(end, *names):
        return any(metrics[n].get(end, {}).get("derived") for n in names)

    revenue = pd.DataFrame([
        {"end": e, "value": value(metrics, "Revenue", e) / 1e9, "derived": derived(e, "Revenue"),
         "fiscal": label(metrics, e)} for e in ends if value(metrics, "Revenue", e) is not None])
    margins = pd.DataFrame([
        {"series": ticker, "end": e, "value": margin(metrics, e), "fiscal": label(metrics, e),
         "derived": derived(e, "Revenue", "Operating income")} for e in ends if margin(metrics, e) is not None])

    left, right = st.columns(2)
    with left:
        if len(revenue):
            show_chart(charts.bar_chart(
                revenue, color=color, mode=mode,
                title=f"Quarterly revenue, last {len(revenue)} quarters ($B)",
                subtitle=[f"{ticker} · US$ billions", f"{charts.period_text(revenue['end'])} · by calendar quarter"]),
                f"verqel_{ticker}_revenue.png", derived=bool(revenue["derived"].any()))
    with right:
        if len(margins):
            show_chart(charts.line_chart(
                margins, colors={ticker: color}, mode=mode,
                title=f"Operating margin, last {len(margins)} quarters (%)",
                subtitle=[f"{ticker} · operating income ÷ revenue",
                          f"{charts.period_text(margins['end'])} · by calendar quarter"]),
                f"verqel_{ticker}_operating_margin.png", derived=bool(margins["derived"].any()))
        else:
            st.info(f"{ticker} does not report operating income in its SEC data "
                    "(common for banks), so there is no operating margin chart.")
    st.caption("Quarters are shown by calendar quarter: the calendar quarter whose end is closest to the "
               "date the company's quarter ended. Hover a point for the exact date and fiscal quarter.")


# ---------------------------------------------------------------------------
# 5. Compare view
# ---------------------------------------------------------------------------

def parse_tickers(text):
    """'nvda, AMD  amd' -> ['NVDA', 'AMD'] (commas or spaces, duplicates removed)."""
    parts = [part.upper() for part in re.split(r"[,;\s]+", text) if part]
    return list(dict.fromkeys(parts))


def compare_rows(company):
    """One row per quarter for one company, with full values and full sources."""
    metrics = company["metrics"]
    rows = []
    for end in company["ends"]:
        revenue_q = metrics["Revenue"].get(end)
        income_q = metrics["Operating income"].get(end)
        net_q = metrics["Net income"].get(end)
        start = next((q["start"] for q in (revenue_q, income_q, net_q) if q), "")
        derived = any(q and q["derived"] for q in (revenue_q, income_q, net_q))
        year_ago = verqel.same_quarter_last_year(sorted(metrics["Revenue"]), end) if revenue_q else None
        year_ago_q = metrics["Revenue"].get(year_ago) if year_ago else None
        rows.append({
            "Ticker": company["ticker"],
            "Company": company["name"],
            "CIK": company["cik10"],
            "Fiscal quarter": label(metrics, end) + (" (derived)" if derived else ""),
            "Period start": start,
            "Quarter end": end,
            "Revenue (USD)": value(metrics, "Revenue", end),
            "Operating income (USD)": value(metrics, "Operating income", end),
            "Operating margin (%)": margin(metrics, end),
            "Net income (USD)": value(metrics, "Net income", end),
            "Revenue growth YoY (%)": revenue_growth(metrics, end),
            "Revenue source": revenue_q["source"] if revenue_q else None,
            "Operating income source": income_q["source"] if income_q else None,
            "Net income source": net_q["source"] if net_q else None,
            "Notice": CSV_NOTICE,
            # for the charts only (hollow marker = derived Q4); not in the CSV
            "_margin_derived": bool((revenue_q and revenue_q["derived"]) or (income_q and income_q["derived"])),
            "_growth_derived": bool((revenue_q and revenue_q["derived"]) or (year_ago_q and year_ago_q["derived"])),
        })
    return rows


def summary_sentences(companies, data):
    """Plain-English facts, numbers only: no opinions, no advice, no predictions."""
    sentences = []
    averages = []          # (ticker, average margin, number of quarters)
    for company in companies:
        margins = data.loc[data["Ticker"] == company["ticker"], "Operating margin (%)"].dropna()
        if len(margins):
            averages.append((company["ticker"], margins.mean(), len(margins)))
        else:
            sentences.append(f"{company['ticker']} does not report operating income in its SEC data, "
                             "so it has no operating margin.")

    if len(averages) == 1:
        ticker, avg, n = averages[0]
        sentences.insert(0, f"{ticker}'s operating margin averaged {avg:.1f}% over {n} quarters.")
    elif len(averages) == 2:
        (a, a_avg, a_n), (b, b_avg, b_n) = averages
        tail = "" if a_n == b_n else f" (over {b_n} quarters)"
        sentences.insert(0, f"{a}'s operating margin averaged {a_avg:.1f}% over {a_n} quarters "
                            f"vs {b_avg:.1f}% for {b}{tail}.")
    elif len(averages) > 2:
        parts = [f"{t} {avg:.1f}%" + ("" if n == QUARTERS_TO_SHOW else f" ({n} quarters)")
                 for t, avg, n in averages]
        sentences.insert(0, f"Average operating margin over the last {QUARTERS_TO_SHOW} quarters: "
                            + ", ".join(parts) + ".")

    ranges = []
    for company in companies:
        margins = data.loc[data["Ticker"] == company["ticker"], "Operating margin (%)"].dropna()
        if len(margins) > 1:
            ranges.append(f"{company['ticker']} from {margins.min():.1f}% to {margins.max():.1f}%")
    if ranges:
        sentences.append("Quarterly operating margin ranged: " + "; ".join(ranges) + ".")

    latest_growth = []
    for company in companies:
        rows = data[(data["Ticker"] == company["ticker"]) & data["Revenue growth YoY (%)"].notna()]
        if len(rows):
            row = rows.iloc[-1]
            latest_growth.append(f"{company['ticker']} {row['Revenue growth YoY (%)']:+.1f}% "
                                 f"({row['Fiscal quarter'].replace(' (derived)', '')}, "
                                 f"ended {row['Quarter end']})")
    if latest_growth:
        sentences.append("Revenue growth in the latest quarter vs the same quarter a year earlier: "
                         + "; ".join(latest_growth) + ".")
    return sentences


def compare_chart(data, column, derived_column, title, subtitle, file_name):
    """One line per company, placed by calendar quarter, in each company's own colour."""
    points = pd.DataFrame({
        "series": data["Ticker"],
        "end": data["Quarter end"],
        "value": data[column],
        "derived": data[derived_column],
        "fiscal": data["Fiscal quarter"].str.replace(" (derived)", "", regex=False),
    }).dropna(subset=["value"])
    tickers = list(dict.fromkeys(data["Ticker"]))
    chart = charts.line_chart(points, title=title, subtitle=[subtitle, f"{charts.period_text(points['end'])} · by calendar quarter"],
                              colors=company_colors(tickers), mode=theme_mode())
    show_chart(chart, file_name, derived=bool(points["derived"].any()))


def render_compare():
    text = st.text_input("Type 2 to 4 tickers, separated by commas", value="NVDA, AMD",
                         help="For example: NVDA, AMD  or  KO, PEP")
    tickers = parse_tickers(text)
    bad = [t for t in tickers if not TICKER_PATTERN.fullmatch(t)]
    if bad:
        st.error("These do not look like tickers: " + ", ".join(bad))
        return
    if not 2 <= len(tickers) <= 4:
        st.info("Type 2 to 4 different tickers, for example: NVDA, AMD")
        return

    companies = []
    with st.spinner("Getting " + ", ".join(tickers) + " from the SEC…"):
        for ticker in tickers:
            try:
                company = load_company(ticker)
            except verqel.VerqelError as error:
                st.error(str(error))
                continue
            if not company["ends"]:
                st.error(f"{ticker}: no quarterly revenue or income was found in the SEC data.")
                continue
            companies.append(company)
    if len(companies) < 2:
        st.info("At least 2 companies with SEC data are needed to compare.")
        return

    # Notes about each company's data.
    for company in companies:
        show_release_warning(company)
        n = len(company["ends"])
        if n < QUARTERS_TO_SHOW:
            st.info(f"{company['ticker']}: only {n} quarters of data are available in the SEC data.")
        if not company["metrics"]["Operating income"]:
            st.warning(f"{company['ticker']} does not report operating income in its SEC data "
                       "(common for banks), so it has no operating margin line.")

    data = pd.DataFrame([row for company in companies for row in compare_rows(company)])
    data["Quarter end date"] = pd.to_datetime(data["Quarter end"])
    names = ", ".join(f"{c['ticker']} = {c['name']}" for c in companies)
    st.caption(names)

    # --- Summary ---------------------------------------------------------------
    st.subheader("Summary")
    for sentence in summary_sentences(companies, data):
        st.markdown("- " + sentence)

    # --- Charts (aligned by calendar quarter) -------------------------------------
    st.subheader("Charts")
    names = "-".join(c["ticker"] for c in companies)
    margins = data.dropna(subset=["Operating margin (%)"])
    if len(margins):
        n = margins.groupby("Ticker").size().max()
        compare_chart(margins, "Operating margin (%)", "_margin_derived",
                      f"Operating margin, last {n} quarters (%)", "Operating income ÷ revenue",
                      f"verqel_{names}_operating_margin.png")
    else:
        st.info("None of these companies report operating income.")

    growth = data.dropna(subset=["Revenue growth YoY (%)"])
    if len(growth):
        n = growth.groupby("Ticker").size().max()
        compare_chart(growth, "Revenue growth YoY (%)", "_growth_derived",
                      f"Revenue growth YoY, last {n} quarters (%)",
                      "Each quarter vs the same quarter a year earlier",
                      f"verqel_{names}_revenue_growth.png")
    else:
        st.info("Not enough revenue history to calculate growth.")
    st.caption("Each point sits on the calendar quarter whose end is closest to the date the company's "
               "quarter ended (the SEC's rule for calendar quarters), so companies with different fiscal "
               "years line up. Hover a point for the exact date and fiscal quarter; all figures are in the "
               "table below.")

    # --- Table with a source link per figure -----------------------------------
    st.subheader("All quarters")
    first = lambda source: source.split(" minus ")[0] if source else None
    second = lambda source: source.split(" minus ")[1] if source and " minus " in source else None
    table = pd.DataFrame({
        "Ticker": data["Ticker"],
        "Fiscal quarter": data["Fiscal quarter"],
        "Quarter end": data["Quarter end"],
        "Revenue ($M)": data["Revenue (USD)"] / 1e6,
        "Revenue source": data["Revenue source"].map(first),
        "Operating income ($M)": data["Operating income (USD)"] / 1e6,
        "Operating income source": data["Operating income source"].map(first),
        "Operating margin (%)": data["Operating margin (%)"],
        "Net income ($M)": data["Net income (USD)"] / 1e6,
        "Net income source": data["Net income source"].map(first),
        "Derived Q4: minus 9-month 10-Q": data["Revenue source"].map(second),
    })
    # Keep the companies in the order you typed them, newest quarter first.
    typed_order = {c["ticker"]: i for i, c in enumerate(companies)}
    table["order"] = table["Ticker"].map(typed_order)
    table = table.sort_values(["order", "Quarter end"], ascending=[True, False]).drop(columns="order")
    link = lambda: st.column_config.LinkColumn(display_text="SEC ↗")
    st.dataframe(
        table, hide_index=True, width="stretch",
        column_config={
            "Revenue ($M)": st.column_config.NumberColumn(format="localized"),
            "Operating income ($M)": st.column_config.NumberColumn(format="localized"),
            "Net income ($M)": st.column_config.NumberColumn(format="localized"),
            "Operating margin (%)": st.column_config.NumberColumn(format="%.1f%%"),
            "Revenue source": link(),
            "Operating income source": link(),
            "Net income source": link(),
            "Derived Q4: minus 9-month 10-Q": link(),
        },
    )
    st.caption("None = not reported. Operating margin = operating income ÷ revenue. "
               "A derived Q4 is the full year (10-K, linked) minus the first nine months "
               "(Q3 10-Q, last column).")

    # --- CSV download -------------------------------------------------------------
    csv = data.drop(columns=["Quarter end date", "_margin_derived", "_growth_derived"]).to_csv(index=False).encode("utf-8")
    st.download_button("Download CSV", data=csv, mime="text/csv",
                       file_name="verqel_compare_" + "_".join(c["ticker"] for c in companies) + ".csv",
                       help="All compared data in full US dollars, with the full source of every figure.")


# ---------------------------------------------------------------------------
# 6. Market scanner view (SEC Frames API: one figure for all companies at once)
# ---------------------------------------------------------------------------

@st.cache_data(ttl=FRAME_CACHE_SECONDS, show_spinner=False)
def coverage(period):
    """How many companies reported revenue for a calendar quarter (kept for 24 hours)."""
    return verqel.frame_coverage(sec_frame, period)


def link_part(source, index):
    """A derived Q4's source is "10-K link minus 10-Q link": index 0 = the 10-K, 1 = the 10-Q.
    A reported figure has one link (index 0); index 1 is then None."""
    if not source:
        return None
    parts = source.split(" minus ")
    return parts[index] if index < len(parts) else None


@st.cache_data(ttl=FRAME_CACHE_SECONDS, show_spinner=False)
def frame_rows(period):
    """One row per company in the SEC frames for `period` (kept for 24 hours)."""
    return verqel.scan_frames(period, sec_frame, sec_json(verqel.TICKERS_URL))


@st.cache_data(ttl=FRAME_CACHE_SECONDS, show_spinner=False)
def completed_rows(period):
    """Large companies missing from the frames, read from their own filings
    (derived Q4), plus the ones that are still missing. Kept for 24 hours."""
    return verqel.complete_scan(period, frame_rows(period), sec_frame, sec_json(verqel.TICKERS_URL),
                                verqel.fetch_concept, verqel.fetch_submissions)


def scan_table(rows):
    """The scan rows as a table (full US dollars), with every source."""
    return pd.DataFrame([{
        "Company": r["company"],
        "Ticker": r["ticker"],
        "CIK": r["cik"],
        "Period start": r["start"],
        "Quarter end": r["end"],
        "Basis": "Derived Q4" if r["derived"] else "Reported",
        "Revenue (USD)": r["revenue"],
        "Revenue growth YoY (%)": r["revenue_growth_pct"],
        "Operating margin (%)": r["operating_margin_pct"],
        "Operating income (USD)": r["operating_income"],
        "Net income (USD)": r["net_income"],
        "Year-earlier revenue (USD)": r["prior_revenue"],
        "Year-earlier quarter end": r["prior_end"],
        "Revenue tag": r["revenue_tag"],
        "Year-earlier revenue tag": r["prior_revenue_tag"],
        "Revenue source": r["revenue_source"],
        "Year-earlier revenue source": r["prior_revenue_source"],
        "Operating income source": r["operating_income_source"],
        "Net income source": r["net_income_source"],
        "SEC filings": r["filings_link"],
        "Notice": CSV_NOTICE,
    } for r in rows])


def whole_millions(amounts):
    """Full US dollars -> whole millions (12,874,176,000 -> 12874), keeping 'not reported' empty."""
    return (amounts / 1e6).round().astype("Int64")


def missing_list(missing):
    """'NVDA ([8-K filed 2026-11-17](link)), …' for the large companies still missing."""
    parts = []
    for m in missing:
        what = f"{m['filing_form']} filed {m['filing_date']}" if m["filing_form"] else "no report yet"
        parts.append(f"**{m['ticker']}** ([{what}]({m['link']}))")
    return ", ".join(parts)


def render_scanner():
    periods = verqel.ended_calendar_quarters(date.today(), 8)
    with st.spinner("Checking which recent quarters have good coverage…"):
        default = verqel.well_covered_period(periods[:5], coverage)
    period = st.selectbox("Calendar quarter", periods, index=periods.index(default),
                          format_func=verqel.period_label,
                          help="Default: the newest quarter with good coverage.")
    st.caption("Calendar quarters (CY) are SEC frames: for each company, the reported quarter closest to "
               "the calendar quarter, which can differ from its fiscal quarter (see Quarter end). Revenue "
               "is read from every standard revenue tag a company uses. Large companies (revenue over $10B "
               "last year) missing from a frame are read from their own filings: a fiscal Q4 that is only in "
               "a 10-K is derived as full year minus nine months (Basis: Derived Q4).")

    columns = st.columns(4)
    min_revenue = columns[0].number_input("Minimum revenue ($ billions)", min_value=0.0, value=1.0, step=0.5)
    min_margin = columns[1].number_input("Minimum operating margin (%)", value=None, placeholder="no limit")
    max_margin = columns[2].number_input("Maximum operating margin (%)", value=None, placeholder="no limit")
    min_growth = columns[3].number_input("Minimum revenue growth (%)", value=None, placeholder="no limit")
    sort_columns = ["Revenue ($M)", "Revenue growth YoY (%)", "Operating margin (%)", "Operating income ($M)",
                    "Net income ($M)", "Company", "Ticker"]
    columns = st.columns(2)
    sort_by = columns[0].selectbox("Sort by", sort_columns)
    descending = columns[1].radio("Order", ["Descending", "Ascending"], horizontal=True) == "Descending"

    try:
        with st.spinner(f"Getting {period} for all SEC filers (one request per figure)…"):
            rows = frame_rows(period)
        with st.spinner("Reading the filings of large companies that are not in the SEC frame "
                        "(about 30–60 seconds the first time, then kept for 24 hours)…"):
            extra, missing = completed_rows(period)
    except (urllib.error.URLError, OSError) as error:
        st.error(f"Could not reach the SEC ({error}). Try again in a minute.")
        return
    data = scan_table(rows + extra)
    if data.empty:
        st.info(f"The SEC has no quarterly revenue data for {period} yet.")
        return

    matched = data[data["Revenue (USD)"] >= min_revenue * 1e9]
    if min_margin is not None:
        matched = matched[matched["Operating margin (%)"] >= min_margin]
    if max_margin is not None:
        matched = matched[matched["Operating margin (%)"] <= max_margin]
    if min_growth is not None:
        matched = matched[matched["Revenue growth YoY (%)"] >= min_growth]

    # Most-read columns first (visible without scrolling), sources after.
    table = pd.DataFrame({
        "Company": matched["Company"],
        "Ticker": matched["Ticker"],
        "Quarter end": matched["Quarter end"],
        "Revenue ($M)": whole_millions(matched["Revenue (USD)"]),
        "Revenue growth YoY (%)": matched["Revenue growth YoY (%)"],
        "Operating margin (%)": matched["Operating margin (%)"],
        "Operating income ($M)": whole_millions(matched["Operating income (USD)"]),
        "Net income ($M)": whole_millions(matched["Net income (USD)"]),
        "Basis": matched["Basis"],
        "Revenue source": matched["Revenue source"].map(lambda s: link_part(s, 0)),
        "Q4 derived: minus 9 months": matched["Revenue source"].map(lambda s: link_part(s, 1)),
        "Year-earlier revenue source": matched["Year-earlier revenue source"].map(lambda s: link_part(s, 0)),
        "Operating income source": matched["Operating income source"].map(lambda s: link_part(s, 0)),
        "Net income source": matched["Net income source"].map(lambda s: link_part(s, 0)),
        "CIK": matched["CIK"],
        "SEC filings": matched["SEC filings"],
    })
    if sort_by in ("Company", "Ticker"):
        order = table[sort_by].str.upper().sort_values(ascending=not descending, na_position="last").index
    else:
        order = table[sort_by].sort_values(ascending=not descending, na_position="last").index
    table = table.loc[order]
    matched = matched.loc[order]

    derived_count = int((data["Basis"] == "Derived Q4").sum())
    st.markdown(f"Scanned **{len(data):,}** companies that reported revenue in US dollars for "
                f"{period} ({derived_count} of them with a derived Q4); **{len(matched):,}** matched your "
                f"filters. Showing {min(SCANNER_TOP, len(matched))}, sorted by {sort_by} "
                f"({'descending' if descending else 'ascending'}).")
    if not matched.empty:
        link = lambda text: st.column_config.LinkColumn(display_text=text)
        # "accounting" = thousands separated by commas on every computer, negatives in (brackets);
        # step=1 = no decimals.
        money = st.column_config.NumberColumn(format="accounting", step=1,
                                              help="US$ millions, whole millions; (1,234) = minus 1,234")
        st.dataframe(
            table.head(SCANNER_TOP), hide_index=True, width="stretch",
            column_config={
                "Revenue ($M)": money,
                "Operating income ($M)": money,
                "Net income ($M)": money,
                "Operating margin (%)": st.column_config.NumberColumn(format="%.1f%%"),
                "Revenue growth YoY (%)": st.column_config.NumberColumn(format="%.1f%%"),
                "Basis": st.column_config.TextColumn(
                    help="Derived Q4 = full year (10-K) minus the first nine months (Q3 10-Q), "
                         "because the company does not report Q4 on its own."),
                "Revenue source": link("SEC ↗"),
                "Q4 derived: minus 9 months": link("10-Q ↗"),
                "Operating income source": link("SEC ↗"),
                "Net income source": link("SEC ↗"),
                "Year-earlier revenue source": link("SEC ↗"),
                "SEC filings": link("Filings ↗"),
            },
        )
        st.caption("Money columns are US$ millions; (1,234) is a negative number. None = not reported for this quarter. Operating margin = "
                   "operating income ÷ revenue. Revenue growth compares with the same calendar quarter one "
                   "year earlier, with the same revenue tag when the company used it then (the CSV shows "
                   "both tags). For a derived Q4, the source links are the 10-K (full year) and the Q3 10-Q "
                   "(nine months). A parent company and its subsidiary can both appear when both file with "
                   "the SEC. Answers are kept for 24 hours.")
        csv = matched.to_csv(index=False).encode("utf-8")
        st.download_button(f"Download CSV ({len(matched):,} companies that matched your filters)", data=csv,
                           file_name=f"verqel_scanner_{period}.csv", mime="text/csv")

    if missing:
        st.markdown(f"**Not yet in structured SEC data** ({len(missing)} large companies, revenue over $10B "
                    f"last year, largest first): " + missing_list(missing))
        st.caption("These companies have no figures for this calendar quarter in the SEC's structured data "
                   "yet. An 8-K is the earnings release (Item 2.02), filed before the 10-Q or 10-K; a 10-Q "
                   "or 10-K listed here is filed, but the SEC's structured data does not include it yet. "
                   "\"No report yet\" links to the company's EDGAR page.")


# ---------------------------------------------------------------------------
# 7. The page
# ---------------------------------------------------------------------------

st.title("VERQEL research")
st.caption(verqel.DISCLAIMER)

email = contact_email()
if "@" not in email:
    st.error("The SEC asks for a contact email. Add VERQEL_CONTACT_EMAIL to this app's secrets.")
    st.stop()
verqel.CONTACT_EMAIL = email
verqel.USER_AGENT = f"VERQEL Mohamed Ifri {email}"

mode = st.radio("View", ["Single company", "Compare companies", "Market scanner"], horizontal=True)
if mode == "Single company":
    render_single()
elif mode == "Compare companies":
    render_compare()
else:
    render_scanner()

st.divider()
st.caption("Data: SEC EDGAR (data.sec.gov), official company filings. "
           "SEC answers are kept for 1 hour, and requests stay under 10 per second.")
st.caption(verqel.ACCURACY_NOTE + " " + verqel.DISCLAIMER)
