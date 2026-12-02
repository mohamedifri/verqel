"""
VERQEL research app (Streamlit).

Type any US company ticker and see 8 quarters of official SEC data:
revenue, operating income, operating margin, net income and diluted EPS,
the latest quarter against the same quarter one year earlier, the newest
filings, and a source link for every number.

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

import pandas as pd
import streamlit as st

import verqel

QUARTERS_TO_SHOW = 8
CACHE_SECONDS = 60 * 60          # keep SEC answers for 1 hour
EDGAR_COMPANY_URL = "https://www.sec.gov/edgar/browse/?CIK={cik}"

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
# 3. Turning SEC facts into an 8-quarter table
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


def millions(amount):
    return None if amount is None else amount / 1_000_000


# ---------------------------------------------------------------------------
# 4. The page
# ---------------------------------------------------------------------------

st.title("VERQEL research")
st.caption(verqel.DISCLAIMER)

email = contact_email()
if "@" not in email:
    st.error("The SEC asks for a contact email. Add VERQEL_CONTACT_EMAIL to this app's secrets.")
    st.stop()
verqel.CONTACT_EMAIL = email
verqel.USER_AGENT = f"VERQEL Mohamed Ifri {email}"

ticker = st.text_input("Type a US stock ticker", value="NVDA", max_chars=10,
                       help="For example NVDA, KO or JPM").strip().upper()
if not re.fullmatch(r"[A-Z0-9.\-]{1,10}", ticker):
    st.info("Type a ticker such as NVDA, KO or JPM.")
    st.stop()

try:
    with st.spinner(f"Getting {ticker} from the SEC…"):
        cik, name = verqel.find_company(ticker, sec_json(verqel.TICKERS_URL))
        cik10 = f"{cik:010d}"
        facts = sec_json(verqel.FACTS_URL.format(cik=cik10))
        submissions = sec_json(verqel.SUBMISSIONS_URL.format(cik=cik10))
except verqel.VerqelError as error:
    st.error(str(error))
    st.stop()
except urllib.error.HTTPError as error:
    if error.code == 404:
        st.error(f"The SEC has no structured financial data for {ticker}.")
    else:
        st.error(f"The SEC returned an error ({error.code} {error.reason}). Try again in a minute.")
    st.stop()
except (urllib.error.URLError, OSError) as error:
    st.error(f"Could not reach the SEC ({error}).")
    st.stop()

# --- Company ---------------------------------------------------------------
st.header(f"{name} ({ticker})")
st.markdown(f"SEC CIK **{cik10}** · [All SEC filings for this company ↗]"
            f"({EDGAR_COMPANY_URL.format(cik=cik10)})")

release = verqel.newer_earnings_release(cik, submissions)
if release:
    st.warning(f"Newer results announced on {release[0]} in an 8-K, not yet in the "
               f"structured SEC data. [Open the 8-K ↗]({release[1]})")

revenue_tag, metrics = collect_metrics(facts, cik)
all_ends = set(metrics["Revenue"]) | set(metrics["Operating income"]) | set(metrics["Net income"])
if not all_ends:
    st.error("No quarterly revenue or income was found in the SEC data for this company.")
    st.caption(verqel.DISCLAIMER)
    st.stop()
ends = sorted(all_ends)[-QUARTERS_TO_SHOW:]          # oldest -> newest

# --- Latest quarter vs the same quarter one year earlier ---------------------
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
                      show(growth_pct(value(metrics, "Revenue", latest), value(metrics, "Revenue", year_ago)), "%"))
    columns[1].metric("Operating margin change", show(margin_change, " pp"))
    columns[2].metric("Net income growth",
                      show(growth_pct(value(metrics, "Net income", latest), value(metrics, "Net income", year_ago)), "%"))
    columns[3].metric("Diluted EPS growth",
                      show(growth_pct(value(metrics, "EPS (diluted)", latest),
                                      value(metrics, "EPS (diluted)", year_ago)), "%"))
    st.caption("Growth % = (latest − year earlier) ÷ year earlier × 100. "
               "Margin change = latest operating margin − year-earlier operating margin, "
               "in percentage points (pp). n/a = not reported.")

# --- 8-quarter table and chart ---------------------------------------------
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
table = pd.DataFrame(rows)
st.dataframe(
    table, hide_index=True, width="stretch",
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
if revenue_tag:
    notes.append(f"Revenue tag used: {revenue_tag}.")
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

# --- Source for every number -------------------------------------------------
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

# --- Latest 10 filings ---------------------------------------------------------
st.subheader("Latest 10 filings")
recent = submissions["filings"]["recent"]
filings = pd.DataFrame({
    "Form": recent["form"][:10],
    "Filed": recent["filingDate"][:10],
    "Description": recent["primaryDocDescription"][:10],
    "Link": [verqel.filing_link(cik, accession) for accession in recent["accessionNumber"][:10]],
})
st.dataframe(filings, hide_index=True, width="stretch",
             column_config={"Link": st.column_config.LinkColumn(display_text="Open ↗")})

st.divider()
st.caption("Data: SEC EDGAR (data.sec.gov), official company filings. "
           "SEC answers are kept for 1 hour, and requests stay under 10 per second.")
st.caption(verqel.DISCLAIMER)
