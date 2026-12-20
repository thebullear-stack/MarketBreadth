"""Momentum Compass: the technical part of the user's TradingView indicator "DV Momentum Compass",
evaluated for every listed stock on the latest session.

Ported from Pine Script v5 (Mozilla Public License 2.0). RS Stage logic from "Stage Analysis" by
thebearfib; RS line idea from Fred6724's RS Rating script. Valuation and earnings rows are not
ported: they need company financials, which this site has no free source for.

Scorecard (9 technical checks, each pass = 1 point):
  momentum   RSI(14) >= 55
  contract   last 3 close-to-close moves < 2%, 10-day base depth <= 10%, ATR(5) < ATR(20)
  align      close above its 50-period SMA on daily, weekly and monthly bars
  outperf    21-day return beats the benchmark (Nifty MidSmallcap 400)
  inst       at least one "institutional candle" in 20 days: volume > 2x 50-day average,
             gain >= 3%, close in the top 40% of the day's range
  stExt      NOT more than 8% above the 21-day EMA
  ltExt      NOT more than 50% above the 200-day SMA
  stage2     weekly close > 30-week SMA, 30-week SMA rising over 4 weeks, 10-week SMA > 30-week SMA
  dow        weekly swing highs and lows both rising (3-bar swings) and close above the last swing low
Signals on the latest session: contraction setup, contraction breakout (BO), tight-pause arrow,
RS line new high (and before price), 3 weeks tight.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

STRONG = 8          # of 9: "Strongly favourable"  (indicator: 9 of 11)
FAVOURABLE = 6      # of 9: "Favourable"           (indicator: 7 of 11)
CHECKS = ["momentum", "contract", "align", "outperf", "inst", "stExt", "ltExt", "stage2", "dow"]


def rma(x: pd.DataFrame, n: int) -> pd.DataFrame:          # Wilder smoothing, as Pine ta.rma
    return x.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def ema(x, n):
    return x.ewm(span=n, adjust=False, min_periods=n).mean()


def atr(h, l, c, n):
    prev = c.shift(1)
    tr = np.maximum(h - l, np.maximum((h - prev).abs(), (l - prev).abs()))
    return rma(tr, n)


def rsi(c, n=14):
    d = c.diff()
    up, dn = rma(d.clip(lower=0), n), rma(-d.clip(upper=0), n)
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def weekly(o, h, l, c, rule="W-FRI"):
    return (o.resample(rule).first(), h.resample(rule).max(), l.resample(rule).min(),
            c.resample(rule).last())


def last_two_pivots(x: np.ndarray, k: int, high: bool) -> tuple[float, float]:
    """Most recent two confirmed swing points (k bars each side), newest first."""
    out = []
    for i in range(len(x) - 1 - k, k - 1, -1):
        w = x[i - k:i + k + 1]
        if np.isnan(x[i]) or np.isnan(w).any():
            continue
        if (x[i] == w.max()) if high else (x[i] == w.min()):
            out.append(x[i])
            if len(out) == 2:
                break
    return (out + [np.nan, np.nan])[0], (out + [np.nan, np.nan])[1]


def rs_stage(rs: pd.Series, o: pd.Series, c: pd.Series) -> int:
    e = {n: ema(rs, n).iloc[-1] for n in (21, 42, 63, 72, 84, 126)}
    r, e126 = rs.iloc[-1], ema(c, 126).iloc[-1]
    op, cl = o.iloc[-1], c.iloc[-1]
    if any(np.isnan(v) for v in (*e.values(), r, e126)):
        return 0
    if r >= e[84] and r < e[126]:
        return 1
    if (r < e[42] and r >= e[72] and r >= e[84] and r >= e[126] and (e[42] > e[63] or r < e[63])
            and e[63] > e[126] and cl >= e126):
        return 3
    if r >= e[126] and cl >= e126 and (e[21] >= e[42] or e[42] >= e[63]):
        return 2
    if (r < e[63] and r < e[126]) or (e[63] < e[126] and r < e[126]):
        return 4
    if (op >= e126 or cl >= e126) and r >= e[72] and r < e[126]:
        return 1
    if r >= e[84] and r >= e[72] and (op >= e126 or cl >= e126):
        return 1
    return 0


TIGHT3_PCT = 1.0    # "3 weeks tight": each weekly close within this % of the week before


def three_weeks_tight(wc: pd.Series, week_complete: bool) -> bool:
    """IBD-style 3 weeks tight on completed weeks: three weekly closes, each within TIGHT3_PCT of
    the previous week's close. (The indicator's own ATR-based box rule flagged ~17% of all stocks,
    too loose to be a useful list.)"""
    w = (wc if week_complete else wc.iloc[:-1]).dropna()
    if len(w) < 4:
        return False
    ch = (w.iloc[-2:].to_numpy() / w.iloc[-3:-1].to_numpy() - 1) * 100
    return bool(np.all(np.abs(ch) <= TIGHT3_PCT))



# ---- Daily flag (VCPSWING "Trading Daily Flags" swing setup), tested 2020-26 on ~1,300 stocks:
# full setup with a 3-day range <= 1 ATR made +0.67% a trade before costs (26% winners, losers capped
# by a stop at most 4% below entry), positive in 5 of 6 years. The plain screener alone ~ break-even.
FLAG_PUSH = 0.20        # best 5-session rise within the last 15 sessions
FLAG_MIN_CR = 10        # 30-day average turnover, Rs crore
FLAG_MAX_STOP = 0.04    # stop = entry day's low, never more than 4% below entry ...
FLAG_MIN_STOP = 0.015   # ... and at least 1.5% below it


def daily_flags(o, h, l, c, v) -> dict:
    """Wide frames: setup (flag formed at the close: watch for a break of piv next session),
    piv (3-session high), trig (yesterday's setup broke its pivot today), entry, stop (for trig)."""
    e10, e20, e50 = (c.ewm(span=n, adjust=False).mean() for n in (10, 20, 50))
    pc = c.shift(1)
    tr = np.maximum(h - l, np.maximum((h - pc).abs(), (l - pc).abs()))
    atrp = tr.rolling(14).mean() / c * 100
    turn = (c * v).rolling(30).mean() / 1e7
    low52 = l.rolling(250, min_periods=120).min()
    push = (c / c.shift(5) - 1).rolling(15).max()
    h3, l3 = h.rolling(3).max(), l.rolling(3).min()
    rng3 = (h3 - l3) / c * 100
    frozen = (h / l - 1 < 0.002).astype(float).rolling(5).max()
    strong = ((turn >= FLAG_MIN_CR) & (c >= 50) & (c >= 1.5 * low52) & (e10 > e20) & (e20 > e50)
              & (c > e20) & (atrp > 3) & (frozen == 0) & (push >= FLAG_PUSH) & ((c / e10 - 1).abs() <= 0.03))
    setup = strong & (l3 > e20) & (rng3 <= atrp)
    # Tight inside day at the 10 EMA (tested: ~150 trades/yr, 30% winners, +0.78% a trade before costs,
    # 4 of 6 years positive): today's bar inside yesterday's and no wider than 0.6 ATR. Pivot = today's high.
    tid = strong & (h < h.shift(1)) & (l > l.shift(1)) & ((h - l) <= 0.6 * atrp * c / 100)

    def trigger(st, piv):
        pp = piv.shift(1)
        tg = st.shift(1, fill_value=False) & (h > pp)
        en = np.maximum(o, pp).where(tg)
        sl = np.minimum(np.maximum(l, en * (1 - FLAG_MAX_STOP)), en * (1 - FLAG_MIN_STOP))
        return tg, en, sl

    trig, entry, stop = trigger(setup, h3)
    ttrig, tentry, tstop = trigger(tid, h)
    return {"setup": setup, "piv": h3, "trig": trig, "entry": entry, "stop": stop,
            "tid": tid, "tidPiv": h, "tidTrig": ttrig, "tidEntry": tentry, "tidStop": tstop}


def compute(p: dict[str, pd.DataFrame], nifty: pd.Series, bench_ret21: float | None) -> pd.DataFrame:
    """One row per stock with scorecard checks, score and today's signals."""
    o, h, l, c, v = (p[k] for k in ("open", "high", "low", "close", "volume"))
    c = c.ffill(limit=5)
    # ---- daily indicators (wide frames, all stocks at once)
    rsi14 = rsi(c, 14)
    atr5, atr14, atr20 = atr(h, l, c, 5), atr(h, l, c, 14), atr(h, l, c, 20)
    sma50, sma200 = c.rolling(50).mean(), c.rolling(200).mean()
    ema10, ema21 = ema(c, 10), ema(c, 21)
    vavg50 = v.rolling(50).mean()
    absmove = (c - c.shift(1)).abs() / np.maximum(c, c.shift(1)) * 100
    tight3 = absmove.rolling(3).max() < 2.0
    base_hi, base_lo = h.rolling(10).max(), l.rolling(10).min()
    base_depth = (base_hi - base_lo) / base_hi * 100
    contract = tight3 & (base_depth <= 10) & (atr5 < atr20)
    rng = h - l
    inst_candle = (v > 2 * vavg50) & (c / c.shift(1) - 1 >= 0.03) & (rng > 0) & ((c - l) / rng.replace(0, np.nan) >= 0.6)
    inst_count = inst_candle.rolling(20).sum()
    ret21 = (c / c.shift(21) - 1) * 100

    fl = daily_flags(o, h, l, c, v)
    fl = {k: x.iloc[-1] for k, x in fl.items()}

    nifty = nifty.reindex(c.index).ffill()
    last = c.index[-1]
    rows = []
    for s in c.columns:
        cs = c[s].dropna()
        if len(cs) < 60:
            continue
        r = {"symbol": s}
        # 1 momentum
        r["rsi"] = round(float(rsi14.at[last, s]), 1) if pd.notna(rsi14.at[last, s]) else None
        r["momentum"] = bool(r["rsi"] is not None and r["rsi"] >= 55)
        # 2 contraction
        r["baseDepth"] = round(float(base_depth.at[last, s]), 1) if pd.notna(base_depth.at[last, s]) else None
        r["contract"] = bool(contract.at[last, s])
        # 3 alignment (daily, weekly, monthly close above 50-period SMA)
        wo, wh, wl, wc = weekly(o[s].dropna(), h[s].dropna(), l[s].dropna(), cs)
        mc = cs.resample("ME").last()
        def above(x):
            m = x.rolling(50).mean().iloc[-1]
            return bool(pd.notna(m) and x.iloc[-1] > m)
        r["alignD"], r["alignW"], r["alignM"] = above(cs), above(wc), above(mc)
        r["align"] = r["alignD"] and r["alignW"] and r["alignM"]
        # 4 outperformance
        sr = ret21.at[last, s]
        r["ret21"] = round(float(sr), 1) if pd.notna(sr) else None
        r["outperf"] = bool(bench_ret21 is not None and pd.notna(sr) and sr > bench_ret21)
        # 5 institutional candles
        r["instCount"] = int(inst_count.at[last, s]) if pd.notna(inst_count.at[last, s]) else 0
        r["inst"] = r["instCount"] >= 1
        # 6/7 extension
        st = (c.at[last, s] / ema21.at[last, s] - 1) * 100
        lt = (c.at[last, s] / sma200.at[last, s] - 1) * 100
        r["stExtPct"] = round(float(st), 1) if pd.notna(st) else None
        r["ltExtPct"] = round(float(lt), 1) if pd.notna(lt) else None
        r["stExt"] = bool(pd.notna(st) and st <= 8)
        r["ltExt"] = bool(pd.isna(lt) or lt <= 50)
        # 8 stage (weekly 30 / 10 SMA)
        w30, w10 = wc.rolling(30).mean(), wc.rolling(10).mean()
        stage = 0
        if len(wc) >= 35 and pd.notna(w30.iloc[-5]):
            if wc.iloc[-1] > w30.iloc[-1] and w30.iloc[-1] > w30.iloc[-5] and w10.iloc[-1] > w30.iloc[-1]:
                stage = 2
            elif wc.iloc[-1] < w30.iloc[-1] and w30.iloc[-1] < w30.iloc[-5] and w10.iloc[-1] < w30.iloc[-1]:
                stage = 4
        r["stage"] = stage
        r["stage2"] = stage == 2
        # 9 Dow theory on weekly swings
        h1, h2 = last_two_pivots(wh.to_numpy(float), 3, True)
        l1, l2 = last_two_pivots(wl.to_numpy(float), 3, False)
        wlast = wc.iloc[-1]
        up = h1 > h2 and l1 > l2 and wlast > l1
        down = (h1 < h2 and l1 < l2) or wlast < l1
        r["dowTrend"] = 1 if up else -1 if down else 0
        r["dow"] = bool(up)
        r["score"] = sum(int(r[k]) for k in CHECKS)
        r["condition"] = "Strongly favourable" if r["score"] >= STRONG else "Favourable" if r["score"] >= FAVOURABLE else "Wait"
        # RS stage (daily, vs Nifty 50) and RS line new highs
        rsline = (cs / nifty.reindex(cs.index)).dropna()
        r["rsStage"] = rs_stage(rsline, o[s].reindex(cs.index).ffill(), cs) if len(rsline) > 130 else 0
        if len(rsline) >= 60:
            win = rsline.iloc[-250:]
            r["rsNH"] = bool(rsline.iloc[-1] >= win.max())
            r["rsNHbp"] = bool(r["rsNH"] and h[s].iloc[-1] < h[s].iloc[-250:].max())
            r["rsNL"] = bool(rsline.iloc[-1] <= win.min())
        else:
            r["rsNH"] = r["rsNHbp"] = r["rsNL"] = False
        r["wTight"] = three_weeks_tight(wc, cs.index[-1].weekday() >= 4)

        # ---- contraction setup / breakout (latest session)
        trend_ok = r["stage2"] & (c[s] > sma50[s]) & ~((c[s] / sma200[s] - 1) * 100 > 50)
        ready = contract[s] & trend_ok
        r["setup"] = bool(ready.iloc[-1] and r["stExt"])
        r["pivot"] = round(float(base_hi.at[last, s]), 2) if pd.notna(base_hi.at[last, s]) else None
        r["stop"] = round(float(base_lo.at[last, s]), 2) if pd.notna(base_lo.at[last, s]) else None
        since = next((i for i in range(0, 5) if bool(ready.iloc[-1 - i])), None)
        piv = base_hi[s].iloc[-2]
        r["breakout"] = bool(trend_ok.iloc[-1] and since is not None and 1 <= since <= 3
                             and c[s].iloc[-1] > piv and c[s].iloc[-2] <= piv
                             and v[s].iloc[-1] > 1.5 * vavg50[s].iloc[-1] and c[s].iloc[-1] > o[s].iloc[-1])
        if r["breakout"]:
            r["pivot"] = round(float(piv), 2)
            r["stop"] = round(float(base_lo[s].iloc[-2]), 2)

        # ---- tight-pause arrow (strong thrust, short tight pause, rising 10 EMA catches up)
        r["pause"] = False
        hs, ls, vs = h[s].to_numpy(float), l[s].to_numpy(float), v[s].to_numpy(float)
        cs_, es, at = c[s].to_numpy(float), ema10[s].to_numpy(float), atr14[s].to_numpy(float)
        n = len(cs_)

        def pp_setup(t):
            if t < 20:
                return False
            hw, lw = hs[t - 14:t + 1], ls[t - 14:t + 1]
            if np.isnan(hw).any() or np.isnan(lw).any():
                return False
            hi, lo = hw.max(), lw.min()
            hi_ago = 14 - int(np.where(hw == hi)[0][-1])
            lo_ago = 14 - int(np.where(lw == lo)[0][-1])
            thrust = (hi / lo - 1) * 100 >= 20 and lo_ago > hi_ago
            paused = hi_ago >= 1 and (hi - cs_[t]) / hi * 100 <= 12
            tight = np.nanmax(hs[t - 1:t + 1] - ls[t - 1:t + 1]) <= at[t]
            vol_ok = np.nanmean(vs[t - 1:t + 1]) < np.nanmean(vs[t - 14:t + 1])
            return bool(thrust and paused and tight and vol_ok)

        def pp_raw(t):
            return (pp_setup(t - 1) and es[t] > es[t - 1]
                    and min(ls[t], ls[t - 1]) <= es[t] * 1.03 and cs_[t] >= es[t] and cs_[t] > hs[t - 1])

        if n > 25 and not np.isnan(es[-1]):
            t = n - 1
            if pp_raw(t) and not pp_raw(t - 1) and not pp_raw(t - 2):
                r["pause"] = True
                r["pausePivot"] = round(float(np.nanmax(hs[t - 1:t + 1])), 2)
                r["pauseStop"] = round(float(np.nanmin(ls[t - 1:t + 1])), 2)
        # ---- daily flag: formed today (buy above the 3-day high tomorrow) / triggered today
        r["flag"] = bool(fl["setup"].get(s, False))
        if r["flag"]:
            r["flagPivot"] = round(float(fl["piv"][s]), 2)
            r["flagStop"] = round(float(fl["piv"][s]) * (1 - FLAG_MAX_STOP), 2)
        r["flagBO"] = bool(fl["trig"].get(s, False))
        if r["flagBO"]:
            r["flagEntry"] = round(float(fl["entry"][s]), 2)
            r["flagBOStop"] = round(float(fl["stop"][s]), 2)
        r["tid"] = bool(fl["tid"].get(s, False))       # tight inside day at the 10 EMA
        if r["tid"]:
            r["tidPivot"] = round(float(fl["tidPiv"][s]), 2)
            r["tidStop"] = round(float(fl["tidPiv"][s]) * (1 - FLAG_MAX_STOP), 2)
        r["tidBO"] = bool(fl["tidTrig"].get(s, False))
        if r["tidBO"]:
            r["tidEntry"] = round(float(fl["tidEntry"][s]), 2)
            r["tidBOStop"] = round(float(fl["tidStop"][s]), 2)
        rows.append(r)
    return pd.DataFrame(rows).set_index("symbol")
