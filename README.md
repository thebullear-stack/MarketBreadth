# NSE Breadth Gauge

A static market-breadth website for Indian stocks: % of stocks above their 50-day average,
new highs/lows (1M, 6M, 52W), 20-session thrust, industry strength, a momentum scanner,
52-week-high list, RS ratings (1-99), session log and a position sizer.

- `build.py` downloads the Nifty Total Market constituent list from NSE and ~3 years of
  adjusted daily prices from Yahoo Finance, then writes `site/data/breadth.json` and `site/data/stocks.json`.
- `site/index.html` is the whole website (no build step). It reads those two JSON files.
- `.github/workflows/update.yml` rebuilds the data every weekday at 16:30 IST and publishes to GitHub Pages.

## Run locally (Windows)

```powershell
cd C:\Users\kdhan\breadth-dashboard
.\venv\Scripts\python build.py                 # refresh data (about 1 minute)
.\venv\Scripts\python -m http.server 8765 -d site
# open http://localhost:8765
```

## Put it online free (GitHub Pages)

1. Create an empty GitHub repository and push this folder to it.
2. In the repo: Settings > Pages > Source: **GitHub Actions**.
3. Actions tab > "Update breadth data" > **Run workflow** once. After that it runs itself every weekday.
4. Your site is at `https://<your-username>.github.io/<repo-name>/` (a custom domain can be set in Settings > Pages).

## Tuning

- Market read rule: `market_read()` in `build.py`.
- Universe: `NSE_LISTS` in `build.py` (any NSE index CSV with Company Name / Industry / Symbol / Series columns works).
- RS formula: `rs_rating()` in `build.py`.

Market information, not investment advice.
