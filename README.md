# verqel
VERQEL — equity research software. Every figure is checked against its official source.

**Live site:** https://mohamedifri.github.io/verqel

## How to run

VERQEL's data engine, `verqel.py`, gets quarterly revenue and operating income from the SEC's free official API ([data.sec.gov companyfacts](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)). It compares the latest quarter with the same quarter one year earlier.

1. Check that Python 3 is installed (on a Mac, install Apple's Command Line Tools with `xcode-select --install` if it is not):
   ```bash
   python3 --version
   ```
2. The SEC asks every program to send a contact email. Set yours once (it is read from your computer, never stored in the code):
   ```bash
   echo 'export VERQEL_CONTACT_EMAIL="you@example.com"' >> ~/.zshrc
   source ~/.zshrc
   ```
3. Run it with one or more stock tickers:
   ```bash
   python3 verqel.py NVDA
   python3 verqel.py NVDA AAPL MSFT
   ```
4. Read the summary in the terminal. The figures are also saved to `data/results.csv` with the ticker, metric, period, fiscal label, currency, value and a link to the SEC filing they came from.

Companies usually announce results first in an 8-K earnings release (Item 2.02), and file the 10-Q or 10-K, which feeds the SEC's structured data, days or weeks later. If a company has an earnings 8-K newer than its latest 10-Q/10-K, VERQEL prints a warning with a link to that 8-K.

### Research app (Streamlit)

`app.py` is a private research app: type any US ticker to see 8 quarters of SEC data (revenue, operating income, operating margin, net income, diluted EPS), the latest quarter against the same quarter a year earlier, and the latest filings, with a source link for every number. To run it on your own computer:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/streamlit run app.py
```

It reads the contact email from Streamlit secrets (`VERQEL_CONTACT_EMAIL`) or, on your own computer, from the environment variable above. SEC answers are cached for 1 hour.

### Public research feed (updated every night)

The live site reads three files in `data/`, built by `build_site_data.py`:

- `companies.json`: latest quarter vs the same quarter one year earlier for every ticker in `tickers.txt` (edit that file to change the list).
- `what_changed.json`: 10-Qs, 10-Ks and 8-K earnings releases (Item 2.02) filed by those companies in the last 14 days.
- `market_scan.json`: the 25 highest year-over-year revenue growth figures among companies with revenue over $10B, for the latest well-covered calendar quarter (SEC Frames API).
  Revenue is read from every standard revenue tag a company uses. Large companies (revenue over $10B last year) missing from the SEC frame are read from their own filings: a fiscal Q4 that is only in a 10-K is derived as full year minus nine months and marked "derived". Those still missing are listed as "not yet in structured SEC data", with a link to their latest 10-Q, 10-K or earnings release (8-K).

The GitHub Actions workflow `.github/workflows/nightly.yml` runs every night at 03:00 UTC (or with the **Run workflow** button on the **Actions** tab). It runs the tests first, builds the data with the repository secret `VERQEL_CONTACT_EMAIL`, and commits `data/` only if something changed. To run the same steps on your Mac:

```bash
python3 -m unittest discover -s tests -v
python3 build_site_data.py
```

No extra packages are needed for `verqel.py`: the script only uses Python's standard library. It waits at least 0.2 seconds between requests, so it stays under the SEC's limit of 10 requests per second.

VERQEL shows public financial data for research and education. It is not investment advice.
