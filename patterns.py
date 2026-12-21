"""Chart-pattern recognition on daily bars, evaluated for every listed stock on the latest session.

From the user's TradingView indicator ("DV Momentum Compass", Chart Pattern Recognition, after
Fred6724, MPL 2.0): base / consolidation, flat base, cup (two bugs fixed: an unused shape test
and a wrong loop range), double bottom, and the breakout with its trade boxes.
Added (not in the indicator): cup with handle, VCP, high tight flag, IPO base, pocket pivot.

Each pattern gets a pivot (buy point). Trade levels follow the indicator's boxes:
buy zone pivot..+5%, stop -8% (box -5%..-8%), target +20%..+25%.
Status: "f" forming (below pivot), "bo" broke out today (high above pivot), "z" broke out in the
last 4 sessions and still in the buy zone (close pivot..+5%, never 8% below pivot since).
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view

BASE_MAX_BARS = 325      # 65 weeks
BASE_MIN_BARS = 25       # 5 weeks
BASE_MAX_DEPTH = 0.50
FLAT_MAX_DEPTH = 0.15
CUP_MID_SHARE = 0.85      # share of the cup's middle closes that must sit below its midpoint
CUP_MIN_BARS = 30         # 6 weeks
PIVOT_STRENGTH = 9       # swing points for double bottoms, as the indicator
ZONE = 0.05
STOP = 0.08
LOOKBACK = 430           # bars kept per stock (65 weeks of base + the prior leg up)

NAMES = {"cwh": "Cup with handle", "cup": "Cup", "db": "Double bottom", "flat": "Flat base",
         "base": "Consolidation", "vcp": "VCP", "htf": "High tight flag", "ipo": "IPO base"}


def pivots(a: np.ndarray, k: int, high: bool) -> np.ndarray:
    out = np.zeros(len(a), bool)
    if len(a) >= 2 * k + 1:
        w = sliding_window_view(a, 2 * k + 1)
        m = np.nanmax(w, 1) if high else np.nanmin(w, 1)
        out[k:len(a) - k] = a[k:len(a) - k] == m
    return out


# ------------------------------------------------------------------ indicator patterns

def base_at(h, l, t):
    """Base in progress at bar t (indicator rules): starts at the highest high of the last 65 weeks,
    at least 5 weeks ago, after a 20%+ leg up, no deeper than 50%."""
    ws = max(0, t - BASE_MAX_BARS)
    if t - ws < BASE_MIN_BARS + 1:
        return None
    seg = h[ws:t]
    if np.isnan(seg).all():
        return None
    s = ws + int(np.nanargmax(seg))
    if s > t - BASE_MIN_BARS:
        return None
    top = h[s]
    if top < np.nanmax(h[max(0, s - 24):s + 1]):           # highest of the 50 bars around it
        return None
    if top < 1.2 * np.nanmin(l[max(0, s - 77):s + 1]):      # prior leg up of 20%+
        return None
    lo_rel = int(np.nanargmin(l[s:t + 1]))
    low = l[s + lo_rel]
    depth = (top - low) / top
    if depth > BASE_MAX_DEPTH:
        return None
    return {"s": s, "top": top, "low": low, "li": s + lo_rel, "depth": depth, "bars": t - s}


def cup_at(c, h, l, t, b):
    """Cup inside base b: 6+ weeks (30 bars), 8-50% deep, price back in the upper half, and a rounded
    'U': most early closes above the midpoint, CUP_MID_SHARE of the middle closes below it, low in the middle."""
    s, top, low, li, n = b["s"], b["top"], b["low"], b["li"], b["bars"]
    if n < CUP_MIN_BARS or not (0.08 <= b["depth"] <= 0.50):
        return False
    mid = low + (top - low) * 0.5
    if h[t] < mid:
        return False
    cl = c[s:t + 1]
    third, fourth = n // 3, n // 4
    left3, mid3 = cl[:third], cl[third:2 * third]
    left4, mid4 = cl[:fourth], cl[fourth:3 * fourth]
    by_third = np.mean(left3 >= mid) >= 0.3 and np.mean(mid3 <= mid) >= CUP_MID_SHARE
    by_fourth = np.mean(left4 >= mid) >= 0.3 and np.mean(mid4 <= mid) >= CUP_MID_SHARE
    rounded = s + 0.15 * n <= li <= s + 0.85 * n
    return bool((by_third or by_fourth) and rounded)


def inner_cup_at(c, h, l, t, after):
    """Largest cup that started after bar `after` (the main base's high)."""
    for s in range(after + 1, t - CUP_MIN_BARS + 1):
        top = h[s]
        if not top >= np.nanmax(h[s:t]) or top < np.nanmax(h[max(0, s - 24):s + 1]):
            continue
        if top < 1.2 * np.nanmin(l[max(0, s - 77):s + 1]):
            continue
        li = s + int(np.nanargmin(l[s:t + 1]))
        b = {"s": s, "top": top, "low": l[li], "li": li, "depth": (top - l[li]) / top, "bars": t - s}
        if cup_at(c, h, l, t, b):
            return b
    return None


def handle_at(h, l, v, t, b):
    """Handle on a cup: right-side peak in the top quarter of the cup at least 5 bars ago, then a
    pullback of at most 15% that holds the upper half, 1-6 weeks long, on lighter volume."""
    s, top, low, li = b["s"], b["top"], b["low"], b["li"]
    if t - 5 <= li:
        return None
    r = li + int(np.nanargmax(h[li:t - 4]))
    hr = h[r]
    if hr < top - 0.25 * (top - low) or t - r > 30:
        return None
    if np.nanmax(h[r + 1:t]) > hr if t > r + 1 else False:
        return None
    hl = np.nanmin(l[r:t + 1])
    depth = (hr - hl) / hr
    if depth > 0.15 or hl < low + 0.5 * (top - low):
        return None
    if np.nanmean(v[r:t + 1]) >= np.nanmean(v[max(0, t - 50):t + 1]):
        return None
    return {"pivot": hr, "depth": depth, "bars": t - r, "r": r, "hli": r + int(np.nanargmin(l[r:t + 1]))}


def double_bottom_at(h, l, t, b, ph, pl):
    """Indicator's double bottom: base high P1, low L1, middle peak P2 (buy point), lower low L2."""
    s = b["s"]
    highs = [i for i in np.flatnonzero(ph[:t - PIVOT_STRENGTH + 1]) if i >= s]
    lows = [i for i in np.flatnonzero(pl[:t - PIVOT_STRENGTH + 1]) if i > s]
    if len(highs) < 2 or len(lows) < 2 or highs[0] != s:
        return None
    p1, p2 = highs[-2], highs[-1]
    l1, l2 = lows[-2], lows[-1]
    if not (p1 < l1 < p2 < l2) or p1 != s:
        return None
    H1, H2, L1, L2 = h[p1], h[p2], l[l1], l[l2]
    ok = (H1 > H2 and L1 * 0.97 > L2 and L1 < H2
          and L2 >= (1 - 0.5) * H1 and L2 <= 0.9 * H1
          and (H1 - L2) * 0.6 + L2 <= H2 and (H1 - L2) * 0.95 + L2 >= H2
          and (H1 - L1) / (H2 - L2) >= 0.70 and (H1 - L1) / 2 + L1 <= H2
          and l2 - p1 <= 100
          and (p2 - p1) * 2 >= (t - p2) and (p2 - p1) <= (t - p2) * 2
          and l1 - p1 <= 2 * (p2 - l1) and p2 - l1 <= 2 * (l1 - p1)
          and l2 - p2 <= 2 * (p2 - l1) and l2 - p2 >= 0.5 * (p2 - l1))
    no_break = t <= l2 or np.nanmax(h[l2:t]) <= H2          # not above the middle peak before today
    if not (ok and no_break) or np.nanmin(l[l2:t + 1]) < L2:
        return None
    return {"pivot": H2, "depth": (H1 - L2) / H1, "bars": t - p1, "pts": [p1, l1, p2, l2]}


# ------------------------------------------------------------------ added patterns

def vcp_at(c, h, l, v, t, sma50, sma200, sma200_ago):
    """Volatility contraction: from the high of the last ~26 weeks, 2-6 pullbacks each shallower than
    the one before (first 10-40%, last 10% or less), volume drying up, in an uptrend."""
    if not (c[t] > sma50 > sma200 and sma200 > sma200_ago):
        return None
    ws = max(0, t - 130)
    s = ws + int(np.nanargmax(h[ws:t]))
    if s > t - 25:                                          # at least 5 weeks
        return None
    ph = pivots(h[s:t + 1], 3, True)
    highs = [s + i for i in np.flatnonzero(ph) if s + i <= t - 3]
    if not highs or highs[0] != s:
        highs = [s] + [x for x in highs if x > s]
    segs, depths, lows = [], [], []
    for i, hi in enumerate(highs):
        end = highs[i + 1] if i + 1 < len(highs) else t + 1
        if end - hi < 5:                                    # each pullback at least a week
            continue
        lo = np.nanmin(l[hi:end])
        segs.append(hi)
        lows.append(hi + int(np.nanargmin(l[hi:end])))
        depths.append((h[hi] - lo) / h[hi])
    if not (2 <= len(depths) <= 6):
        return None
    if not all(depths[i + 1] < depths[i] for i in range(len(depths) - 1)):
        return None
    if not (0.10 <= depths[0] <= 0.40 and depths[-1] <= 0.10):
        return None
    pivot = h[segs[-1]]
    if t > segs[-1] + 1 and np.nanmax(h[segs[-1] + 1:t]) > pivot:
        return None
    if np.nanmean(v[t - 9:t + 1]) >= np.nanmean(v[max(0, t - 50):t + 1]):
        return None
    zz = [p for a, b in zip(segs, lows) for p in ((a, h[a]), (b, l[b]))]
    return {"pivot": pivot, "depth": depths[0], "bars": t - s, "n": len(depths), "zz": zz}


def htf_at(h, l, t):
    """High tight flag: up 90%+ within 8 weeks, then a 2-5 week flag no deeper than 25%."""
    for back in range(10, 26):                              # flag of 2-5 weeks
        p = t - back
        if p < 40:
            break
        if h[p] < np.nanmax(h[p - 40:p + 1]):
            continue
        gain = h[p] / np.nanmin(l[p - 40:p + 1]) - 1
        if gain < 0.90:
            continue
        if t > p + 1 and np.nanmax(h[p + 1:t]) > h[p]:
            continue
        depth = (h[p] - np.nanmin(l[p:t + 1])) / h[p]
        if depth <= 0.25:
            ps = p - 40 + int(np.nanargmin(l[p - 40:p + 1]))
            fl = p + int(np.nanargmin(l[p:t + 1]))
            return {"pivot": h[p], "depth": depth, "bars": back, "gain": gain,
                    "zz": [(ps, l[ps]), (p, h[p]), (fl, l[fl])]}
    return None


def ipo_base_at(h, l, t, first):
    """First base after listing: listed under a year, high at least 3 weeks old, no deeper than 40%."""
    if t - first > 250 or t - first < 15:
        return None
    s = first + int(np.nanargmax(h[first:t]))
    if t - s < 15:
        return None
    depth = (h[s] - np.nanmin(l[s:t + 1])) / h[s]
    if depth > 0.40:
        return None
    return {"pivot": h[s], "depth": depth, "bars": t - s, "s": s, "low": float(np.nanmin(l[s:t + 1]))}


def pocket_pivot(c, l, v, t, sma10, sma50):
    """Up day on volume above every down day's volume of the previous 10 sessions, coming off the
    10- or 50-day average, in an uptrend and not extended."""
    if t < 12 or not (c[t] > c[t - 1] and c[t] > sma50 and c[t] / sma50 - 1 <= 0.20):
        return False
    if not (sma10 <= c[t] <= sma10 * 1.05):                 # above the 10-day, not more than 5% above it
        return False
    prev = range(t - 10, t)
    down = [v[i] for i in prev if c[i] < c[i - 1]]
    if not down or v[t] <= max(down):
        return False
    return bool(l[t] <= sma10 * 1.01 or abs(l[t] / sma50 - 1) <= 0.02)   # came off the 10- or 50-day


# ------------------------------------------------------------------ per stock

def patterns_at(c, h, l, v, t, ph, pl, first, sma):
    """All patterns whose pivot is live at bar t: {code: (pivot, depth, bars, geo)}. geo = points to draw
    the pattern, as bar indices: u = cup curve [left lip, low, right lip], z = polyline, box = [start, end,
    top, low], pv = [bar where the pivot line starts, pivot]."""
    out = {}
    b = base_at(h, l, t)
    cup = b if b and cup_at(c, h, l, t, b) else None
    db = double_bottom_at(h, l, t, b, ph, pl) if b and not cup else None
    if not cup and not db and (b is None or b["depth"] > FLAT_MAX_DEPTH):
        ws = max(0, t - BASE_MAX_BARS)                      # a newer, smaller cup inside an old base
        if t - ws > CUP_MIN_BARS and not np.isnan(h[ws:t]).all():
            cup = inner_cup_at(c, h, l, t, ws + int(np.nanargmax(h[ws:t])))
    now = [t, c[t]]
    if cup:
        cs, li, top, low = cup["s"], cup["li"], cup["top"], cup["low"]
        hd = handle_at(h, l, v, t, cup)
        if hd:
            r = hd["r"]
            out["cwh"] = (hd["pivot"], cup["depth"], cup["bars"],
                          {"u": [[cs, top], [li, low], [r, h[r]]],
                           "z": [[r, h[r]], [hd["hli"], l[hd["hli"]]], now], "pv": [r, hd["pivot"]]})
        else:
            r = li + int(np.nanargmax(h[li:t + 1]))
            out["cup"] = (top, cup["depth"], cup["bars"],
                          {"u": [[cs, top], [li, low], [r, h[r]]], "pv": [cs, top]})
    elif db:
        p1, l1, p2, l2 = db["pts"]
        out["db"] = (db["pivot"], db["depth"], db["bars"],
                     {"z": [[p1, h[p1]], [l1, l[l1]], [p2, h[p2]], [l2, l[l2]], now], "pv": [p2, db["pivot"]]})
    elif b:
        out["flat" if b["depth"] <= FLAT_MAX_DEPTH else "base"] = (
            b["top"], b["depth"], b["bars"], {"box": [b["s"], t, b["top"], b["low"]], "pv": [b["s"], b["top"]]})
    vc = vcp_at(c, h, l, v, t, sma["50"][t], sma["200"][t], sma["200"][max(0, t - 20)])
    if vc:
        out["vcp"] = (vc["pivot"], vc["depth"], vc["bars"],
                      {"z": [list(x) for x in vc["zz"]] + [now], "pv": [vc["zz"][-2][0], vc["pivot"]]})
    hf = htf_at(h, l, t)
    if hf:
        out["htf"] = (hf["pivot"], hf["depth"], hf["bars"],
                      {"z": [list(x) for x in hf["zz"]] + [now], "pv": [hf["zz"][1][0], hf["pivot"]]})
    ip = ipo_base_at(h, l, t, first)
    if ip:
        out["ipo"] = (ip["pivot"], ip["depth"], ip["bars"],
                      {"box": [ip["s"], t, ip["pivot"], ip["low"]], "pv": [ip["s"], ip["pivot"]]})
    return out


def _geo(g: dict, dates) -> dict:
    """Bar indices -> dates (YYYY-MM-DD), prices to 2 decimals, for the stock card chart."""
    d = lambda i: dates[int(i)] if dates is not None else int(i)
    pt = lambda x: [d(x[0]), round(float(x[1]), 2)]
    out = {}
    for k, v in g.items():
        if k in ("u", "z"):
            out[k] = [pt(x) for x in v]
        elif k == "box":
            out[k] = [d(v[0]), d(v[1]), round(float(v[2]), 2), round(float(v[3]), 2)]
        elif k == "pv":
            out[k] = pt(v)
    return out


def scan_stock(c, h, l, v, dates=None):
    n = len(c)
    if n < 40:
        return [], False
    first = int(np.argmax(~np.isnan(c)))
    s10 = pd.Series(c).rolling(10).mean().to_numpy()
    s50 = pd.Series(c).rolling(50).mean().to_numpy()
    s200 = pd.Series(c).rolling(200, min_periods=120).mean().to_numpy()
    sma = {"10": s10, "50": s50, "200": s200}
    ph, pl = pivots(h, PIVOT_STRENGTH, True), pivots(l, PIVOT_STRENGTH, False)
    vavg = pd.Series(v).rolling(50).mean().to_numpy()      # NaN until 50 sessions: test with > 0
    T = n - 1
    found = {}
    for code, (piv, depth, bars, geo) in patterns_at(c, h, l, v, T, ph, pl, first, sma).items():
        found[code] = {"k": code, "p": round(float(piv), 2), "d": round(100 * float(depth), 1),
                       "w": round(float(bars) / 5, 1), "s": "bo" if h[T] > piv else "f",
                       "x": round(100 * float(c[T] / piv - 1), 1),
                       "vx": round(float(v[T] / vavg[T]), 1) if h[T] > piv and vavg[T] > 0 else None,
                       "g": _geo(geo, dates)}
    # breakouts in the last 4 sessions that are still in the buy zone
    for back in range(1, 5):
        t = T - back
        if t < 40:
            break
        for code, (piv, depth, bars, geo) in patterns_at(c, h, l, v, t, ph, pl, first, sma).items():
            if code in found or not h[t] > piv:
                continue
            if piv <= c[T] <= piv * (1 + ZONE) and np.nanmin(l[t:T + 1]) > piv * (1 - STOP):
                found[code] = {"k": code, "p": round(float(piv), 2), "d": round(100 * float(depth), 1),
                               "w": round(float(bars) / 5, 1), "s": "z", "ago": back,
                               "x": round(100 * float(c[T] / piv - 1), 1),
                               "vx": round(float(v[t] / vavg[t]), 1) if vavg[t] > 0 else None,
                               "g": _geo(geo, dates)}
    if "cwh" in found:                                      # a cup with handle replaces the plain cup
        found.pop("cup", None)
    pocket = pocket_pivot(c, l, v, T, s10[T], s50[T]) if not np.isnan(s50[T]) else False
    order = ["cwh", "cup", "db", "flat", "base", "vcp", "htf", "ipo"]
    return [found[k] for k in order if k in found], bool(pocket)


def scan(p: dict[str, pd.DataFrame]) -> pd.DataFrame:
    c, h, l, v = (p[k] for k in ("close", "high", "low", "volume"))
    rows = []
    for s in c.columns:
        cs = c[s].iloc[-LOOKBACK:]
        valid = cs.notna()
        if valid.sum() < 40:
            continue
        idx = cs.index[valid.to_numpy().argmax():]           # from the first traded day in the window
        arr = lambda f: f[s].reindex(idx).ffill().to_numpy(float)
        cc, hh, ll, vv = arr(c), arr(h), arr(l), np.nan_to_num(v[s].reindex(idx).to_numpy(float))
        pats, pocket = scan_stock(cc, hh, ll, vv, [d.strftime("%Y-%m-%d") for d in idx])
        rows.append({"symbol": s, "pats": pats, "pocket": pocket})
    return pd.DataFrame(rows).set_index("symbol")
