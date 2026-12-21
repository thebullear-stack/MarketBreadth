"""Build market-breadth data for NSE stocks and write JSON files for the static site.

Universe : every EQ-series stock on NSE, kept if it trades enough (median daily turnover
           over the last 50 sessions). Two cut-offs: a tighter one for the breadth counts,
           a looser one for RS ratings and the stock lists.
Prices   : Yahoo Finance daily bars, split/bonus adjusted.
Industry : Yahoo's detailed industry (cached in industries.csv), falling back to NSE's sector.
Indices  : NSE's daily all-indices close file (Nifty 50, Midcap 100, Smallcap 100, India VIX).
Output   : site/data/breadth.json  (one row per session, about 5 years)
           site/data/stocks.json   (one row per stock, latest session)

Run:  python build.py
"""
from __future__ import annotations

import io
import zipfile
import json
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests
import yfinance as yf

import compass
import patterns

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "site" / "data"
UNIVERSE_CACHE = ROOT / "universe.csv"      # fallback if NSE refuses the download
INDUSTRY_CACHE = ROOT / "industries.csv"    # symbol -> Yahoo industry, filled in over time

NSE = "https://nsearchives.nseindia.com"
EQUITY_LIST = f"{NSE}/content/equities/EQUITY_L.csv"
SECTOR_LIST = f"{NSE}/content/indices/ind_niftytotalmarket_list.csv"
INDEX_CLOSE = f"{NSE}/content/indices/ind_close_all_{{d}}.csv"        # d = DDMMYYYY
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/120 Safari/537.36"}

HISTORY = "7y"            # 5 years shown + 1 year of lookback for 52-week highs
SHOW_DAYS = 1250          # sessions written to breadth.json (about 5 years)
BATCH = 100               # tickers per Yahoo request
BREADTH_MIN_CR = 5.0      # median daily turnover (Rs crore) to count in breadth  -> ~1,000 stocks
LIST_MIN_CR = 2.0         # ... to get an RS rating and appear in the lists       -> ~1,280 stocks
MIN_PRICE = 20.0
INDUSTRY_FETCH_LIMIT = 2000   # Yahoo industry lookups per run (new symbols only)
LOOKBACKS = [5, 10, 20, 30, 60, 90, 125, 180, 250]
THRESHOLDS = [10, 15, 20, 25, 30, 40, 50, 75, 100]
INDICES = {"Nifty 50": "nifty", "NIFTY Midcap 100": "midcap",
           "NIFTY Smallcap 100": "smallcap", "India VIX": "vix"}


# Yahoo's industry names -> names Indian traders use (unlisted names pass through unchanged)
INDUSTRY_NAMES = {
    'Drug Manufacturers - Specialty & Generic': 'Pharmaceuticals',
    'Drug Manufacturers - General': 'Pharmaceuticals',
    'Biotechnology': 'Biotechnology',
    'Medical Care Facilities': 'Hospitals',
    'Healthcare Plans': 'Hospitals',
    'Diagnostics & Research': 'Diagnostics',
    'Health Information Services': 'Diagnostics',
    'Medical Instruments & Supplies': 'Medical Devices',
    'Medical Devices': 'Medical Devices',
    'Medical Distribution': 'Healthcare Distribution',
    'Pharmaceutical Retailers': 'Healthcare Distribution',
    'Specialty Chemicals': 'Chemicals - Specialty',
    'Chemicals': 'Chemicals - Commodity',
    'Agricultural Inputs': 'Agrochemicals & Fertilisers',
    'Auto Parts': 'Auto Ancillaries',
    'Auto Manufacturers': 'Auto Manufacturers',
    'Auto & Truck Dealerships': 'Auto Manufacturers',
    'Engineering & Construction': 'Civil Construction',
    'Infrastructure Operations': 'Civil Construction',
    'Specialty Industrial Machinery': 'Industrial Machinery',
    'Farm & Heavy Construction Machinery': 'Industrial Machinery',
    'Tools & Accessories': 'Industrial Machinery',
    'Steel': 'Iron & Steel',
    'Electrical Equipment & Parts': 'Electrical Equipment',
    'Credit Services': 'NBFC',
    'Financial Conglomerates': 'NBFC',
    'Financial Services': 'NBFC',
    'Mortgage Finance': 'Housing Finance',
    'Information Technology Services': 'Software Services',
    'Consulting Services': 'Software Services',
    'Software - Application': 'Software Products',
    'Software - Infrastructure': 'Software Products',
    'Electronic Gaming & Multimedia': 'Software Products',
    'Packaged Foods': 'Food Products',
    'Confectioners': 'Food Products',
    'Farm Products': 'Food Products',
    'Food Distribution': 'Food Products',
    'Real Estate - Development': 'Realty',
    'Real Estate - Diversified': 'Realty',
    'Real Estate Services': 'Realty',
    'Metal Fabrication': 'Metal Fabrication & Castings',
    'Textile Manufacturing': 'Textiles',
    'Luxury Goods': 'Jewellery & Luxury',
    'Asset Management': 'Asset Management',
    'Aerospace & Defense': 'Aerospace & Defence',
    'Furnishings, Fixtures & Appliances': 'Consumer Durables',
    'Consumer Electronics': 'Consumer Durables',
    'Consumer Durables': 'Consumer Durables',
    'Building Materials': 'Cement & Building Materials',
    'Building Products & Equipment': 'Building Products',
    'Lumber & Wood Production': 'Building Products',
    'Capital Markets': 'Capital Markets & Broking',
    'Financial Data & Stock Exchanges': 'Exchanges & Market Data',
    'Conglomerates': 'Conglomerates',
    'Oil & Gas Refining & Marketing': 'Refineries & Oil Marketing',
    'Oil & Gas Integrated': 'Refineries & Oil Marketing',
    'Oil & Gas Midstream': 'Refineries & Oil Marketing',
    'Oil & Gas E&P': 'Oil & Gas Exploration & Services',
    'Oil & Gas Equipment & Services': 'Oil & Gas Exploration & Services',
    'Household & Personal Products': 'Personal Care',
    'Specialty Business Services': 'Business Services',
    'Staffing & Employment Services': 'Business Services',
    'Security & Protection Services': 'Business Services',
    'Rental & Leasing Services': 'Business Services',
    'Business Equipment & Supplies': 'Business Services',
    'Advertising Agencies': 'Business Services',
    'Industrial Distribution': 'Business Services',
    'Solar': 'Solar & Renewables',
    'Utilities - Renewable': 'Solar & Renewables',
    'Utilities - Independent Power Producers': 'Power',
    'Utilities - Regulated Electric': 'Power',
    'Utilities - Regulated Gas': 'Gas Distribution',
    'Packaging & Containers': 'Packaging & Paper',
    'Paper & Paper Products': 'Packaging & Paper',
    'Beverages - Wineries & Distilleries': 'Breweries & Distilleries',
    'Beverages - Brewers': 'Breweries & Distilleries',
    'Beverages - Non - Alcoholic': 'Beverages & Tobacco',
    'Tobacco': 'Beverages & Tobacco',
    'Apparel Manufacturing': 'Apparel & Footwear',
    'Footwear & Accessories': 'Apparel & Footwear',
    'Apparel Retail': 'Retail',
    'Specialty Retail': 'Retail',
    'Department Stores': 'Retail',
    'Discount Stores': 'Retail',
    'Home Improvement Retail': 'Retail',
    'Marine Shipping': 'Shipping',
    'Integrated Freight & Logistics': 'Logistics',
    'Trucking': 'Logistics',
    'Railroads': 'Railways',
    'Airlines': 'Airlines & Airports',
    'Airports & Air Services': 'Airlines & Airports',
    'Other Industrial Metals & Mining': 'Metals & Mining',
    'Aluminum': 'Metals & Mining',
    'Copper': 'Metals & Mining',
    'Gold': 'Metals & Mining',
    'Other Precious Metals & Mining': 'Metals & Mining',
    'Coking Coal': 'Metals & Mining',
    'Thermal Coal': 'Coal',
    'Telecom Services': 'Telecom',
    'Communication Equipment': 'Telecom',
    'Electronic Components': 'Electronics & EMS',
    'Electronics & Computer Distribution': 'Electronics & EMS',
    'Computer Hardware': 'Electronics & EMS',
    'Semiconductors': 'Electronics & EMS',
    'Semiconductor Equipment & Materials': 'Electronics & EMS',
    'Scientific & Technical Instruments': 'Electronics & EMS',
    'Insurance - Life': 'Insurance',
    'Insurance - Diversified': 'Insurance',
    'Insurance - Reinsurance': 'Insurance',
    'Insurance - Property & Casualty': 'Insurance',
    'Insurance Brokers': 'Insurance',
    'Lodging': 'Hotels & Travel',
    'Resorts & Casinos': 'Hotels & Travel',
    'Travel Services': 'Hotels & Travel',
    'Restaurants': 'Restaurants',
    'Entertainment': 'Media & Entertainment',
    'Broadcasting': 'Media & Entertainment',
    'Publishing': 'Media & Entertainment',
    'Internet Content & Information': 'Media & Entertainment',
    'Internet Retail': 'E-Commerce & Internet',
    'Education & Training Services': 'Education',
    'Pollution & Treatment Controls': 'Environmental Services',
    'Waste Management': 'Environmental Services',
    'Banks - Regional': 'Banks - Private',
    'Banks - Diversified': 'Banks - Private',
}
PSU_BANKS = f"{NSE}/content/indices/ind_niftypsubanklist.csv"


def _finite(x):
    if isinstance(x, float):
        return x if np.isfinite(x) else None
    if isinstance(x, dict):
        return {k: _finite(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_finite(v) for v in x]
    return x


def dumps(obj, **kw) -> str:
    """json.dumps for the site's files. Browsers reject a whole file that contains NaN/Infinity (Python
    writes and reads them happily; this took the site down on 21 Dec 2026), so those become null."""
    try:
        return json.dumps(obj, allow_nan=False, **kw)
    except ValueError:
        print("::warning::NaN/Infinity in site data replaced with null")
        return json.dumps(_finite(obj), allow_nan=False, **kw)


def get(url: str, tries: int = 4) -> requests.Response:
    for attempt in range(tries):
        try:
            r = requests.get(url, headers=HEADERS, timeout=30)
            if r.status_code == 404:
                return r
            r.raise_for_status()
            return r
        except Exception as e:  # NSE occasionally throttles
            print(f"  retry {attempt + 1} for {url}: {e}")
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"Could not download {url}")


# --------------------------------------------------------------------------- universe

BSE_BHAVCOPY = "https://www.bseindia.com/download/BhavCopy/Equity/BhavCopy_BSE_CM_0_0_0_{d}_F_0000.CSV"
BSE_HEADERS = {**HEADERS, "Referer": "https://www.bseindia.com/"}
BSE_GROUPS = {"A", "B", "T", "X", "XT", "Z"}        # main-board equity (not SME M/MT, InvIT IF, debt)
BSE_PREFILTER_CR = 0.25                             # traded at least this on one of the recent days


def bse_bhavcopy(day: pd.Timestamp) -> pd.DataFrame | None:
    """BSE's official end-of-day file for `day` (None if not published or not reachable)."""
    try:
        r = requests.get(BSE_BHAVCOPY.format(d=day.strftime("%Y%m%d")), headers=BSE_HEADERS, timeout=30)
    except Exception:
        return None
    if r.status_code != 200 or not r.text.startswith("TradDt"):
        return None
    t = pd.read_csv(io.StringIO(r.text))
    return t[t["SctySrs"].isin(BSE_GROUPS)].drop_duplicates("TckrSymb")


def bse_only(nse_isins: set[str], nse_symbols: set[str]) -> pd.DataFrame:
    """Companies listed on BSE but not on NSE that traded at least BSE_PREFILTER_CR on one of the
    last few sessions (the 50-day turnover cut-offs are applied later, as for NSE stocks)."""
    ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    frames, day = [], pd.Timestamp(ist.date())
    for _ in range(8):
        if day.weekday() < 5:
            t = bse_bhavcopy(day)
            if t is not None:
                frames.append(t)
                if len(frames) == 3:
                    break
        day -= timedelta(days=1)
    if not frames:
        raise RuntimeError("BSE bhavcopy unavailable")
    t = pd.concat(frames)
    t = t[~t["ISIN"].isin(nse_isins)]
    # company shares only: ISIN "INE" + issuer + security type "01" (funds/ETFs are INF..., InvIT/REIT units type 23)
    isin = t["ISIN"].astype(str)
    t = t[(isin.str[:3] == "INE") & (isin.str[7:9] == "01")]
    peak = (t["TtlTrfVal"] / 1e7).groupby(t["TckrSymb"]).max()
    t = t.drop_duplicates("TckrSymb").set_index("TckrSymb")
    t = t.loc[peak[peak >= BSE_PREFILTER_CR].index]
    code = t.index.to_series()
    symbol = code.where(~code.isin(nse_symbols), code + "-BSE")    # never clash with an NSE symbol
    return pd.DataFrame({"symbol": symbol.values, "name": t["FinInstrmNm"].str.strip().values,
                         "sector": None, "exch": "BSE", "isin": t["ISIN"].values,
                         "yahoo": (code + ".BO").values, "bse": code.values})


def get_universe() -> pd.DataFrame:
    try:
        allnse = pd.read_csv(io.StringIO(get(EQUITY_LIST).text))
        allnse.columns = [c.strip() for c in allnse.columns]
        eq = allnse[(allnse["SERIES"].str.strip() == "EQ") & ~allnse["SYMBOL"].str.startswith("DUMMY")]
        uni = pd.DataFrame({"symbol": eq["SYMBOL"].str.strip(),
                            "name": eq["NAME OF COMPANY"].str.strip(),
                            "exch": "NSE", "isin": eq["ISIN NUMBER"].str.strip(),
                            "yahoo": eq["SYMBOL"].str.strip() + ".NS", "bse": None})
        try:
            sec = pd.read_csv(io.StringIO(get(SECTOR_LIST).text))
            uni = uni.merge(sec[["Symbol", "Industry"]].rename(
                columns={"Symbol": "symbol", "Industry": "sector"}), on="symbol", how="left")
        except Exception as e:
            print(f"  sector list unavailable: {e}")
            uni["sector"] = None
        try:
            bse = bse_only(set(allnse["ISIN NUMBER"].str.strip()), set(uni["symbol"]))
            print(f"  {len(bse)} BSE-only candidates")
        except Exception as e:
            print(f"  BSE list unavailable ({e}); using BSE stocks from {UNIVERSE_CACHE.name}")
            old = pd.read_csv(UNIVERSE_CACHE) if UNIVERSE_CACHE.exists() else pd.DataFrame()
            bse = old[old.get("exch", pd.Series(dtype=str)) == "BSE"] if "exch" in old else old.iloc[0:0]
        uni = pd.concat([uni, bse], ignore_index=True)
        uni.to_csv(UNIVERSE_CACHE, index=False)
    except Exception as e:
        print(f"  NSE list unavailable ({e}); using {UNIVERSE_CACHE.name}")
        uni = pd.read_csv(UNIVERSE_CACHE)
        if "exch" not in uni:
            uni = uni.assign(exch="NSE", yahoo=uni["symbol"] + ".NS", bse=None)
    return uni.drop_duplicates("symbol").reset_index(drop=True)


def yahoo_industry(ticker: str) -> str | None:
    """Industry from Yahoo's search service (ticker like RELIANCE.NS or NSDL.BO). None means the
    request failed (try again later)."""
    try:
        r = requests.get("https://query2.finance.yahoo.com/v1/finance/search",
                         params={"q": ticker, "quotesCount": 3, "newsCount": 0},
                         headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return None
        for q in r.json().get("quotes") or []:
            if q.get("symbol") == ticker:
                ind = q.get("industryDisp") or q.get("industry") or ""
                return ind.replace("—", " - ").replace("–", " - ").strip()
        return ""          # Yahoo knows no industry for it: remember that, do not ask again
    except Exception:
        return None


def get_industries(symbols: list[str], fallback: pd.Series, yahoo: dict[str, str]) -> pd.Series:
    """Yahoo industry per symbol, cached in industries.csv so each symbol is looked up once."""
    cache = (pd.read_csv(INDUSTRY_CACHE, dtype=str, keep_default_na=False).set_index("symbol")["industry"]
             if INDUSTRY_CACHE.exists() else pd.Series(dtype=str))
    todo = [s for s in symbols if s not in cache.index][:INDUSTRY_FETCH_LIMIT]
    if todo:
        print(f"  looking up {len(todo)} industries on Yahoo")
    new, fails = {}, 0

    def save():
        out = pd.concat([cache, pd.Series(new, dtype=str)])
        out = out[~out.index.duplicated(keep="last")].sort_index()
        out.rename_axis("symbol").rename("industry").reset_index().to_csv(INDUSTRY_CACHE, index=False)

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as pool:      # 4 lookups at a time
        for start in range(0, len(todo), 40):
            chunk = todo[start:start + 40]
            for s, ind in zip(chunk, pool.map(yahoo_industry, [yahoo.get(x, x + ".NS") for x in chunk])):
                if ind is None:
                    fails += 1
                else:
                    fails, new[s] = 0, ind
            if fails >= 15:
                print("  Yahoo is refusing lookups; the rest will be tried on the next run")
                break
            done = min(start + 40, len(todo))
            if done % 200 == 0 or done == len(todo):
                print(f"    {done}/{len(todo)}")
                save()
    if new:
        save()
        cache = pd.concat([cache, pd.Series(new, dtype=str)])
    ind = cache[~cache.index.duplicated(keep="last")].reindex(symbols).replace("", np.nan)
    return ind.fillna(fallback.reindex(symbols)).fillna("Other")


# --------------------------------------------------------------------------- prices

def get_prices(tickers: dict[str, str], bse_codes: dict[str, str]) -> dict[str, pd.DataFrame]:
    """tickers: our symbol -> Yahoo ticker; bse_codes: our symbol -> BSE code (BSE-only stocks)."""
    cache = ROOT / "cache" / f"prices-{datetime.now():%Y%m%d}.pkl"
    if cache.exists():
        cached = pd.read_pickle(cache)
        if "open" in cached:
            print(f"  using today's cached prices ({cache.name})")
            return cached
    out = _download_prices(tickers, bse_codes)
    cache.parent.mkdir(exist_ok=True)
    pd.to_pickle(out, cache)
    return out


def _fetch(tickers: list[str], period: str, label: str, rename: dict[str, str]) -> dict[str, pd.DataFrame]:
    parts: dict[str, list[pd.DataFrame]] = {k: [] for k in ("Open", "Close", "High", "Low", "Volume")}
    for i in range(0, len(tickers), BATCH):
        chunk = tickers[i:i + BATCH]
        for attempt in range(3):
            try:
                df = yf.download(chunk, period=period, interval="1d", auto_adjust=True,
                                 progress=False, threads=True, group_by="column")
                break
            except Exception as e:
                print(f"  retry {attempt + 1} batch {i // BATCH}: {e}")
                time.sleep(5)
        else:
            continue
        # Yahoo stamps the latest bar differently from batch to batch (midnight, or the time of the
        # last trade). Reduce every row to its date and merge same-day rows *before* combining
        # batches, or one day splits into two half-empty rows that the filter below throws away.
        df.index = pd.to_datetime(df.index).tz_localize(None).normalize()
        df = df.groupby(level=0).last()
        for k in parts:
            parts[k].append(df[k])
        if (i // BATCH) % 5 == 4 or i + BATCH >= len(tickers):
            print(f"  {label} {min(i + BATCH, len(tickers))}/{len(tickers)}")
    out = {}
    for k, frames in parts.items():
        w = pd.concat(frames, axis=1)
        w.columns = [rename.get(c, c) for c in w.columns]
        w = w.loc[:, ~w.columns.duplicated()]
        out[k.lower()] = w.groupby(level=0).last().sort_index()
    return out


BHAVCOPY = f"{NSE}/content/cm/BhavCopy_NSE_CM_0_0_0_{{d}}_F_0000.csv.zip"     # d = YYYYMMDD


def nse_bhavcopy(day: pd.Timestamp) -> pd.DataFrame | None:
    """NSE's official end-of-day prices for every equity on `day` (None if not published)."""
    r = get(BHAVCOPY.format(d=day.strftime("%Y%m%d")), tries=2)
    if r.status_code != 200 or not r.content.startswith(b"PK"):
        return None
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        t = pd.read_csv(z.open(z.namelist()[0]))
    t = t[t["SctySrs"].isin(["EQ", "BE"])].drop_duplicates("TckrSymb").set_index("TckrSymb")
    return pd.DataFrame({"open": t["OpnPric"], "high": t["HghPric"], "low": t["LwPric"],
                         "close": t["ClsPric"], "volume": t["TtlTradgVol"]}).astype(float)


def bse_prices(day: pd.Timestamp, bse_codes: dict[str, str]) -> pd.DataFrame | None:
    t = bse_bhavcopy(day)
    if t is None:
        return None
    t = t.set_index("TckrSymb")
    back = {code: sym for sym, code in bse_codes.items() if code in t.index}
    t = t.loc[list(back)].rename(index=back)
    return pd.DataFrame({"open": t["OpnPric"], "high": t["HghPric"], "low": t["LwPric"],
                         "close": t["ClsPric"], "volume": t["TtlTradgVol"]}).astype(float)


def fill_from_nse(out: dict[str, pd.DataFrame], bse_codes: dict[str, str] | None = None,
                  sessions: int = 5) -> tuple[dict, dict]:
    """Fill prices Yahoo left blank in the last few sessions from NSE's bhavcopy (Yahoo dropped
    8 Dec 2026 for about two thirds of stocks overnight). Also adds today's session once NSE has
    published it, if Yahoo has no row for it yet."""
    days = list(out["close"].index[-sessions:])
    ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    today = pd.Timestamp(ist.date())
    if ist.hour >= 16 and ist.weekday() < 5 and today not in out["close"].index:
        days.append(today)
    filled = {}
    for day in days:
        try:
            nse = nse_bhavcopy(day)
        except Exception as e:
            print(f"  bhavcopy {day.date()} unavailable: {e}")
            continue
        if bse_codes:
            b = bse_prices(day, bse_codes)
            if b is not None:
                nse = b if nse is None else pd.concat([nse, b[~b.index.isin(nse.index)]])
        if nse is None:
            continue
        if day not in out["close"].index:
            out = {k: v.reindex(v.index.union([day])) for k, v in out.items()}
        cols = out["close"].columns.intersection(nse.index)
        blank = out["close"].loc[day, cols].isna()
        syms = blank[blank].index
        for k in ("open", "high", "low", "close", "volume"):
            out[k].loc[day, syms] = nse.loc[syms, k].to_numpy()
        filled[str(day.date())] = int(len(syms))
    if any(filled.values()):
        print("  filled from NSE/BSE bhavcopies: " + ", ".join(f"{d} {n}" for d, n in filled.items() if n))
    return out, filled


def _download_prices(symbol_tickers: dict[str, str], bse_codes: dict[str, str]) -> dict[str, pd.DataFrame]:
    rename = {t: s for s, t in symbol_tickers.items()}
    tickers = list(symbol_tickers.values())
    out = _fetch(tickers, HISTORY, "prices", rename)
    # Yahoo's long daily histories can lag a day behind for most stocks (on 9 Dec 2026 the 7-year
    # series had 8 Dec for 741 of 2,430 stocks). Its short-range series is current, so the last
    # month is fetched again and its prices take precedence.
    recent = _fetch(tickers, "1mo", "recent prices", rename)
    out = {k: recent[k].combine_first(out[k]) for k in out}
    out, filled = fill_from_nse(out, bse_codes)
    tail = out["close"].notna().sum(axis=1).iloc[-4:]
    print("  stocks priced per day: " + ", ".join(f"{d.date()} {int(n)}" for d, n in tail.items()))
    try:   # small public diagnostic so a run's download can be checked without the Actions log
        (OUT / "diag.json").write_text(dumps({"built": datetime.now(timezone.utc).isoformat(timespec="minutes"),
                                                   "pricedPerDay": {str(d.date()): int(n) for d, n in tail.items()},
                                                   "filledFromNSE": filled}))
    except Exception:
        pass
    valid = out["close"].notna().sum(axis=1) > 0.5 * out["close"].iloc[-60:].notna().sum(axis=1).median()
    out = {k: v.loc[valid] for k, v in out.items()}
    keep = out["close"].columns[out["close"].notna().any()]
    return {k: v[keep] for k, v in out.items()}


def liquid(p: dict[str, pd.DataFrame], min_cr: float) -> list[str]:
    c, v = p["close"], p["volume"]
    turnover = (c * v).iloc[-50:].median() / 1e7
    last = c.ffill().iloc[-1]
    recent = c.iloc[-5:].notna().any()
    ok = (turnover >= min_cr) & (last >= MIN_PRICE) & recent
    return ok[ok].index.tolist()


# --------------------------------------------------------------------------- indices

def get_indices(as_of: pd.Timestamp) -> dict:
    out: dict = {"date": None}
    for back in range(7):
        d = as_of - timedelta(days=back)
        try:
            r = get(INDEX_CLOSE.format(d=d.strftime("%d%m%Y")))
        except Exception as e:      # the ticker is not worth losing the day's update for
            print(f"  index file {d.date()} unavailable: {e}")
            continue
        if r.status_code == 200 and r.text.startswith("Index Name"):
            t = pd.read_csv(io.StringIO(r.text))
            for name, key in INDICES.items():
                row = t[t["Index Name"].str.strip().str.lower() == name.lower()]
                if len(row):
                    out[key] = {"close": float(row["Closing Index Value"].iloc[0]),
                                "chg": round(float(row["Change(%)"].iloc[0]), 2)}
            out["date"] = d.strftime("%Y-%m-%d")
            break
    try:
        n = yf.download("^NSEI", period="2y", progress=False, auto_adjust=True)
        c = n["Close"].iloc[:, 0].dropna(); h = n["High"].iloc[:, 0].dropna()
        out["niftyVs50"] = round(100 * (c.iloc[-1] / c.rolling(50).mean().iloc[-1] - 1), 1)
        out["niftyFromHigh"] = round(100 * (c.iloc[-1] / h.iloc[-252:].max() - 1), 1)
        if "nifty" not in out:
            out["nifty"] = {"close": round(float(c.iloc[-1]), 2),
                            "chg": round(100 * (c.iloc[-1] / c.iloc[-2] - 1), 2)}
    except Exception as e:
        print(f"  Nifty history unavailable: {e}")
    return out


def index_close(day: pd.Timestamp, name: str) -> float | None:
    r = get(INDEX_CLOSE.format(d=day.strftime("%d%m%Y")), tries=2)
    if r.status_code != 200 or not r.text.startswith("Index Name"):
        return None
    t = pd.read_csv(io.StringIO(r.text))
    row = t[t["Index Name"].str.strip().str.lower() == name.lower()]
    return float(row["Closing Index Value"].iloc[0]) if len(row) else None


def bench_return(dates: pd.DatetimeIndex, bars: int = 21, name: str = "Nifty MidSmallcap 400") -> float | None:
    """Benchmark return over the last `bars` sessions, from NSE's daily index files. If today's
    file is not published yet, the window ending one session earlier is used."""
    try:
        for back in range(3):
            now = index_close(dates[-1 - back], name)
            if now:
                then = index_close(dates[-1 - back - bars], name)
                return round(100 * (now / then - 1), 2) if then else None
    except Exception as e:
        print(f"  benchmark unavailable: {e}")
    return None


# --------------------------------------------------------------------------- all-time highs
# Daily prices go back 7 years, so true all-time highs come from each stock's full Yahoo history,
# downloaded once (split-adjusted, not dividend-adjusted: the price people see on a chart) and kept
# in site/data/ath.json. Each entry is refreshed after ATH_REFRESH_DAYS, at most ATH_MAX_PER_RUN a
# run, so the first full fill is spread over two builds and later refreshes trickle in.
ATH_FILE = OUT / "ath.json"
ATH_REFRESH_DAYS = 120
ATH_MAX_PER_RUN = 700


def ath_fields(p: dict[str, pd.DataFrame], yahoo: dict[str, str]) -> pd.DataFrame:
    h, c = p["high"], p["close"].ffill()
    try:
        store = json.loads(ATH_FILE.read_text(encoding="utf-8"))
    except Exception:
        store = {}
    today = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).date()
    hi7 = h.max()

    def stale(sym):
        e = store.get(sym)
        if not e:
            return True
        if pd.notna(hi7.get(sym)) and e["a"] > 3 * hi7[sym]:      # split since the last download
            return True
        return (today - datetime.strptime(e["f"], "%Y-%m-%d").date()).days > ATH_REFRESH_DAYS

    need = sorted((s for s in h.columns if yahoo.get(s) and stale(s)),
                  key=lambda s: store.get(s, {}).get("f", ""))[:ATH_MAX_PER_RUN]
    rev = {yahoo[s]: s for s in need}
    got = 0
    for i in range(0, len(need), 100):
        chunk = [yahoo[s] for s in need[i:i + 100]]
        try:
            df = yf.download(chunk, period="max", interval="1d", auto_adjust=False,
                             progress=False, threads=True, group_by="column")
            hh = df["High"]
            if isinstance(hh, pd.Series):
                hh = hh.to_frame(chunk[0])
            for t, v in hh.max().items():
                if t in rev and pd.notna(v) and v > 0:
                    store[rev[t]] = {"a": round(float(v), 2), "f": today.isoformat()}
                    got += 1
        except Exception as e:
            print(f"  ATH batch {i // 100}: {e}")
        time.sleep(2)
    if need:
        print(f"  all-time highs: refreshed {got}/{len(need)} from full history; {len(store)} on file")
    ATH_FILE.write_text(dumps(store, separators=(",", ":")))
    stored = pd.Series({s: store[s]["a"] for s in h.columns if s in store}, dtype=float)
    ath = pd.concat([stored.reindex(h.columns), hi7], axis=1).max(axis=1)   # new highs since the download
    roll = h.rolling(252, min_periods=20).max()
    out = pd.DataFrame(index=h.columns)
    out["ath"] = ath.round(2)
    out["athFull"] = h.columns.isin(stored.index)                           # False: 7-year high only
    out["offAth"] = (100 * (1 - c.iloc[-1] / ath)).round(2)
    out["atAth"] = (h.iloc[-1] >= ath * 0.9995) & h.iloc[-1].notna()
    out["athRecent"] = h.iloc[-5:].max() >= ath * 0.9995
    out["nhDays"] = ((h >= roll) & roll.notna()).iloc[-252:].sum().astype(int)
    return out


def nifty_history(tries: int = 4) -> pd.Series:
    """Nifty 50 closes for the RS line. If Yahoo keeps failing, an empty series: the RS line
    signals are then blank for the day, but everything else is still published."""
    for attempt in range(tries):
        try:
            n = yf.download("^NSEI", period=HISTORY, progress=False, auto_adjust=True)
            c = n["Close"].iloc[:, 0].dropna()
            if len(c):
                c.index = pd.to_datetime(c.index).tz_localize(None).normalize()
                return c
            print(f"  Nifty history attempt {attempt + 1}: no rows")
        except Exception as e:
            print(f"  Nifty history attempt {attempt + 1}: {e}")
        if attempt < tries - 1:
            time.sleep(15 * (attempt + 1))
    print("::warning::Nifty history unavailable: RS line signals are blank in this run")
    return pd.Series(dtype=float, index=pd.DatetimeIndex([]))


# --------------------------------------------------------------------------- metrics


# Market phase from the Nifty's price and the market's volume (the classic follow-through /
# distribution-day method). Tested 2005-2026 on NSE data: it does not predict the next 1-3 months,
# but it sat out much of the deep falls (2008 -40% vs -52%, 2011 -6% vs -25%) and Daily-flag trades
# did best in a confirmed uptrend (+1.1% a trade vs +0.2% in rally attempts, -0.9% under pressure).
PHASE = {"ddPct": 0.2,      # distribution day: Nifty down at least 0.2% on higher volume
         "ddLife": 25,      # ... counts for 25 sessions
         "ddCancel": 5.0,   # ... or until the Nifty closes 5% above that day's close
         "pressure": 5,     # uptrend under pressure at 5 distribution days, back to confirmed at 3
         "unpress": 3,
         "corr": 6,         # correction at 6 distribution days,
         "drop": 7.0,       # or a 7% fall from the uptrend's high, or a close below the rally low
         "ftdPct": 1.2,     # follow-through day: rally day 4 or later, Nifty up 1.2%+ on higher volume
         "ftdDay": 4}
PHASE_NAMES = {"U": "Confirmed uptrend", "P": "Uptrend under pressure", "R": "Rally attempt",
               "C": "Market in correction"}


def market_phase(nifty: pd.Series, close: pd.DataFrame, volume: pd.DataFrame):
    """Per-session phase (U/P/R/C) plus today's details. Volume = summed turnover of the given
    stocks, compared only over stocks priced on both days (Yahoo sometimes drops bars)."""
    if not len(nifty):
        return None, None
    y = (close * volume).reindex(nifty.index)
    both = y.notna() & y.shift(1).notna() & (y > 0) & (y.shift(1) > 0)
    vup = (y.where(both).sum(axis=1) > y.shift(1).where(both).sum(axis=1)).to_numpy()
    c = nifty.to_numpy(float)
    dates = [d.strftime("%Y-%m-%d") for d in nifty.index]
    R = PHASE
    st, dds, low, rlow, rday, hi = "C", [], c[0], None, 0, c[0]
    ftd_low, ftd_t, since, last_ftd, rstart = None, -99, 0, None, None
    rows = []
    for t in range(len(c)):
        ch = (c[t] / c[t - 1] - 1) * 100 if t else 0.0
        isdd = bool(t and ch <= -R["ddPct"] and vup[t])
        ftd = False
        prev = st
        dds = [i for i in dds if t - i < R["ddLife"] and c[t] < c[i] * (1 + R["ddCancel"] / 100)]
        if st in ("U", "P"):
            if isdd:
                dds.append(t)
            hi = max(hi, c[t])
            k = len(dds)
            if (k >= R["corr"] or c[t] <= hi * (1 - R["drop"] / 100)
                    or (ftd_low is not None and t - ftd_t <= 15 and c[t] < ftd_low)):
                st, low, rday = "C", c[t], 0
            elif st == "U" and k >= R["pressure"]:
                st = "P"
            elif st == "P" and k <= R["unpress"]:
                st = "U"
        elif st == "C":
            if c[t] < low:
                low = c[t]
            elif t and c[t] > c[t - 1]:
                st, rlow, rday, rstart = "R", low, 1, t
        elif st == "R":
            if c[t] < rlow:
                st, low, rday = "C", c[t], 0
            else:
                rday += 1
                if rday >= R["ftdDay"] and ch >= R["ftdPct"] and vup[t]:
                    st, ftd, dds, hi, ftd_low, ftd_t, last_ftd = "U", True, [], c[t], rlow, t, t
        if st != prev:
            since = t
        rows.append((st, len(dds) if st in ("U", "P") else 0, int(isdd), int(ftd)))
    df = pd.DataFrame(rows, index=nifty.index, columns=["ph", "ddN", "ddd", "ftd"])
    t = len(c) - 1
    info = {"asOf": dates[t], "state": st, "name": PHASE_NAMES[st], "since": dates[since], "sessions": t - since + 1,
            "dd": [dates[i] for i in dds] if st in ("U", "P") else [],
            "ftd": dates[last_ftd] if last_ftd is not None else None,
            "ftdGain": round((c[last_ftd] / c[last_ftd - 1] - 1) * 100, 2) if last_ftd else None,
            "rallyDay": rday if st == "R" else None,
            "rallyStart": dates[rstart] if st == "R" and rstart is not None else None,
            "rallyLow": round(float(rlow), 2) if st == "R" else None,
            "low": round(float(low), 2) if st == "C" else None,
            "high": round(float(hi), 2) if st in ("U", "P") else None,
            "offHigh": round((c[t] / hi - 1) * 100, 2) if st in ("U", "P") else None,
            "rules": R}
    return df, info


def market_read(pct50: float, net1m: int, thrust: int) -> str:
    """Plain rule, kept simple so you can tune it.
    Strong : 60%+ of stocks above their 50-day average and more 1-month highs than lows.
    Weak   : 40% or fewer above and more 1-month lows than highs.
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


GLITCH = 0.6        # a one-day jump this big that reverses next day is a bad price, not a trade
CORP_DROP = -0.35   # NSE price bands make a real one-day fall this big very rare: treat it as a
                    # demerger / unadjusted split and scale the earlier prices to match


def clean_prices(p: dict[str, pd.DataFrame]) -> tuple[dict[str, pd.DataFrame], list[dict]]:
    c, h, l, o = p["close"].copy(), p["high"].copy(), p["low"].copy(), p["open"].copy()
    # 1. one-bar glitches: price jumps and comes straight back
    prev, nxt = c.ffill().shift(1), c.shift(-1)
    jump = c / prev - 1
    back = nxt / prev - 1
    bad = (jump.abs() >= GLITCH) & (back.abs() <= 0.3)
    for f in (c, h, l, o):
        f[bad] = np.nan
    # 2. corporate actions Yahoo did not adjust: back-adjust everything before the drop
    events = []
    drop = c / c.ffill().shift(1) - 1
    for sym in drop.columns[(drop <= CORP_DROP).any()]:
        for when in drop.index[drop[sym] <= CORP_DROP]:
            factor = 1 + drop.at[when, sym]
            before = c.index < when
            for f in (c, h, l, o):
                f.loc[before, sym] *= factor
            events.append({"symbol": sym, "date": when.strftime("%Y-%m-%d"),
                           "fall": round(100 * (factor - 1), 1)})
    print(f"  cleaned: {int(bad.values.sum())} bad prices dropped, {len(events)} demergers/splits adjusted")
    return {**p, "close": c, "high": h, "low": l, "open": o}, events


def build_breadth(p: dict[str, pd.DataFrame]) -> pd.DataFrame:
    c, h, l = p["close"], p["high"], p["low"]
    alive = c.notna()
    sma50 = c.rolling(50, min_periods=50).mean()
    sma200 = c.rolling(200, min_periods=200).mean()

    # Today's intraday high is the highest high of the last n sessions. A stock listed more
    # recently than n sessions (but at least 20 ago) counts against its high since listing.
    def new_high(n):
        hh = h.rolling(n, min_periods=min(n, 20)).max()
        return ((h >= hh) & hh.notna()).sum(axis=1)

    def new_low(n):
        ll = l.rolling(n, min_periods=min(n, 20)).min()
        return ((l <= ll) & ll.notna()).sum(axis=1)

    r1 = c / c.shift(1) - 1
    r20 = c / c.shift(20) - 1
    b = pd.DataFrame({
        "stocks": alive.sum(axis=1),
        "above50": (c > sma50).sum(axis=1), "with50": sma50.notna().sum(axis=1),
        "above200": (c > sma200).sum(axis=1), "with200": sma200.notna().sum(axis=1),
        "nh1m": new_high(21), "nl1m": new_low(21),
        "nh3m": new_high(63), "nl3m": new_low(63),
        "nh6m": new_high(126), "nl6m": new_low(126),
        "nh52": new_high(252), "nl52": new_low(252),
        "up4": (r1 >= 0.04).sum(axis=1), "dn4": (r1 <= -0.04).sum(axis=1),
        "up25": (r20 >= 0.25).sum(axis=1), "dn25": (r20 <= -0.25).sum(axis=1),
        "up50": (r20 >= 0.50).sum(axis=1), "dn50": (r20 <= -0.50).sum(axis=1),
        "adv": (r1 > 0).sum(axis=1), "dec": (r1 < 0).sum(axis=1),
    })
    b["pct50"] = (100 * b["above50"] / b["with50"].replace(0, np.nan)).round(1)
    b["pct200"] = (100 * b["above200"] / b["with200"].replace(0, np.nan)).round(1)
    b["thrust"] = b["up25"] - b["dn25"]
    ret = r1.clip(-0.5, 0.5).mean(axis=1).fillna(0)
    b["ew"] = (1 + ret).cumprod()
    b = b.iloc[-SHOW_DAYS:].copy()
    b["ew"] = (100 * b["ew"] / b["ew"].iloc[0]).round(2)
    b["read"] = [market_read(r.pct50, r.nh1m - r.nl1m, r.thrust) for r in b.itertuples()]
    return b


def rs_rating(c: pd.DataFrame) -> pd.Series:
    """12-month return with the latest quarter counted double, ranked 1-99 across the list."""
    f = c.ffill()
    last = f.iloc[-1]

    def ret(n):
        return last / f.iloc[-n - 1] - 1 if len(f) > n else pd.Series(np.nan, index=c.columns)

    # stocks without a full year of history are not rated
    score = (0.4 * ret(63) + 0.2 * ret(126) + 0.2 * ret(189) + 0.2 * ret(252)).where(c.iloc[-253:].notna().iloc[0])
    return (score.rank(pct=True) * 98 + 1).round().where(score.notna())


def build_stocks(p: dict[str, pd.DataFrame], uni: pd.DataFrame, in_breadth: set[str]) -> pd.DataFrame:
    c = p["close"].ffill()
    h, l, v = p["high"], p["low"], p["volume"]
    last = c.iloc[-1]
    s = pd.DataFrame(index=c.columns)
    s["close"] = last.round(2)
    s["chg"] = (100 * (last / c.iloc[-2] - 1)).round(2)
    for n in LOOKBACKS:
        s[f"r{n}"] = (100 * (last / c.iloc[-n - 1] - 1)).round(1)
    s["above50"] = last > c.rolling(50).mean().iloc[-1]
    s["above200"] = last > c.rolling(200).mean().iloc[-1]
    hi52 = h.iloc[-252:].max()
    s["hi52"] = hi52.round(2)
    s["offHigh"] = (100 * (1 - last / hi52)).round(2)
    today_h = h.iloc[-1]
    for n, k in ((21, "at1m"), (63, "at3m"), (126, "at6m"), (252, "at52")):
        s[k] = (today_h >= h.iloc[-n:].max()) & today_h.notna()
    s["sessions"] = p["close"].notna().sum()             # daily high/low counts need 20 (rolling min_periods)
    today_l = l.iloc[-1]                                  # lows, for the live page's click-through lists
    for n, k in ((21, "lo1m"), (63, "lo3m"), (126, "lo6m"), (252, "lo52")):
        s[k] = (today_l <= l.iloc[-n:].min()) & today_l.notna()
    s["turnoverCr"] = ((c * v).iloc[-20:].mean() / 1e7).round(1)
    s["rs"] = rs_rating(p["close"])
    s["breadth"] = s.index.isin(list(in_breadth))
    s = s.join(uni.set_index("symbol")[["name", "industry", "sector", "exch"]], how="inner")
    s.index.name = "symbol"
    return s[s["close"].notna()].reset_index()


def build_industries(st: pd.DataFrame) -> pd.DataFrame:
    g = st.groupby("industry")
    ind = pd.DataFrame({
        "stocks": g.size(), "at1m": g["at1m"].sum(), "at3m": g["at3m"].sum(),
        "at6m": g["at6m"].sum(), "above50": g["above50"].sum(),
        "medR20": g["r20"].median().round(1), "medRs": g["rs"].median().round(0),
    })
    ind = ind[ind["stocks"] >= 3]
    for k in ("at1m", "at3m", "at6m", "above50"):
        ind["pct" + k.removeprefix("at").removeprefix("above")] = (100 * ind[k] / ind["stocks"]).round(1)
    return ind.sort_values(["pct3m", "pct1m", "stocks"], ascending=False).reset_index()


# --------------------------------------------------------------------------- output

# --------------------------------------------------------------------------- live reference file

FP_SCRIP = "https://Openapi.5paisa.com/VendorsAPI/Service1.svc/ScripMaster/segment/{seg}"
REF_COLS = ["s", "x", "code", "b", "i", "n", "pc", "s49", "s199", "h20", "h62", "h125", "h251",
            "l20", "l62", "l125", "l251", "c20", "vavg", "rs", "score", "sp", "ss", "pats"]


def fivepaisa_codes(uni: pd.DataFrame) -> dict[str, list]:
    """symbol -> [exchange letter, 5paisa scrip code] from 5paisa's public scrip masters."""
    out: dict[str, list] = {}
    isin_of = dict(zip(uni["symbol"], uni.get("isin", pd.Series(dtype=str))))
    exch_of = dict(zip(uni["symbol"], uni["exch"]))
    for seg, letter in (("nse_eq", "N"), ("bse_eq", "B")):
        r = requests.get(FP_SCRIP.format(seg=seg), headers=HEADERS, timeout=60)
        r.raise_for_status()
        t = pd.read_csv(io.StringIO(r.text), dtype=str)
        t = t[t["Series"].isin(["EQ", "BE", "A", "B", "T", "X", "XT", "Z"]) | (letter == "B")]
        by_sym = {sd[:-3]: int(c) for sd, c in zip(t["ScripData"].fillna(""), t["ScripCode"]) if sd.endswith("_EQ")}
        by_isin = {i: int(c) for i, c in zip(t["ISIN"].fillna(""), t["ScripCode"]) if i}
        for sym, ex in exch_of.items():
            if sym in out or (ex == "BSE") != (letter == "B"):
                continue
            code = (by_sym.get(sym) if letter == "N" else None) or by_isin.get(str(isin_of.get(sym) or ""))
            if code:
                out[sym] = [letter, code]
    return out


def build_refs(p: dict[str, pd.DataFrame], stocks: pd.DataFrame, uni: pd.DataFrame, as_of: str) -> None:
    """Reference levels for the private live page: everything it needs to recompute breadth from a
    live price, so the live engine only has to fetch prices (Cloudflare's free CPU limit is tiny)."""
    codes = fivepaisa_codes(uni)
    c, h, l, v = p["close"].ffill(limit=5), p["high"], p["low"], p["volume"]
    st = stocks.set_index("symbol")

    def r2(x):
        return None if x is None or pd.isna(x) else round(float(x), 2)

    rows, live_codes = [], []
    for sym in st.index:
        if sym not in codes or sym not in c.columns:
            continue
        cs = c[sym].dropna()
        if cs.empty:
            continue
        # New listings get a price and day change at once; the dashboard counts new highs/lows only
        # once a stock has 20 sessions (rolling min_periods), i.e. 19 before the next session.
        win = len(cs) >= 19
        hs, ls = h[sym].reindex(cs.index), l[sym].reindex(cs.index)
        row = st.loc[sym]
        plist = row.get("pats") if isinstance(row.get("pats"), list) else []
        pats = [[x["k"], x["p"]] for x in plist if x.get("s") == "f" and x.get("x", -99) >= -15]
        setup = bool(row.get("setup")) if pd.notna(row.get("setup")) else False
        rows.append([
            sym, "B" if codes[sym][0] == "B" else "N", codes[sym][1], bool(row.get("breadth")),
            row.get("industry"), row.get("name"), r2(cs.iloc[-1]),
            r2(cs.iloc[-49:].sum()) if len(cs) >= 49 else None,
            r2(cs.iloc[-199:].sum()) if len(cs) >= 199 else None,
            *[r2(hs.iloc[-n:].max()) if win else None for n in (20, 62, 125, 251)],
            *[r2(ls.iloc[-n:].min()) if win else None for n in (20, 62, 125, 251)],
            r2(cs.iloc[-20]) if len(cs) >= 21 else None,
            int(v[sym].iloc[-50:].mean()) if v[sym].iloc[-50:].notna().any() else None,
            r2(row.get("rs")), r2(row.get("score")),
            r2(row.get("pivot")) if setup else None, r2(row.get("stop")) if setup else None, pats])
        live_codes.append([codes[sym][0], codes[sym][1]])
    (OUT / "refs.json").write_text(dumps({"asOf": as_of, "cols": REF_COLS, "rows": rows},
                                              separators=(",", ":")))
    (OUT / "live_codes.json").write_text(dumps({"asOf": as_of, "codes": live_codes}, separators=(",", ":")))
    print(f"  live reference file: {len(rows)} stocks with 5paisa codes")


def to_records(df: pd.DataFrame) -> list[dict]:
    recs = df.astype(object).where(df.notna(), None).to_dict(orient="records")
    for r in recs:
        for k, val in r.items():
            if isinstance(val, np.bool_):
                r[k] = bool(val)
            elif isinstance(val, np.integer):
                r[k] = int(val)
            elif isinstance(val, np.floating):
                r[k] = float(val)
    return recs


# Momentum portfolio: the 30 stocks of an index with the best momentum, rebuilt at each month end.
# Two rankings: 6-month return, and 12-1 month (the year's return without the latest month).
# One portfolio per universe; Nifty 200 is also copied to the top level (Telegram reminder).
MOMO_UNIVERSES = {
    "n200": ("Nifty 200", f"{NSE}/content/indices/ind_nifty200list.csv"),
    "mid150": ("Nifty Midcap 150", f"{NSE}/content/indices/ind_niftymidcap150list.csv"),
    "small250": ("Nifty Smallcap 250", f"{NSE}/content/indices/ind_niftysmallcap250list.csv"),
    "n500": ("Nifty 500", f"{NSE}/content/indices/ind_nifty500list.csv"),
}
MOMO_N = 30                                        # default size; notify.py reads this one
MOMO_SIZES = [10, 15, 20, 30]                      # sizes offered on the page (5 tested: too erratic)
MOMO_RULES = {"r6": (0, 125), "r12": (21, 252)}   # (skip sessions, look-back sessions)
MOMO_TRACK = 12                                   # months of track record


MOMO_BANDS = {"n200": (0, 200), "mid150": (100, 250), "small250": (250, 500), "n500": (0, 500)}
MOMO_COST = {"n200": 0.25, "mid150": 0.35, "small250": 0.5, "n500": 0.35}   # % a side, all-in guess
MOMO_CASH = 0.5                                    # % a month on cash while the market filter is off


def momo_fair(p: dict[str, pd.DataFrame], nifty: pd.Series) -> dict:
    """History without hindsight: at every month end each index is rebuilt from the stocks priced
    *then*, ranked by 125-session median turnover (top 200 ~ Nifty 200, ranks 101-250 ~ Midcap 150,
    251-500 ~ Smallcap 250, top 500 ~ Nifty 500), so later winners are not known in advance
    (Yahoo lacks delisted stocks, so some bias stays). Monthly % returns after costs, with and
    without the market filter (Nifty month-end close below its 200-day average = cash)."""
    c = p["close"].ffill(limit=5)
    idx, last = c.index, len(c.index) - 1
    to = (p["close"] * p["volume"]).rolling(125, min_periods=100).median()
    seen = c.notna().rolling(260, min_periods=1).sum()
    ends = [k for k in range(252, len(idx) - 1) if idx[k].month != idx[k + 1].month]
    if not ends:
        return {}
    pts = list(zip(ends, ends[1:] + [last]))
    nf = nifty.reindex(idx).ffill() if len(nifty) else pd.Series(np.nan, index=idx)
    n200 = nifty.rolling(200).mean().reindex(idx).ffill() if len(nifty) else nf
    inv = {a: not (nf.iloc[a] < n200.iloc[a]) for a in ends}       # unknown counts as invested
    gr = {a: (c.iloc[b] / c.iloc[a]) for a, b in pts}               # growth of every stock
    r1 = lambda v: round(float(v), 2)
    out = {"d": [str(idx[b].date()) for _, b in pts],
           "nifty": [None if pd.isna(nf.iloc[a]) or pd.isna(nf.iloc[b]) else r1((nf.iloc[b] / nf.iloc[a] - 1) * 100) for a, b in pts],
           "inv": [int(inv[a]) for a in ends], "u": {}}
    order = {}
    for a in ends:
        ok = c.iloc[a].notna() & (seen.iloc[a] >= 240) & to.iloc[a].notna()
        order[a] = to.iloc[a][ok].sort_values(ascending=False).index
    for key, (lo, hi) in MOMO_BANDS.items():
        uni = {a: list(order[a][lo:hi]) for a in ends}
        U = {"avg": [r1((gr[a][uni[a]].mean() - 1) * 100) for a, _ in pts], "cost": MOMO_COST[key]}
        for rule, (skip, back) in MOMO_RULES.items():
            ranked = {a: (c.iloc[a - skip][uni[a]] / c.iloc[a - back][uni[a]] - 1).dropna()
                      .sort_values(ascending=False, kind="stable").index for a in ends}
            for n in MOMO_SIZES:
                res = {}
                for flt in (False, True):
                    w, rets = pd.Series(dtype=float), []
                    for a, _ in pts:
                        on = inv[a] or not flt
                        pick = ranked[a][:n] if on else []
                        new = pd.Series(1 / len(pick), index=pick) if len(pick) else pd.Series(dtype=float)
                        al = new.index.union(w.index)
                        turn = float((new.reindex(al, fill_value=0) - w.reindex(al, fill_value=0)).abs().sum())
                        if len(pick):
                            g = gr[a][pick].fillna(1.0)
                            m = g.mean() - 1
                            w = g / g.sum()
                        else:
                            m, w = MOMO_CASH / 100, pd.Series(dtype=float)
                        rets.append(r1((m - turn * MOMO_COST[key] / 100) * 100))
                    res["f" if flt else "a"] = rets
                ch = [len(set(ranked[a][:n]) - set(ranked[z][:n])) / n for z, a in zip(ends, ends[1:])]
                U.setdefault(rule, {})[str(n)] = {**res, "turn": round(float(np.mean(ch)) * 100, 1) if ch else None}
        out["u"][key] = U
    return out


def momentum_portfolio(p: dict[str, pd.DataFrame], as_of: str, nifty: pd.Series | None = None) -> dict | None:
    out = {"asOf": as_of, "n": MOMO_N, "sizes": MOMO_SIZES, "u": {}}
    try:
        out["fair"] = momo_fair(p, nifty if nifty is not None else pd.Series(dtype=float))
    except Exception as e:
        print(f"  momentum fair history failed: {e}")
    for key, (name, url) in MOMO_UNIVERSES.items():
        try:
            mem = pd.read_csv(io.StringIO(get(url).text))["Symbol"].str.strip().tolist()
            u = _momo_universe(p, mem)
        except Exception as e:
            print(f"  momentum {name} failed: {e}")
            continue
        if u:
            out["u"][key] = {"name": name, **u}
    if not out["u"]:
        return None
    first = out["u"].get("n200") or next(iter(out["u"].values()))
    out.update({k: first[k] for k in ("listed", "members", "rebal", "rules")})
    return out


def _momo_universe(p: dict[str, pd.DataFrame], mem: list[str]) -> dict | None:
    c = p["close"]
    syms = [x for x in mem if x in c.columns]
    c = c[syms].ffill(limit=5)
    idx, last = c.index, len(c.index) - 1
    # Month ends = last session of each completed month (the next session is in another month).
    ends = [k for k in range(len(idx) - 1) if idx[k].month != idx[k + 1].month and k >= 252]
    if not ends:
        return None
    all_ends, ends = ends, ends[-(MOMO_TRACK + 1):]

    def score(i: int, rule: str) -> pd.Series:
        skip, back = MOMO_RULES[rule]
        return ((c.iloc[i - skip] / c.iloc[i - back] - 1) * 100).dropna()

    def ret(a: int, b: int, names) -> pd.Series:
        return ((c.iloc[b][list(names)] / c.iloc[a][list(names)] - 1) * 100).dropna()

    r2 = lambda v: None if pd.isna(v) else round(float(v), 2)
    out = {"listed": len(mem), "members": len(syms), "rebal": str(idx[ends[-1]].date()), "rules": {},
           "byN": {str(n): {} for n in MOMO_SIZES if n != MOMO_N}}
    for rule in MOMO_RULES:
        ranked = {e: score(e, rule).sort_values(ascending=False, kind="stable").index for e in all_ends}
        at = score(ends[-1], rule).sort_values(ascending=False, kind="stable")
        now = score(last, rule)
        rk_now = now.rank(ascending=False, method="first")
        for n in MOMO_SIZES:
            hold = at.iloc[:n]
            top_now = now.nlargest(n)
            since = ret(ends[-1], last, hold.index)
            picks = {e: set(ranked[e][:n]) for e in all_ends}

            def bought(k: str) -> dict:
                # Entry = first month end of the stock's current unbroken run in the portfolio.
                j = len(all_ends) - 1
                while j > 0 and k in picks[all_ends[j - 1]]:
                    j -= 1
                e, px = all_ends[j], c.iloc[all_ends[j]][k]
                return {"bd": str(idx[e].date()), "bp": r2(px), "mo": len(all_ends) - j,
                        "sb": r2((c.iloc[last][k] / px - 1) * 100)}
            track, prev = [], None
            for a, b in zip(ends, ends[1:] + [last]):
                pick = ranked[a][:n]
                pr, br = ret(a, b, pick), ret(a, b, syms)
                track.append({"m": idx[b].strftime("%Y-%m") if b != last else "now",
                              "from": str(idx[a].date()), "to": str(idx[b].date()),
                              "p": r2(pr.mean()), "b": r2(br.mean()),
                              "new": None if prev is None else int(len(set(pick) - set(prev)))})
                prev = pick
            prev_top = set(ranked[ends[-2]][:n]) if len(ends) >= 2 else None
            R = {
                "hold": [{"s": k, "rk": i + 1, "sc": r2(v), "since": r2(since.get(k)),
                          "now": r2(now.get(k)), "rkNow": None if k not in rk_now else int(rk_now[k]),
                          **bought(k)}
                         for i, (k, v) in enumerate(hold.items())],
                "today": [{"s": k, "rk": i + 1, "sc": r2(v)} for i, (k, v) in enumerate(top_now.items())],
                "in": [k for k in top_now.index if k not in hold.index],
                # the trade made at the last month end (vs the month before), for the Telegram reminder
                "rebIn": [] if prev_top is None else [k for k in hold.index if k not in prev_top],
                "rebOut": [] if prev_top is None else [k for k in ranked[ends[-2]][:n] if k not in hold.index],
                "out": [k for k in hold.index if k not in top_now.index],
                "since": r2(since.mean()), "benchSince": r2(ret(ends[-1], last, syms).mean()),
                "track": track,
            }
            if n == MOMO_N:
                out["rules"][rule] = R
            else:
                out["byN"][str(n)][rule] = R
    return out


# Early leaders: a stock coming out of a long base towards (or just through) its old peak, in Stage 2,
# with its RS line at a 1-year high. Catches the start of moves like Laurus Labs 2024-25, before the
# 6-month momentum ranking does. Earnings are not checked (no free source): verify by hand.
EL_MIN_BASE = 378       # sessions since the old peak (~1.5 years)
EL_MIN_DEPTH = 30       # % the stock fell from the old peak during the base
EL_NEAR = 15            # within this % below the old peak ...
EL_MAX_ABOVE = 25       # ... or at most this % above it (later = no longer early)
EL_BO_WINDOW = 60       # a breakout above the old peak counts as fresh for ~3 months


def early_leaders(p: dict[str, pd.DataFrame], nifty: pd.Series, at: int | None = None) -> pd.DataFrame:
    c = p["close"]
    t = len(c) - 1 if at is None else at
    C = c.iloc[:t + 1]
    ma = C.rolling(200, min_periods=200).mean()
    nf = nifty.reindex(C.index).ffill().to_numpy() if len(nifty) else None
    dates = C.index
    rows = {}
    for s in C.columns:
        x = C[s].to_numpy(dtype=float)
        if np.isnan(x[t]) or np.count_nonzero(~np.isnan(x)) < EL_MIN_BASE + 60:
            continue
        old = x[:t + 1 - EL_MIN_BASE]
        if np.all(np.isnan(old)):
            continue
        k = int(np.nanargmax(old))
        peak = old[k]
        before_bo = x[k + 1:t + 1 - EL_BO_WINDOW]
        if len(before_bo) == 0 or np.nanmax(before_bo) > peak:      # already broke out earlier
            continue
        low_i = k + int(np.nanargmin(x[k:t + 1]))
        depth = (x[low_i] / peak - 1) * 100
        vs = (x[t] / peak - 1) * 100
        if depth > -EL_MIN_DEPTH or vs < -EL_NEAR or vs > EL_MAX_ABOVE:
            continue
        m = ma[s].to_numpy()
        if not (x[t] > m[t] and m[t] > m[t - 20]):                   # Stage 2: above a rising 200-day
            continue
        if nf is not None:
            r = x / nf
            if not np.nanmax(r[t - 19:t + 1]) >= np.nanmax(r[max(0, t - 250):t + 1]) * 0.999:
                continue                                            # RS line at a 1-year high (last 20 sessions)
        above = np.where(x[t + 1 - EL_BO_WINDOW:t + 1] > peak)[0]
        bo = dates[t + 1 - EL_BO_WINDOW + above[0]] if len(above) else None
        rows[s] = {"elPeak": round(float(peak), 2), "elPeakD": str(dates[k].date()),
                   "elLow": round(float(x[low_i]), 2), "elLowD": str(dates[low_i].date()),
                   "elDepth": round(float(depth), 1), "elBaseY": round((t - k) / 252, 1),
                   "elVs": round(float(vs), 1), "elBO": str(bo.date()) if bo is not None else None}
    return pd.DataFrame.from_dict(rows, orient="index")


# Per-stock chart data for the dashboard's stock card: ~3 years of daily bars + 50/200-day averages.
# Written to site/hist/ (published with the site, not committed: it would bloat the repository).
HIST_DIR = OUT.parent / "hist"
HIST_BARS = 756


def hist_name(sym: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", lambda m: "_%02X" % ord(m.group()), sym)


def write_hist(p: dict[str, pd.DataFrame], syms: list[str]) -> int:
    HIST_DIR.mkdir(parents=True, exist_ok=True)
    c = p["close"]
    m50, m200 = c.rolling(50, min_periods=50).mean(), c.rolling(200, min_periods=200).mean()
    t0 = c.index[-HIST_BARS] if len(c.index) > HIST_BARS else c.index[0]
    n = 0
    for s in syms:
        df = pd.DataFrame({k: p[k][s] for k in ("open", "high", "low", "close", "volume")})
        df["m50"], df["m200"] = m50[s], m200[s]
        df = df.loc[t0:].dropna(subset=["close"])
        if df.empty:
            continue
        r = lambda col, d=2: [None if pd.isna(v) else round(float(v), d) for v in df[col]]
        o = df["open"].fillna(df["close"])
        out = {"s": s, "t0": str(df.index[0].date()), "d": [(x - df.index[0]).days for x in df.index],
               "o": [round(float(v), 2) for v in o], "h": r("high"), "l": r("low"), "c": r("close"),
               "v": [0 if pd.isna(v) else int(v) for v in df["volume"]], "m50": r("m50"), "m200": r("m200")}
        (HIST_DIR / f"{hist_name(s)}.json").write_text(dumps(out, separators=(",", ":")))
        n += 1
    return n


# --------------------------------------------------------------------------- signal track record
# Every signal the page shows is logged on the day it fires, then scored from later prices:
# return after 5/10/20 sessions, the all-stock median over the same days, and whether the stop
# was hit within 20 sessions. site/data/signals.json keeps the log; outcomes are refreshed daily.
SIG_FILE = OUT / "signals.json"
SIG_GAP = {"el": 250}           # same stock + same signal again within N sessions = not a new signal
SIG_GAP_DEFAULT = 20
SIG_KEEP = 520                  # sessions of history kept
SIG_STOP = 0.08                 # default stop when the signal has none: 8% below entry


def day_events(date: str, close: pd.Series, comp: pd.DataFrame, pat: pd.DataFrame, el: pd.DataFrame) -> list[dict]:
    """Signals firing on one session. comp/pat/el = compass.compute, patterns.scan, early_leaders."""
    ev = []

    def add(s, k, st=None, x=None, e=None):
        e = close.get(s) if e is None or pd.isna(e) else e
        if e is None or not np.isfinite(e) or e <= 0:
            return
        st = float(st) if st is not None and pd.notna(st) and 0 < float(st) < e else e * (1 - SIG_STOP)
        ev.append({"d": date, "s": s, "k": k, "e": round(float(e), 2), "st": round(float(st), 2),
                   **({"x": x} if x else {})})

    for s, r in comp.iterrows():
        if r.get("breakout") == True:  # noqa: E712 (numpy bools)
            add(s, "bo", r.get("stop"))
        if r.get("pause") == True:  # noqa: E712 (numpy bools)
            add(s, "buy", r.get("pauseStop"))
        if r.get("rsNHbp") == True:  # noqa: E712 (numpy bools)
            add(s, "rsnh")
        if r.get("flagBO") == True:  # noqa: E712 (numpy bools)
            add(s, "flag", r.get("flagBOStop"), e=r.get("flagEntry"))
        if r.get("tidBO") == True:  # noqa: E712 (numpy bools)
            add(s, "tid", r.get("tidBOStop"), e=r.get("tidEntry"))
    if "pats" in pat:
        for s, lst in pat["pats"].items():
            b = [x for x in (lst if isinstance(lst, list) else []) if x["s"] == "bo"]
            if b:
                add(s, "pat", b[0]["p"] * (1 - SIG_STOP), b[0]["k"])
    for s, r in el.iterrows():
        add(s, "el")
        if r.get("elBO") == date:
            add(s, "elbo")
    return ev


def sig_merge(log: list[dict], new: list[dict], dates: list[str]) -> list[dict]:
    """Add new events unless the same stock gave the same signal within the gap."""
    pos = {d: i for i, d in enumerate(dates)}
    last, seen = {}, set()
    for e in log:
        key = (e["s"], e["k"])
        last[key] = max(last.get(key, -1), pos.get(e["d"], -1))
        seen.add((e["d"], e["s"], e["k"]))
    for e in sorted(new, key=lambda e: e["d"]):
        key, i = (e["s"], e["k"]), pos.get(e["d"], -1)
        if (e["d"], e["s"], e["k"]) in seen:
            continue
        if key in last and 0 <= i - last[key] < SIG_GAP.get(e["k"], SIG_GAP_DEFAULT):
            continue
        log.append(e)
        last[key] = i
        seen.add((e["d"], e["s"], e["k"]))
    return log


def sig_outcomes(log: list[dict], p: dict[str, pd.DataFrame]) -> list[dict]:
    """Fill r5/r10/r20 (%), b5/b10/b20 (all-stock median over the same sessions, %), hit (daily low
    touched the stop within 20 sessions), mx (best high within 20 sessions, %), now (% to the latest
    close) and n (sessions since the signal)."""
    c = p["close"].ffill()
    dates = [d.strftime("%Y-%m-%d") for d in c.index]
    pos = {d: i for i, d in enumerate(dates)}
    C = c.to_numpy(float)
    L, H = p["low"].reindex_like(c).to_numpy(float), p["high"].reindex_like(c).to_numpy(float)
    T = len(dates) - 1
    bench = {}
    for n in (5, 10, 20):
        with np.errstate(all="ignore"):
            med = np.nanmedian(C[n:] / C[:-n] - 1, axis=1) * 100
        bench[n] = np.concatenate([med, np.full(n, np.nan)])
    col = {s: j for j, s in enumerate(c.columns)}
    out = []
    for e in log:
        i, j = pos.get(e["d"]), col.get(e["s"])
        e = {k: v for k, v in e.items() if k in ("d", "s", "k", "e", "st", "x")}
        if i is None or j is None:
            out.append(e)
            continue
        e["n"] = T - i
        if np.isfinite(C[T, j]):
            e["now"] = round((C[T, j] / e["e"] - 1) * 100, 1)
        for n in (5, 10, 20):
            if i + n <= T and np.isfinite(C[i + n, j]):
                e[f"r{n}"] = round((C[i + n, j] / e["e"] - 1) * 100, 1)
                if np.isfinite(bench[n][i]):
                    e[f"b{n}"] = round(float(bench[n][i]), 1)
        if i < T:
            lw, hw = L[i + 1:i + 21, j], H[i + 1:i + 21, j]
            e["hit"] = bool(np.isfinite(lw).any() and np.nanmin(lw) <= e["st"])
            if np.isfinite(hw).any():
                e["mx"] = round((np.nanmax(hw) / e["e"] - 1) * 100, 1)
        out.append(e)
    return out


def flag_history(p, dates: list[str], kind: str = "flag") -> list[dict]:
    """Daily-flag ("flag") or tight-inside-day ("tid") triggers on past sessions (same rules as today's scan)."""
    fl = compass.daily_flags(*(p[k] for k in ("open", "high", "low", "close", "volume")))
    if kind == "tid":
        fl = {"trig": fl["tidTrig"], "entry": fl["tidEntry"], "stop": fl["tidStop"]}
    idx = [d.strftime("%Y-%m-%d") for d in p["close"].index]
    want = set(dates)
    ev = []
    for i, d in enumerate(idx):
        if d not in want:
            continue
        row = fl["trig"].iloc[i]
        for s in row.index[row.to_numpy(bool)]:
            e, st = fl["entry"].iat[i, fl["entry"].columns.get_loc(s)], fl["stop"].iat[i, fl["stop"].columns.get_loc(s)]
            if np.isfinite(e) and np.isfinite(st) and 0 < st < e:
                ev.append({"d": d, "s": s, "k": kind, "e": round(float(e), 2), "st": round(float(st), 2)})
    return ev


def update_signals(p, comp, pat, el, as_of: str) -> dict:
    try:
        log = json.loads(SIG_FILE.read_text(encoding="utf-8"))["ev"]
    except Exception:
        log = []
    dates = [d.strftime("%Y-%m-%d") for d in p["close"].index]
    log = [e for e in log if e["d"] != as_of]          # a rerun of the same day replaces that day
    for k in ("flag", "tid"):                           # one-time backfill of the swing triggers
        if not any(e["k"] == k for e in log):
            log = sig_merge(log, flag_history(p, dates[-251:-1], k), dates)
    log = sig_merge(log, day_events(as_of, p["close"].iloc[-1], comp, pat, el), dates)
    keep = dates[-SIG_KEEP] if len(dates) > SIG_KEEP else ""
    log = sorted((e for e in log if e["d"] >= keep), key=lambda e: (e["d"], e["k"], e["s"]))
    res = {"asOf": as_of, "stop": SIG_STOP, "gap": SIG_GAP_DEFAULT, "ev": sig_outcomes(log, p)}
    SIG_FILE.write_text(dumps(res, separators=(",", ":")))
    return res


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    print("Universe...")
    uni = get_universe()
    print(f"  {int((uni['exch'] == 'NSE').sum())} NSE EQ-series stocks + {int((uni['exch'] == 'BSE').sum())} BSE-only candidates")
    print("Prices...")
    yahoo = dict(zip(uni["symbol"], uni["yahoo"]))
    bse_codes = {s: c for s, c, e in zip(uni["symbol"], uni["bse"], uni["exch"]) if e == "BSE" and isinstance(c, str)}
    p = get_prices(yahoo, bse_codes)
    print(f"  {p['close'].shape[1]} with prices x {p['close'].shape[0]} sessions, "
          f"last {p['close'].index[-1].date()}")
    # Before 16:00 IST today's bar is still forming (NSE closes 15:30): leave it out.
    ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    if p["close"].index[-1].date() == ist.date() and ist.hour < 16:
        p = {k: v.iloc[:-1] for k, v in p.items()}
        print(f"  market day not final yet ({ist:%H:%M} IST): using the close of {p['close'].index[-1].date()}")
    # An incomplete latest day (Yahoo sometimes serves partial data at night) is left out.
    have = p["close"].notna().sum(axis=1)
    print(f"  stocks priced: {int(have.iloc[-1])} on {p['close'].index[-1].date()}, "
          f"{int(have.iloc[-2])} on {p['close'].index[-2].date()}")
    if have.iloc[-1] < 0.9 * have.iloc[-2]:
        p = {k: v.iloc[:-1] for k, v in p.items()}
        print(f"  latest day incomplete: using the close of {p['close'].index[-1].date()}")
    p, adjusted = clean_prices(p)

    list_syms = liquid(p, LIST_MIN_CR)
    breadth_syms = liquid(p, BREADTH_MIN_CR)
    bse_set = set(uni.loc[uni["exch"] == "BSE", "symbol"])
    print(f"  liquid: {len(breadth_syms)} for breadth ({len(bse_set & set(breadth_syms))} BSE-only), "
          f"{len(list_syms)} for RS and lists ({len(bse_set & set(list_syms))} BSE-only)")

    print("Industries...")
    fallback = uni.set_index("symbol")["sector"]
    ind = get_industries(list_syms, fallback, yahoo).replace(INDUSTRY_NAMES)
    try:   # NSE's PSU Bank index decides which banks are public sector
        psu = set(pd.read_csv(io.StringIO(get(PSU_BANKS).text))["Symbol"].str.strip())
        ind[(ind == "Banks - Private") & ind.index.isin(list(psu))] = "Banks - PSU"
    except Exception as e:
        print(f"  PSU bank list unavailable: {e}")
    uni = uni.set_index("symbol").assign(industry=ind).reset_index()

    breadth = build_breadth({k: v[breadth_syms] for k, v in p.items()})
    stocks = build_stocks({k: v[list_syms] for k, v in p.items()}, uni, set(breadth_syms))
    inds = build_industries(stocks)
    print("All-time highs...")
    stocks = stocks.merge(ath_fields({k: v[list_syms] for k, v in p.items()}, yahoo),
                          left_on="symbol", right_index=True, how="left")

    print("Momentum Compass...")
    bench21 = bench_return(p["close"].index)
    nifty = nifty_history()
    comp = compass.compute({k: v[list_syms] for k, v in p.items()}, nifty, bench21)
    # Nifty close per session, for the dashboard's "what happened next" breadth-zone history.
    breadth["nifty"] = nifty.reindex(breadth.index).ffill(limit=3).round(2) if len(nifty) else np.nan
    phase_df, phase = market_phase(nifty[nifty.index <= p["close"].index[-1]],
                                   p["close"][breadth_syms], p["volume"][breadth_syms])
    if phase_df is not None:
        breadth = breadth.join(phase_df.reindex(breadth.index))
        print(f"  Market phase: {phase['name']} since {phase['since']}, {len(phase['dd'])} distribution days")
    stocks = stocks.merge(comp.reset_index(), on="symbol", how="left")
    print("Early leaders...")
    el = early_leaders({k: v[list_syms] for k, v in p.items()}, nifty)
    if len(el):
        stocks = stocks.merge(el, left_on="symbol", right_index=True, how="left")
    print(f"  {len(el)} early leaders, {int(el['elBO'].notna().sum()) if len(el) else 0} broke out")
    print("Chart patterns...")
    pat = patterns.scan({k: v[list_syms] for k, v in p.items()})
    stocks = stocks.merge(pat.reset_index(), on="symbol", how="left")
    stocks["pats"] = stocks["pats"].apply(lambda x: x if isinstance(x, list) else [])
    pc = {k: 0 for k in patterns.NAMES}
    near = dict(pc)
    pbo = pz = 0
    for lst in stocks["pats"]:
        for x in lst:
            pc[x["k"]] += 1
            near[x["k"]] += x["x"] >= -10
            pbo += x["s"] == "bo"
            pz += x["s"] == "z"
    cs = {"bench": "Nifty MidSmallcap 400", "benchRet21": bench21, "strong": compass.STRONG,
          "favourable": compass.FAVOURABLE,
          "stage2": int(comp["stage2"].sum()), "scored": int(len(comp)),
          "setups": int(comp["setup"].sum()), "breakouts": int(comp["breakout"].sum()),
          "pauses": int(comp["pause"].sum()), "rsNH": int(comp["rsNH"].sum()),
          "flags": int(comp["flag"].sum()), "flagBO": int(comp["flagBO"].sum()),
          "tids": int(comp["tid"].sum()), "tidBO": int(comp["tidBO"].sum()),
          "wTight": int(comp["wTight"].sum()), "rsNL": int(comp["rsNL"].sum()),
          "early": int(len(el)), "pocket": int(pat["pocket"].sum()), "patterns": pc, "patternsNear": near,
          "patternBO": pbo, "patternZone": pz, "patternNames": patterns.NAMES,
          "strongCount": int((comp["score"] >= compass.STRONG).sum()),
          "favCount": int(((comp["score"] >= compass.FAVOURABLE) & (comp["score"] < compass.STRONG)).sum())}
    print(f"  {cs}")

    as_of = p["close"].index[-1]
    print("Indices...")
    idx = get_indices(as_of)

    bo = breadth.reset_index().rename(columns={"index": "date", "Date": "date"})
    bo["date"] = bo["date"].dt.strftime("%Y-%m-%d")
    meta = {
        "asOf": bo["date"].iloc[-1],
        "built": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "breadthStocks": len(breadth_syms), "listStocks": int(len(stocks)),
        "bseBreadth": len(bse_set & set(breadth_syms)), "bseList": int((stocks["exch"] == "BSE").sum()),
        "rated": int(stocks["rs"].notna().sum()),
        "breadthMinCr": BREADTH_MIN_CR, "listMinCr": LIST_MIN_CR,
        "lookbacks": LOOKBACKS, "thresholds": THRESHOLDS,
        "adjusted": [e for e in adjusted if e["symbol"] in set(list_syms)],
        "compass": cs,
        "phase": phase,
    }
    # Never replace newer published data with older data. A late or night-time run can get an
    # incomplete latest day from Yahoo; that day is then dropped and the build ends a day early.
    try:
        published = json.loads((OUT / "breadth.json").read_text(encoding="utf-8"))["meta"]["asOf"]
    except Exception:
        published = None
    if published and meta["asOf"] < published:
        print(f"NOT updating: this run's data ends {meta['asOf']}, older than the published "
              f"{published} (incomplete prices from Yahoo). Keeping the published data.")
        return
    (OUT / "breadth.json").write_text(dumps(
        {"meta": meta, "indices": idx, "days": to_records(bo)}, separators=(",", ":")))
    (OUT / "stocks.json").write_text(dumps(
        {"meta": meta, "stocks": to_records(stocks), "industries": to_records(inds)},
        separators=(",", ":")))
    try:
        print(f"  chart files: {write_hist({k: v[list_syms] for k, v in p.items()}, list_syms)}")
    except Exception as e:                       # charts are optional: never block the site
        print(f"  chart files failed: {e}")
    try:
        sg = update_signals({k: v[list_syms] for k, v in p.items()}, comp, pat, el, meta["asOf"])
        print(f"  signal log: {len(sg['ev'])} signals, {sum(e['d'] == meta['asOf'] for e in sg['ev'])} new today")
    except Exception as e:                       # optional panel: never block the site
        print(f"  signal log failed: {e}")
    try:
        mp = momentum_portfolio(p, meta["asOf"], nifty)
        if mp:
            (OUT / "momentum.json").write_text(dumps(mp, separators=(",", ":")))
            print(f"  momentum portfolio: rebalance {mp['rebal']}, " + ", ".join(
                f"{u['name']} {u['members']}/{u['listed']} in/out {len(u['rules']['r6']['in'])}/{len(u['rules']['r6']['out'])}"
                for u in mp["u"].values()))
    except Exception as e:                       # optional panel: never block the site
        print(f"  momentum portfolio failed: {e}")
    try:
        build_refs({k: v[list_syms] for k, v in p.items()}, stocks, uni, meta["asOf"])
    except Exception as e:                       # the live version is optional: never block the site
        print(f"  live reference file not written: {e}")
    L = bo.iloc[-1]
    print(f"Done. {meta['asOf']}: {L['read']}, {L['pct50']}% above 50-day, 1M highs {L['nh1m']} / "
          f"lows {L['nl1m']}, up/down 4% {L['up4']}/{L['dn4']}; {len(inds)} industries; "
          f"Nifty {idx.get('nifty')}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        traceback.print_exc()
        # Also as a run annotation, which can be read without signing in to GitHub
        at = " < ".join(f"{f.name}:{f.lineno}" for f in reversed(traceback.extract_tb(e.__traceback__)[-4:]))
        print(f"::warning title=build.py crashed::{type(e).__name__}: {str(e)[:300]} at {at}".replace("\n", " "))
        sys.exit(1)
