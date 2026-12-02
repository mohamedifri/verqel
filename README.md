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

No extra packages are needed for `verqel.py`: the script only uses Python's standard library. It waits at least 0.2 seconds between requests, so it stays under the SEC's limit of 10 requests per second.

VERQEL shows public financial data for research and education. It is not investment advice.
