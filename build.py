"""Build market-breadth data for NSE stocks and write JSON files for the static site.

Universe : Nifty Total Market index constituents (about 750 stocks, with NSE industry labels).
Prices   : Yahoo Finance daily bars, split/bonus adjusted.
Output   : site/data/breadth.json  (one row per session)
           site/data/stocks.json   (one row per stock, latest session)

Run:  python build.py
"""
from __future__ import annotations

import io
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests
import yfinance as yf

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "site" / "data"
CACHE = ROOT / "cache"

NSE_LISTS = [
    "https://nsearchives.nseindia.com/content/indices/ind_niftytotalmarket_list.csv",
]
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/120 Safari/537.36"}

HISTORY = "3y"          # enough for 252-day lookbacks across a 1-year chart
SHOW_DAYS = 260         # sessions written to breadth.json
BATCH = 100             # tickers per Yahoo request
LOOKBACKS = [5, 10, 20, 40, 60, 120, 250]   # return windows offered by the momentum scanner


# --------------------------------------------------------------------------- data

def get_universe() -> pd.DataFrame:
    frames = []
    for url in NSE_LISTS:
        for attempt in range(4):
            try:
                r = requests.get(url, headers=HEADERS, timeout=30)
                r.raise_for_status()
                frames.append(pd.read_csv(io.StringIO(r.text)))
                break
            except Exception as e:  # NSE occasionally throttles
                print(f"  retry {attempt + 1} for {url}: {e}")
                time.sleep(3 * (attempt + 1))
        else:
            raise SystemExit(f"Could not download {url}")
    u = pd.concat(frames).drop_duplicates("Symbol")
    u = u[(u["Series"] == "EQ") & ~u["Symbol"].str.startswith("DUMMY")].rename(columns={"Company Name": "name", "Industry": "industry",
                                               "Symbol": "symbol"})
    return u[["symbol", "name", "industry"]].reset_index(drop=True)


def get_prices(symbols: list[str]) -> dict[str, pd.DataFrame]:
    """Return {'close','high','low','volume'} wide frames indexed by date, columns = NSE symbol."""
    parts: dict[str, list[pd.DataFrame]] = {k: [] for k in ("Close", "High", "Low", "Volume")}
    tickers = [s + ".NS" for s in symbols]
    for i in range(0, len(tickers), BATCH):
        chunk = tickers[i:i + BATCH]
        for attempt in range(3):
            try:
                df = yf.download(chunk, period=HISTORY, interval="1d", auto_adjust=True,
                                 progress=False, threads=True, group_by="column")
                break
            except Exception as e:
                print(f"  retry {attempt + 1} batch {i // BATCH}: {e}")
                time.sleep(5)
        else:
            continue
        for k in parts:
            parts[k].append(df[k])
        print(f"  prices {min(i + BATCH, len(tickers))}/{len(tickers)}")
    out = {}
    for k, frames in parts.items():
        w = pd.concat(frames, axis=1)
        w.columns = [c.removesuffix(".NS") for c in w.columns]
        w.index = pd.to_datetime(w.index).tz_localize(None).normalize()
        out[k.lower()] = w.sort_index()
    # drop sessions where almost nothing traded (holidays that Yahoo sometimes emits)
    valid = out["close"].notna().mean(axis=1) > 0.5
    return {k: v.loc[valid] for k, v in out.items()}


# --------------------------------------------------------------------------- metrics

def market_read(pct50: float, net1m: int, thrust: int) -> str:
    """Plain rule, kept simple so you can tune it.
    Strong : most stocks above their 50-day average and more 1-month highs than lows.
    Weak   : most stocks below their 50-day average and more 1-month lows than highs.
    """
    if pct50 >= 60 and net1m > 0:
        return "Strong"
    if pct50 <= 40 and net1m < 0:
        return "Weak"
    if pct50 >= 50 and net1m >= 0:
        return "Improving" if thrust >= 0 else "Neutral"
    if pct50 < 50 and net1m <= 0:
        return "Deteriorating" if thrust <= 0 else "Neutral"
    return "Neutral"


def build_breadth(p: dict[str, pd.DataFrame]) -> pd.DataFrame:
    c, h, l = p["close"], p["high"], p["low"]
    alive = c.notna()
    sma50 = c.rolling(50, min_periods=50).mean()
    has50 = sma50.notna()

    def new_high(n):  # today's high is the highest high of the last n sessions (incl. today)
        hh = h.rolling(n, min_periods=n).max()
        return ((h >= hh) & hh.notna()).sum(axis=1)

    def new_low(n):
        ll = l.rolling(n, min_periods=n).min()
        return ((l <= ll) & ll.notna()).sum(axis=1)

    r20 = c / c.shift(20) - 1
    b = pd.DataFrame({
        "stocks": alive.sum(axis=1),
        "above50": (c > sma50).sum(axis=1),
        "with50": has50.sum(axis=1),
        "nh1m": new_high(21), "nl1m": new_low(21),
        "nh6m": new_high(126), "nl6m": new_low(126),
        "nh52": new_high(252), "nl52": new_low(252),
        "up25": (r20 >= 0.25).sum(axis=1),
        "dn25": (r20 <= -0.25).sum(axis=1),
        "adv": (c > c.shift(1)).sum(axis=1),
        "dec": (c < c.shift(1)).sum(axis=1),
    })
    b["pct50"] = (100 * b["above50"] / b["with50"].replace(0, np.nan)).round(1)
    b["thrust"] = b["up25"] - b["dn25"]
    # equal-weight index of the universe, rebased to 100, for the chart
    ret = c.pct_change(fill_method=None).clip(-0.5, 0.5).mean(axis=1).fillna(0)
    b["ew"] = (100 * (1 + ret).cumprod()).round(2)
    b = b.iloc[-SHOW_DAYS:].copy()
    b["ew"] = (100 * b["ew"] / b["ew"].iloc[0]).round(2)
    b["read"] = [market_read(r.pct50, r.nh1m - r.nl1m, r.thrust) for r in b.itertuples()]
    return b


def rs_rating(c: pd.DataFrame) -> pd.Series:
    """IBD-style relative strength: 12-month return with the latest quarter counted double,
    ranked 1-99 across the universe."""
    last = c.ffill().iloc[-1]

    def ret(n):
        return last / c.ffill().iloc[-n - 1] - 1 if len(c) > n else pd.Series(np.nan, index=c.columns)

    score = 0.4 * ret(63) + 0.2 * ret(126) + 0.2 * ret(189) + 0.2 * ret(252)
    pct = score.rank(pct=True)
    return (pct * 98 + 1).round().where(score.notna())


def build_stocks(p: dict[str, pd.DataFrame], uni: pd.DataFrame) -> pd.DataFrame:
    c = p["close"].ffill()
    h, l, v = p["high"], p["low"], p["volume"]
    last = c.iloc[-1]
    s = pd.DataFrame(index=c.columns)
    s["close"] = last.round(2)
    s["chg"] = (100 * (last / c.iloc[-2] - 1)).round(2)
    for n in LOOKBACKS:
        s[f"r{n}"] = (100 * (last / c.iloc[-n - 1] - 1)).round(1) if len(c) > n else np.nan
    sma50 = c.rolling(50).mean().iloc[-1]
    sma200 = c.rolling(200).mean().iloc[-1]
    s["above50"] = last > sma50
    s["above200"] = last > sma200
    hi52 = h.iloc[-252:].max()
    lo52 = l.iloc[-252:].min()
    s["hi52"] = hi52.round(2)
    s["offHigh"] = (100 * (1 - last / hi52)).round(2)          # % below 52-week high
    s["offLow"] = (100 * (last / lo52 - 1)).round(1)            # % above 52-week low
    s["at3m"] = h.iloc[-1] >= h.iloc[-63:].max()
    s["at1m"] = h.iloc[-1] >= h.iloc[-21:].max()
    s["turnoverCr"] = ((c * v).iloc[-20:].mean() / 1e7).round(1)   # avg daily value, Rs crore
    s["rs"] = rs_rating(p["close"])
    s = s.join(uni.set_index("symbol"), how="inner")
    s = s[s["close"].notna()]
    s.index.name = "symbol"
    return s.reset_index()


def build_industries(st: pd.DataFrame) -> pd.DataFrame:
    g = st.groupby("industry")
    ind = pd.DataFrame({
        "stocks": g.size(),
        "at3m": g["at3m"].sum(),
        "at1m": g["at1m"].sum(),
        "above50": g["above50"].sum(),
        "medR20": g["r20"].median().round(1),
        "medRs": g["rs"].median().round(0),
    })
    ind["pct3m"] = (100 * ind["at3m"] / ind["stocks"]).round(1)
    ind["pct1m"] = (100 * ind["at1m"] / ind["stocks"]).round(1)
    ind["pct50"] = (100 * ind["above50"] / ind["stocks"]).round(1)
    return ind.sort_values(["pct3m", "pct1m"], ascending=False).reset_index()


# --------------------------------------------------------------------------- output

def to_records(df: pd.DataFrame) -> list[dict]:
    df = df.replace({np.nan: None})
    recs = df.to_dict(orient="records")
    for r in recs:
        for k, val in r.items():
            if isinstance(val, (np.bool_,)):
                r[k] = bool(val)
            elif isinstance(val, np.integer):
                r[k] = int(val)
            elif isinstance(val, np.floating):
                r[k] = None if np.isnan(val) else float(val)
    return recs


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    print("Universe...")
    uni = get_universe()
    print(f"  {len(uni)} stocks")
    print("Prices...")
    p = get_prices(uni["symbol"].tolist())
    print(f"  {p['close'].shape[1]} stocks x {p['close'].shape[0]} sessions, "
          f"last {p['close'].index[-1].date()}")

    breadth = build_breadth(p)
    stocks = build_stocks(p, uni)
    inds = build_industries(stocks)

    breadth_out = breadth.reset_index().rename(columns={"index": "date", "Date": "date"})
    breadth_out["date"] = breadth_out["date"].dt.strftime("%Y-%m-%d")
    meta = {
        "asOf": breadth_out["date"].iloc[-1],
        "built": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "universe": "Nifty Total Market constituents (NSE, EQ series)",
        "stocks": int(len(stocks)),
        "lookbacks": LOOKBACKS,
    }
    (OUT / "breadth.json").write_text(json.dumps(
        {"meta": meta, "days": to_records(breadth_out)}, separators=(",", ":")))
    (OUT / "stocks.json").write_text(json.dumps(
        {"meta": meta, "stocks": to_records(stocks), "industries": to_records(inds)},
        separators=(",", ":")))
    last = breadth_out.iloc[-1]
    print(f"Done. {meta['asOf']}: {last['read']}, {last['pct50']}% above 50-day, "
          f"1M highs {last['nh1m']} / lows {last['nl1m']}, thrust {last['thrust']}")


if __name__ == "__main__":
    sys.exit(main())
