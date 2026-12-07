# NSE Breadth Gauge

A static market-breadth website for Indian stocks, rebuilt after every NSE close.

Sections: index ticker (Nifty 50, Midcap 100, Smallcap 100, India VIX), market read with a
6M / 1Y / 3Y / 5Y chart, fresh highs against fresh lows (1M, 3M, 6M, 52W, 4% movers,
25% and 50% in 20 sessions), the last 125 sessions, monthly thrust, industries at fresh
highs, broad momentum with industry ranking, 52-week highs, RS ratings (1-99),
day-by-day table and a position sizer. Lists export to CSV and TradingView watchlists
(plain or grouped by industry).

- `build.py` downloads NSE's full equity list, about 7 years of adjusted daily prices from
  Yahoo Finance, Yahoo industries (cached in `industries.csv`) and NSE's daily index file,
  then writes `site/data/breadth.json` and `site/data/stocks.json`.
- `site/index.html` is the whole website (no build step).
- `.github/workflows/update.yml` rebuilds the data every weekday at 16:30 IST, and whenever
  the code changes, and publishes to GitHub Pages.

## Run locally (Windows)

```powershell
cd C:\Users\kdhan\breadth-dashboard
.\venv\Scripts\python build.py                 # refresh data (a few minutes)
.\venv\Scripts\python -m http.server 8765 -d site
# open http://localhost:8765
```

Always `git pull` before you push: the daily job commits new data.

## Tuning (all in build.py)

- `BREADTH_MIN_CR`, `LIST_MIN_CR`: turnover cut-offs that decide how many stocks are counted.
- `market_read()`: the Strong / Improving / Neutral / Deteriorating / Weak rule.
- `rs_rating()`: the RS formula.
- `LOOKBACKS`, `THRESHOLDS`: presets offered by the momentum scanner.

Market information, not investment advice.
