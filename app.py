"""
VERQEL research app (Streamlit).

Two views:
  - Single company: type any US ticker and see 8 quarters of official SEC
    data, the latest quarter against the same quarter one year earlier, the
    newest filings, and a source link for every number.
  - Compare companies: type 2 to 4 tickers and compare operating margin and
    revenue growth over the last 8 quarters, with a table, a plain-English
    summary (numbers only) and a CSV download.

Run it on your Mac:
    .venv/bin/streamlit run app.py

The SEC asks for a contact email. The app reads it from Streamlit secrets
(VERQEL_CONTACT_EMAIL). On your own Mac it can also come from the
environment variable with the same name. It is never written in the code.

VERQEL shows public financial data for research and education.
It is not investment advice.
"""

import os
import re
import urllib.error

import altair as alt          # chart library that comes with Streamlit
import pandas as pd
import streamlit as st

import verqel

QUARTERS_TO_SHOW = 8
CACHE_SECONDS = 60 * 60          # keep SEC answers for 1 hour
EDGAR_COMPANY_URL = "https://www.sec.gov/edgar/browse/?CIK={cik}"
TICKER_PATTERN = re.compile(r"[A-Z0-9.\-]{1,10}")
CSV_NOTICE = "Data: SEC EDGAR (data.sec.gov). " + verqel.DISCLAIMER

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


# ---------------------------------------------------------------------------
# 3. Turning SEC facts into quarters
# ---------------------------------------------------------------------------

def links_of(quarter):
    """A quarter's source as a list: one filing, or two for a derived Q4."""
    return quarter["source"].split(" minus ") if quarter else []


def growth_pct(new, old):
    if new is None or old in (None, 0):
        return None
    return (new - old) / abs(old) * 100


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
        "ticker": ticker, "cik": cik, "cik10": cik10, "name": name,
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

    chart = pd.DataFrame(
        {
            "Revenue": [millions(value(metrics, "Revenue", e)) for e in ends],
            "Operating income": [millions(value(metrics, "Operating income", e)) for e in ends],
            "Net income": [millions(value(metrics, "Net income", e)) for e in ends],
        },
        index=pd.to_datetime(ends),
    )
    chart = chart.dropna(axis=1, how="all")              # drop lines with no data (e.g. banks)
    st.line_chart(chart, x_label="Quarter end", y_label="USD millions")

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


def compare_chart(points, column, y_title, tickers):
    """One line per company. The x-axis is the real date each quarter ended,
    so companies with different fiscal years line up by calendar time."""
    chart = alt.Chart(points).mark_line(point=True).encode(
        x=alt.X("Quarter end date:T", title="Quarter end date"),
        y=alt.Y(f"{column}:Q", title=y_title),
        color=alt.Color("Ticker:N", sort=tickers, scale=alt.Scale(scheme="tableau10")),
        tooltip=[
            alt.Tooltip("Ticker:N"),
            alt.Tooltip("Fiscal quarter:N"),
            alt.Tooltip("Quarter end date:T", format="%Y-%m-%d"),
            alt.Tooltip(f"{column}:Q", format=".1f"),
        ],
    )
    st.altair_chart(chart)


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

    # --- Charts (aligned by the real quarter end date) --------------------------
    st.subheader("Operating margin (%)")
    chart_data = data.round({"Operating margin (%)": 1, "Revenue growth YoY (%)": 1})
    margins = chart_data.dropna(subset=["Operating margin (%)"])
    tickers_typed = [c["ticker"] for c in companies]
    if len(margins):
        compare_chart(margins, "Operating margin (%)", "Operating margin (%)", tickers_typed)
    else:
        st.info("None of these companies report operating income.")

    st.subheader("Revenue growth vs the same quarter a year earlier (%)")
    growth = chart_data.dropna(subset=["Revenue growth YoY (%)"])
    if len(growth):
        compare_chart(growth, "Revenue growth YoY (%)", "Revenue growth (%)", tickers_typed)
    else:
        st.info("Not enough revenue history to calculate growth.")
    st.caption("Each point sits on the date the company's quarter actually ended, so companies with "
               "different fiscal years line up by calendar time. Fiscal labels are in the table.")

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
    csv = data.drop(columns=["Quarter end date"]).to_csv(index=False).encode("utf-8")
    st.download_button("Download CSV", data=csv, mime="text/csv",
                       file_name="verqel_compare_" + "_".join(c["ticker"] for c in companies) + ".csv",
                       help="All compared data in full US dollars, with the full source of every figure.")


# ---------------------------------------------------------------------------
# 6. The page
# ---------------------------------------------------------------------------

st.title("VERQEL research")
st.caption(verqel.DISCLAIMER)

email = contact_email()
if "@" not in email:
    st.error("The SEC asks for a contact email. Add VERQEL_CONTACT_EMAIL to this app's secrets.")
    st.stop()
verqel.CONTACT_EMAIL = email
verqel.USER_AGENT = f"VERQEL Mohamed Ifri {email}"

mode = st.radio("View", ["Single company", "Compare companies"], horizontal=True)
if mode == "Single company":
    render_single()
else:
    render_compare()

st.divider()
st.caption("Data: SEC EDGAR (data.sec.gov), official company filings. "
           "SEC answers are kept for 1 hour, and requests stay under 10 per second.")
st.caption(verqel.DISCLAIMER)
