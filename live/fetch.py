"""Breadth Live price fetcher: runs in GitHub Actions (live-fetch.yml), started by the Worker.

The Worker only keeps time: every 15 minutes in market hours (or on "Refresh now") it starts this
job, which reads a quote for every stock in site/data/refs.json (same order as live_codes.json) and
writes them to the Worker's KV store through the Cloudflare API. The page reads them from the Worker.

Sources (29 Dec 2026):
1. NSE's free public MCP server (cm-market, mcp.nseindia.in/cmmkt/mcp): no login, refreshed about
   every minute, 1-3 min delayed, includes the day's open. All equities by symbol prefix, 500 a call.
   NSE's terms: information / learning use, not commercial; this page is private.
2. 5paisa (official SDK, TOTP login), the old source: fills what NSE lacks (BSE-only stocks, gaps)
   and takes over completely if NSE fails, returns too few prices or stale data.

The Actions log is public: this script prints only counts and timings, never keys, tokens or the
client code; the SDK's own printing is suppressed. Read-only: no order functions are called.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import pyotp
import requests

SITE = "https://thebullear-stack.github.io/MarketBreadth/"
INDICES = [["N", 999920000, "Nifty 50"], ["N", 999920005, "Bank Nifty"], ["N", 999920019, "India VIX"]]
BATCH = 50
NSE_MCP = "https://mcp.nseindia.in/cmmkt/mcp"
NSE_CAP = 500                  # most rows cm_get_equity_stocks returns in one call
NSE_MIN_SHARE = 0.9            # NSE must price this share of the NSE stocks, else 5paisa does all
NSE_MAX_AGE = 20               # minutes; older NSE data in market hours counts as a failure
NSE_INDICES = [["NIFTY 50", "Nifty 50"], ["NIFTY BANK", "Bank Nifty"], ["INDIA VIX", "India VIX"]]
FP_EVERY = 15                  # minutes: when NSE works, 5paisa tops up the BSE-only stocks this often
TRIES, RETRY_WAIT = 2, 35      # one retry; 35 s so the 5paisa login gets a fresh TOTP code (they last 30 s)
NAMES = ["FP_APP_NAME", "FP_APP_SOURCE", "FP_USER_ID", "FP_PASSWORD", "FP_USER_KEY",
         "FP_ENCRYPTION_KEY", "FP_CLIENT_CODE", "FP_PIN", "FP_TOTP_SECRET"]
S = {k: (os.environ.get(k) or "").strip() for k in NAMES}
CF_ACCOUNT = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
CF_TOKEN = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
WHY = (os.environ.get("WHY") or "manual").strip()[:60]
KV_API = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/storage/kv/namespaces"


def ist(t: float | None = None) -> datetime:
    return datetime.fromtimestamp(t or time.time(), timezone.utc) + timedelta(hours=5, minutes=30)


def clean(msg) -> str:
    """Error text without secrets, tokens or long numbers."""
    s = str(msg)
    for v in S.values():
        if v and len(v) >= 4:
            s = s.replace(v, "***")
    s = re.sub(r"[A-Za-z0-9_\-\.]{25,}", "***", s)
    s = re.sub(r"\d{5,}", "***", s)
    return s[:200]


def quiet(fn, *a, **k):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return fn(*a, **k)


# ---------------------------------------------------------------- Cloudflare KV
def kv_namespace() -> str:
    h = {"Authorization": f"Bearer {CF_TOKEN}"}
    d = requests.get(f"{KV_API}?per_page=100", headers=h, timeout=20).json()
    ns = next((n["id"] for n in d.get("result") or [] if n["title"] == "breadth-live"), "")
    if not ns:
        raise RuntimeError("KV namespace breadth-live not found (run Deploy Breadth Live first)")
    return ns


def kv_put(ns: str, key: str, value: str, ttl: int | None = None) -> None:
    r = requests.put(f"{KV_API}/{ns}/values/{key}", data=value.encode(),
                     params={"expiration_ttl": ttl} if ttl else None,
                     headers={"Authorization": f"Bearer {CF_TOKEN}", "Content-Type": "text/plain"}, timeout=30)
    if not r.ok:
        raise RuntimeError(f"Cloudflare KV write {key} failed: HTTP {r.status_code}")


def kv_get(ns: str, key: str):
    r = requests.get(f"{KV_API}/{ns}/values/{key}", headers={"Authorization": f"Bearer {CF_TOKEN}"}, timeout=30)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------- breadth through the day
def snapshot(q: list, refs: dict, idx: list, hm: str) -> dict | None:
    """One point for the intraday breadth chart, computed like the page's live mode (breadth stocks
    only). None when the market is closed and the reference file already holds this session (5paisa's
    previous close then differs from the reference close for most stocks)."""
    ci = {c: i for i, c in enumerate(refs["cols"])}
    n = adv = dec = w50 = a50 = hh = ll = differ = priced = 0
    ew = 0.0
    for row, z in zip(refs["rows"], q):
        if not z:
            continue
        ltp, hi, lo, pcq = z[0], z[1] or z[0], z[2] or z[0], z[3]
        pc = row[ci["pc"]]
        if pcq and pc:
            priced += 1
            differ += abs(pcq / pc - 1) > 0.001
        base = pcq if (pcq and pc and abs(pcq / pc - 1) > 0.005) else (pc or pcq)
        if not row[ci["b"]] or not base:
            continue
        chg = ltp / base - 1
        n += 1; ew += chg; adv += chg > 0; dec += chg < 0
        s49 = row[ci["s49"]]
        if s49:
            w50 += 1; a50 += ltp > s49 / 49
        if row[ci["h20"]] is not None and hi >= row[ci["h20"]]:
            hh += 1
        if row[ci["l20"]] is not None and lo <= row[ci["l20"]]:
            ll += 1
    if not n or (priced > 100 and differ / priced >= 0.5):
        return None
    nifty = next(((v / p - 1) * 100 for name, v, p in idx if name == "Nifty 50" and p), None)
    return {"hm": hm, "adv": adv, "dec": dec, "p50": round(100 * a50 / max(w50, 1), 1), "h": hh, "l": ll,
            "ew": round(100 * ew / n, 2), "nf": None if nifty is None else round(nifty, 2)}


# ---------------------------------------------------------------- NSE MCP (primary)
class NseMcp:
    """Minimal client for NSE's public MCP server (JSON-RPC over HTTP, answers as JSON or SSE)."""

    def __init__(self, url: str = NSE_MCP):
        self.url, self.sid, self.n = url, None, 0
        self.h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                  "User-Agent": "breadth-live/1.0"}
        self._post({"jsonrpc": "2.0", "id": self._id(), "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                               "clientInfo": {"name": "breadth-live", "version": "1"}}})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _id(self) -> int:
        self.n += 1
        return self.n

    def _post(self, body: dict):
        h = dict(self.h, **({"Mcp-Session-Id": self.sid} if self.sid else {}))
        r = requests.post(self.url, data=json.dumps(body), headers=h, timeout=30)
        r.raise_for_status()
        self.sid = r.headers.get("Mcp-Session-Id") or self.sid
        txt = r.content.decode("utf-8")
        for line in txt.splitlines():
            if line.startswith("data:"):
                txt = line[5:]
        return json.loads(txt) if txt.strip() else None

    def call(self, tool: str, args: dict):
        res = self._post({"jsonrpc": "2.0", "id": self._id(), "method": "tools/call",
                          "params": {"name": tool, "arguments": args}})
        if not res or "result" not in res:
            raise RuntimeError(f"NSE {tool}: {(res or {}).get('error', 'no answer')}")
        if res["result"].get("isError"):
            raise RuntimeError(f"NSE {tool} error: {res['result']['content'][0].get('text', '')[:120]}")
        return json.loads(res["result"]["content"][0]["text"])


def nse_quotes(syms: set) -> tuple[dict, list, str | None, float | None]:
    """Live quotes for the given NSE symbols: {sym: [ltp, high, low, prev close, volume, open]},
    the index list, the quote date and the data's age in minutes."""
    m = NseMcp()
    got: dict = {}
    stamp, updated = None, None

    def take(prefix: str) -> None:
        nonlocal stamp, updated
        d = m.call("cm_get_equity_stocks", {"limit": NSE_CAP, "symbolFilter": prefix})
        rows = d.get("stocks") or []
        if len(rows) >= NSE_CAP:            # capped: split this prefix one letter deeper
            for p2 in sorted({s[:len(prefix) + 1] for s in syms if s.startswith(prefix) and len(s) > len(prefix)}):
                take(p2)
            return
        updated = updated or d.get("updatedAt")
        for r in rows:
            sy = r.get("symbol")
            ltp = r.get("lastTradedPrice") or 0
            if sy not in syms or ltp <= 0 or (sy in got and r.get("series") != "EQ"):
                continue
            got[sy] = [ltp, r.get("highPrice") or None, r.get("lowPrice") or None,
                       r.get("preClosePrice") or None, r.get("volume") or 0, r.get("openPrice") or None]
            stamp = max(stamp or "", (r.get("latestTimestamp") or "")[:10]) or stamp

    for p in sorted({s[0] for s in syms}):
        take(p)
    age = None
    if updated:
        try:
            t = datetime.fromisoformat(updated[:19]).replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - t).total_seconds() / 60
        except ValueError:
            pass
    idx = []
    for name, label in NSE_INDICES:
        try:
            d = (m.call("cm_get_index_quote", {"indexName": name}) or {}).get("index") or {}
            if (d.get("last") or 0) > 0:
                idx.append([label, round(d["last"], 2), round(d.get("previousClose") or 0, 2)])
        except Exception:
            pass
    return got, idx, stamp, age


# ---------------------------------------------------------------- Nifty option chain (5paisa)
OC_EXPIRIES = 3        # nearest expiries fetched every run
OC_ARCHIVE_STRIKES = 25  # strikes each side of the money kept in the daily archive (for later analysis)
OC_ARCHIVE_DAYS = None   # keep every day (replays of entry times / strikes for strategy reviews); ~1 MB a day


def _ms_list(obj) -> list[int]:
    return sorted({int(m) for m in re.findall(r"Date\((\d{10,})", json.dumps(obj))})


def option_chain(client, spot: float | None) -> dict:
    """Nifty option chain for the nearest expiries. Rows: [strike, call ltp, call prev close, call OI,
    call prev OI, call volume, put ltp, put prev close, put OI, put prev OI, put volume]."""
    ex = quiet(client.get_expiry, "N", "NIFTY")
    today_ms = int((ist().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=5, minutes=30)).timestamp() * 1000)
    ms = [m for m in _ms_list(ex) if m >= today_ms - 3600000][:OC_EXPIRIES]
    if not ms:
        raise RuntimeError("5paisa returned no Nifty expiries")
    out, keys = [], []
    for m in ms:
        resp = quiet(client.get_option_chain, "N", "NIFTY", m)
        opts = (resp or {}).get("Options") or ((resp or {}).get("body") or {}).get("Options") or []
        if opts and not keys:
            keys = sorted(opts[0].keys())
        by: dict = {}
        for o in opts:
            k = o.get("StrikeRate")
            side = str(o.get("CPType") or "").upper()
            if not k or side not in ("CE", "PE"):
                continue
            r = by.setdefault(float(k), [float(k)] + [None] * 10)
            j = 1 if side == "CE" else 6
            r[j:j + 5] = [o.get("LastRate"), o.get("PreviousClose"), o.get("OpenInterest"),
                          o.get("Prev_OI", o.get("PrevOI")), o.get("Volume")]
        rows = [by[k] for k in sorted(by)]
        if rows:
            out.append({"d": ist(m / 1000).strftime("%Y-%m-%d"), "r": rows})
    if not out:
        raise RuntimeError("5paisa option chain empty")
    return {"spot": spot, "ex": out, "keys": keys}


def oc_summary(rows: list, spot: float | None) -> dict:
    """Put/call ratio of open interest, max pain, and the strikes with the most call / put OI."""
    rows = [r for r in rows if r[3] is not None or r[8] is not None]
    coi = sum(r[3] or 0 for r in rows)
    poi = sum(r[8] or 0 for r in rows)
    pain = None
    if rows:
        pain = min(rows, key=lambda K: sum((r[3] or 0) * max(0, K[0] - r[0]) + (r[8] or 0) * max(0, r[0] - K[0])
                                           for r in rows))[0]
    cw = max(rows, key=lambda r: r[3] or 0)[0] if rows else None
    pw = max(rows, key=lambda r: r[8] or 0)[0] if rows else None
    return {"pcr": round(poi / coi, 3) if coi else None, "mp": pain, "cw": cw, "pw": pw, "coi": coi, "poi": poi,
            "spot": spot}


def store_option_chain(ns: str, oc: dict, now: datetime) -> dict:
    """KV "oc" = latest chain + today's summary points; KV "oc_<date>" = archive of trimmed snapshots."""
    d, hm = now.strftime("%Y-%m-%d"), now.strftime("%H:%M")
    near = oc["ex"][0]
    sm = oc_summary(near["r"], oc["spot"])
    mins = now.hour * 60 + now.minute
    in_session = now.weekday() < 5 and 9 * 60 + 14 <= mins <= 15 * 60 + 36
    prev = kv_get(ns, "oc") or {}
    day = [p for p in prev.get("day") or [] if p.get("hm") != hm] if prev.get("d") == d else []
    if in_session:
        day.append({"hm": hm, "x": near["d"], **sm})
        day.sort(key=lambda p: p["hm"])
    doc = {"t": int(time.time() * 1000), "d": d, "hm": hm, "spot": oc["spot"], "ex": oc["ex"], "sum": sm, "day": day}
    kv_put(ns, "oc", json.dumps(doc, separators=(",", ":")))
    if in_session:
        try:
            arch = kv_get(ns, f"oc_{d}") or {"d": d, "snaps": []}
            atm = oc["spot"] or near["r"][len(near["r"]) // 2][0]
            snap = {"hm": hm, "spot": oc["spot"], "ex": []}
            for e in oc["ex"]:
                r = sorted(e["r"], key=lambda z: abs(z[0] - atm))[:2 * OC_ARCHIVE_STRIKES + 1]
                snap["ex"].append({"d": e["d"], "r": sorted(r)})
            arch["snaps"] = [x for x in arch["snaps"] if x.get("hm") != hm] + [snap]
            kv_put(ns, f"oc_{d}", json.dumps(arch, separators=(",", ":")), ttl=OC_ARCHIVE_DAYS * 86400 if OC_ARCHIVE_DAYS else None)
        except Exception as e:
            print("option archive skipped:", clean(e))
    return sm


# ---------------------------------------------------------------- Checklist paper trades
# A fixed-rule forward test of the page's trading checklist (no orders: prices only, read from the
# option chain). Same scoring as the page's ckDo(). Entry at the first run from 09:45 IST (not after
# 10:30), nearest expiry, 1 lot; exit at target / stop on the Nifty level, else at the first run from
# 15:15 IST. Results in KV "paper", shown on the page and kept indefinitely (small).
PAPER_ENTRY, PAPER_LATEST, PAPER_EXIT = 9 * 60 + 45, 10 * 60 + 30, 15 * 60 + 15
PAPER_LOT = 65         # Nifty lot size used for rupee P&L (check NSE's current lot size)


def _dmin(hm: str) -> int:
    h, m = hm.split(":")
    return int(h) * 60 + int(m)


def checklist_bias(oc: dict, live_day: list, phase: dict | None, last_p50: float | None) -> dict:
    """The page's checklist score and bias, from the latest data."""
    near = oc["ex"][0]
    rows, S = near["r"], oc["spot"]
    sm = oc_summary(rows, S)
    atm = min(rows, key=lambda r: abs(r[0] - S)) if S else rows[len(rows) // 2]
    ix = rows.index(atm)
    win = rows[max(0, ix - 5): ix + 6]
    dC = sum((r[3] or 0) - (r[4] or 0) for r in win)
    dP = sum((r[8] or 0) - (r[9] or 0) for r in win)
    sig, sc = [], 0

    def add(v, txt):
        nonlocal sc
        sc += v
        sig.append([v, txt])
    if phase:
        add(1 if phase.get("state") == "U" else -1 if phase.get("state") == "C" else 0, f"phase {phase.get('name')}")
    pt = live_day[-1] if live_day else None
    if pt and last_p50 is not None:
        add(1 if pt["p50"] > last_p50 + 1 else -1 if pt["p50"] < last_p50 - 1 else 0, f"breadth {pt['p50']}% vs {last_p50}%")
    if pt and pt["adv"] + pt["dec"]:
        add(1 if pt["adv"] > 1.2 * pt["dec"] else -1 if pt["dec"] > 1.2 * pt["adv"] else 0, f"adv/dec {pt['adv']}/{pt['dec']}")
    D = [p for p in oc.get("day") or [] if p.get("x") == near["d"] and p.get("pcr") is not None]
    if len(D) > 1:
        t = D[-1]["pcr"] - D[0]["pcr"]
        add(1 if t > .05 else -1 if t < -.05 else 0, f"PCR {D[0]['pcr']:.2f}->{D[-1]['pcr']:.2f}")
    add(1 if dP > 0 and dP > 1.2 * max(dC, 0) else -1 if dC > 0 and dC > 1.2 * max(dP, 0) else 0, f"dOI puts {dP:+.0f} calls {dC:+.0f}")
    if sm["mp"] is not None and S:
        add(1 if S > sm["mp"] * 1.001 else -1 if S < sm["mp"] * .999 else 0, f"Nifty {S:.0f} vs max pain {sm['mp']:.0f}")
    # participation alert (page's partAlert): rally losing participation
    bad = False
    P = [p for p in live_day if p.get("adv", 0) + p.get("dec", 0) > 0]
    if len(P) >= 3:
        L = P[-1]
        t = _dmin(L["hm"])
        W = [p for p in P[:-1] if _dmin(p["hm"]) >= t - 60]
        sh = lambda p: 100 * p["adv"] / (p["adv"] + p["dec"])
        if W and t - _dmin(W[0]["hm"]) >= 30 and L.get("nf") is not None and L["nf"] >= 0:
            bad = max(sh(p) for p in W) - sh(L) >= 10
    room = min((sm["cw"] - S) / S, (S - sm["pw"]) / S) if S and sm["cw"] and sm["pw"] else 0
    pcr_mid = sm["pcr"] is not None and .8 <= sm["pcr"] <= 1.2
    if bad:
        bias = "Unclear"
        sig.append([0, "participation alert: Nifty and breadth disagree"])
    elif sc >= 3:
        bias = "Bullish"
    elif sc <= -3:
        bias = "Bearish"
    elif abs(sc) <= 1 and pcr_mid and room > .003:
        bias = "Range"
    else:
        bias = "Unclear"
    return {"bias": bias, "score": sc, "sig": sig, "sm": sm, "atm": atm, "strd": (atm[1] or 0) + (atm[6] or 0)}


def _price(oc: dict, x: str, k: float, cp: str):
    e = next((e for e in oc["ex"] if e["d"] == x), None)
    r = next((r for r in (e or {}).get("r", []) if r[0] == k), None)
    return None if not r else r[1] if cp == "CE" else r[6]


PAPER_COST = 2.0       # points per leg, round trip, for the "net" figures
FLY_WING = 500         # iron butterfly wings (backtest 29 Dec: expiry-day fly +-500 best)
LATE_UNTIL = 13 * 60 + 30   # late-switch checklist: last time a late entry is allowed


def _dir_legs(t, bias, k, ce, pe, S, strd, sm):
    """Checklist direction trade: ATM call (Bullish) / put (Bearish), stop half the straddle against,
    target the next wall or one straddle."""
    if bias == "Bullish":
        t.update(legs=[{"k": k, "cp": "CE", "side": 1, "en": ce}], stop=round(S - strd / 2, 1),
                 target=sm["cw"] if sm["cw"] and sm["cw"] > S else round(S + strd, 1))
    else:
        t.update(legs=[{"k": k, "cp": "PE", "side": 1, "en": pe}], stop=round(S + strd / 2, 1),
                 target=sm["pw"] if sm["pw"] and sm["pw"] < S else round(S - strd, 1))


def _leg_val(oc, t, l):
    return _price(oc, t["x"], l["k"], l["cp"])


def _pts(oc, t):
    v = [(_leg_val(oc, t, l), l) for l in t["legs"]]
    if any(x is None for x, _ in v):
        return None, None
    return round(sum(l["side"] * (x - l["en"]) for x, l in v), 2), [x for x, _ in v]


def _track(t: dict, hm: str, pts, S: float) -> None:
    """5-minute record of an open trade: path [hm, gross pts, Nifty], best / worst point and when,
    Nifty's high / low while today's trades run (also kept for skipped trades)."""
    if S:
        t["hiS"], t["loS"] = max(t.get("hiS") or S, S), min(t.get("loS") or S, S)
    if pts is None:
        return
    t.setdefault("path", []).append([hm, round(pts, 1), round(S or 0)])
    if t["status"] == "open":
        if t.get("best") is None or pts > t["best"]:
            t["best"], t["bestAt"] = round(pts, 1), hm
        if t.get("worst") is None or pts < t["worst"]:
            t["worst"], t["worstAt"] = round(pts, 1), hm


def _review(t: dict) -> list:
    """What went right / wrong with one finished trade, as [tag, text] pairs (shown on the page and
    counted in 'Lessons so far'). Points are net of costs."""
    R, S0, S1 = [], t.get("spotIn"), t.get("holdSpot")
    if not S0 or not S1:
        return R
    mv = S1 - S0
    mvp = 100 * mv / S0
    rng = (t.get("hiS") or S1) - (t.get("loS") or S1)
    if t["status"] == "skip" and "no late switch needed" in (t.get("why") or ""):
        return R
    if t["status"] == "skip" or not t.get("legs"):
        if abs(mvp) >= 0.6:
            R.append(["missedTrend", f"No trade, and Nifty moved {mvp:+.1f}% from entry time to 3:15: a trend day was missed"])
        else:
            R.append(["skipOk", f"No trade; Nifty moved only {mvp:+.1f}% by 3:15, so skipping cost little"])
        return R
    cost = PAPER_COST * len(t["legs"])
    net, hold = t.get("net"), t.get("holdNet")
    if t["k"] in ("chk", "late") and t["bias"] in ("Bullish", "Bearish"):
        if abs(mvp) < 0.15:
            R.append(["flatDay", f"Nifty hardly moved ({mvp:+.2f}%): a bought option loses time value on a flat day"])
        elif (mv > 0) == (t["bias"] == "Bullish"):
            R.append(["biasRight", f"Bias {t['bias']} and Nifty went {mvp:+.1f}%: direction right"])
        else:
            R.append(["biasWrong", f"Bias {t['bias']} but Nifty went {mvp:+.1f}%: the signals were wrong today"])
    else:
        prem = t.get("strd") or 0
        so = t.get("spotOut") or S1
        mx = max((t.get("hiS") or S1) - S0, S0 - (t.get("loS") or S1), abs(so - S0), abs(S1 - S0))   # furthest from entry
        if prem and mx > prem:
            R.append(["trendDay", f"Nifty moved up to {mx:.0f} pts from entry, more than the {prem:.0f} premium collected: a trending day, bad for selling options"])
        elif prem and net is not None and net <= 0:
            R.append(["slowDecay", f"Nifty stayed inside the {prem:.0f} premium (at most {mx:.0f} pts from entry), but the options did not lose enough value by exit to cover the move and costs"])
        elif prem:
            R.append(["quietDay", f"Nifty stayed inside the {prem:.0f} premium (at most {mx:.0f} pts from entry): time decay worked"])
    if t.get("why") == "stop" and net is not None and hold is not None:
        d = hold - net
        if d >= 10:
            R.append(["stopWhipsaw", f"Stopped at {t.get('outAt')} for {net:+.0f}, but holding to 3:15 would have made {hold:+.0f}: the stop was too tight (whipsaw)"])
        elif d <= -10:
            R.append(["stopSaved", f"The stop saved {-d:.0f} pts compared with holding to 3:15 ({hold:+.0f})"])
    if t.get("why") == "target" and net is not None and hold is not None and hold > net + 10:
        R.append(["targetEarly", f"Target hit, but holding to 3:15 would have made {hold - net:.0f} pts more"])
    if t.get("best") is not None and net is not None:
        b = t["best"] - cost
        if b >= 15 and net < 0.4 * b:
            R.append(["gaveBack", f"Was {b:+.0f} at {t.get('bestAt')} but ended {net:+.0f}: a profit target or trailing stop near {b / 2:+.0f} would have kept money"])
    if t.get("worst") is not None and net is not None:
        w = t["worst"] - cost
        if w <= -25 and net > 0:
            R.append(["painThenGain", f"Was down {w:.0f} at {t.get('worstAt')} before ending {net:+.0f}: it needed room to work"])
    if t.get("best") is not None and net is not None:   # high / low point of every trade
        b, w = t["best"] - cost, t["worst"] - cost
        R.append(["path", f"Was {b:+.0f} at {t.get('bestAt')} (best) and {w:+.0f} at {t.get('worstAt')} (worst); ended {net:+.0f}"])
    if net is not None:
        R.append(["win" if net > 0 else "loss", f"Result {net:+.1f} pts net (Rs {net * PAPER_LOT:+,.0f} for 1 lot)"])
    return R


def _archive(ns: str, P: dict, d: str) -> None:
    """Monthly backup KV paper_YYYY-MM (no expiry) with every trade of that month, 5-minute paths
    included. The main 'paper' list keeps paths only for today, so it stays small."""
    m = d[:7]
    A = kv_get(ns, "paper_" + m) or {"trades": []}
    keep = [t for t in A["trades"] if t["d"] != d]
    A["trades"] = sorted(keep + [t for t in P["trades"] if t["d"] == d], key=lambda t: (t["d"], t.get("k", "")))
    kv_put(ns, "paper_" + m, json.dumps(A, separators=(",", ":")))


def paper_step(ns: str, now: datetime, oc: dict, live_day: list) -> str:
    """Advance today's paper trades by one run. Three kinds, entered at the first run from 09:45:
    chk = the checklist trade (bias -> ATM call / put / short straddle, target / stop on Nifty);
    strd = short ATM straddle every day, stop Nifty +- straddle;
    fly = iron butterfly (short ATM straddle + long wings +-FLY_WING) on expiry days only, same stop;
    late = on days the 9:45 bias is Unclear, enter the checklist trade the first time the bias turns
    Bullish / Bearish (checked every run until 13:30), same stop / target rules.
    Each trade also tracks "hold" = P&L if held to 15:15 regardless of the stop."""
    if now.weekday() >= 5:
        return "weekend"
    d, hm, mins = now.strftime("%Y-%m-%d"), now.strftime("%H:%M"), now.hour * 60 + now.minute
    P = kv_get(ns, "paper") or {"trades": []}
    T = P["trades"]
    for t in T:
        t.setdefault("k", "chk")
    fixed = False
    for t in T:   # review rules v2 (31 Dec): redo earlier reviews once
        if "rev" in t and t.get("rvv") != 2:
            t["rev"], t["rvv"] = _review(t), 2
            fixed = True
    if fixed:
        kv_put(ns, "paper", json.dumps(P, separators=(",", ":")))
    today = [t for t in T if t["d"] == d]
    for t in T:   # 5-minute paths live in the monthly archive once the day is over
        if t["d"] != d:
            t.pop("path", None)
    S = oc.get("spot")
    changed, notes = False, []
    if not today:
        if not (PAPER_ENTRY <= mins <= PAPER_LATEST) or not S or oc.get("d") != d:
            return "waiting"
        try:
            eod = requests.get(SITE + "data/breadth.json", timeout=30).json()
            phase, last_p50 = (eod.get("meta") or {}).get("phase"), (eod.get("days") or [{}])[-1].get("pct50")
        except Exception:
            phase, last_p50 = None, None
        b = checklist_bias(oc, live_day, phase, last_p50)
        x, k, sm, strd = oc["ex"][0]["d"], b["atm"][0], b["sm"], b["strd"]
        base = {"d": d, "x": x, "bias": b["bias"], "score": b["score"], "sig": b["sig"], "inAt": hm, "spotIn": S,
                "pcr": sm["pcr"], "mp": sm["mp"], "cw": sm["cw"], "pw": sm["pw"], "strd": round(strd, 2), "status": "open",
                "hiS": S, "loS": S}
        ce, pe = _price(oc, x, k, "CE"), _price(oc, x, k, "PE")
        short = [{"k": k, "cp": "CE", "side": -1, "en": ce}, {"k": k, "cp": "PE", "side": -1, "en": pe}]
        new = []
        t = dict(base, k="chk")
        if b["bias"] in ("Bullish", "Bearish"):
            _dir_legs(t, b["bias"], k, ce, pe, S, strd, sm)
        elif b["bias"] == "Range":
            t.update(legs=[dict(l) for l in short], stop=[round(S - strd, 1), round(S + strd, 1)], target=None)
        else:
            t.update(status="skip", legs=[], why="bias unclear: no trade")
        new.append(t)
        # late switch: only on days the 9:45 bias is Unclear; keeps checking until LATE_UNTIL
        if b["bias"] == "Unclear":
            new.append(dict(base, k="late", status="watch", legs=[], ph=phase, p50y=last_p50))
        else:
            new.append(dict(base, k="late", status="skip", legs=[], why=f"9:45 bias was {b['bias']}: no late switch needed"))
        new.append(dict(base, k="strd", legs=[dict(l) for l in short], stop=[round(S - strd, 1), round(S + strd, 1)], target=None))
        if x == d:
            cw_, pw_ = _price(oc, x, k + FLY_WING, "CE"), _price(oc, x, k - FLY_WING, "PE")
            new.append(dict(base, k="fly", legs=[dict(l) for l in short] + [{"k": k + FLY_WING, "cp": "CE", "side": 1, "en": cw_},
                                                                       {"k": k - FLY_WING, "cp": "PE", "side": 1, "en": pw_}],
                            stop=[round(S - strd, 1), round(S + strd, 1)], target=None))
        for t in new:
            if t["legs"] and any(l["en"] is None for l in t["legs"]):
                t.update(status="skip", legs=[], why="no option price at entry")
        T.extend(new)
        kv_put(ns, "paper", json.dumps(P, separators=(",", ":")))
        return "entered " + ", ".join(f"{t['k']}:{t['bias'] if t['k'] == 'chk' else t['status']}" for t in new)
    if not S:
        return "no spot"
    if not any(t["k"] == "late" for t in today) and mins <= LATE_UNTIL:   # day started before this strategy existed
        c = next((t for t in today if t["k"] == "chk"), None)
        if c and c.get("bias") == "Unclear":
            try:
                eod = requests.get(SITE + "data/breadth.json", timeout=30).json()
                ph, p50y = (eod.get("meta") or {}).get("phase"), (eod.get("days") or [{}])[-1].get("pct50")
            except Exception:
                ph, p50y = None, None
            L = {k: v for k, v in c.items() if k not in ("why", "rev", "path", "hold", "holdNet", "holdSpot")}
            T.append(dict(L, k="late", status="watch", legs=[], ph=ph, p50y=p50y))
            today = [t for t in T if t["d"] == d]
            changed = True
    for t in today:   # late switch: enter the first time the bias turns Bullish / Bearish
        if t["k"] != "late" or t["status"] != "watch":
            continue
        if mins > LATE_UNTIL:
            t.update(status="skip", why="bias never turned Bullish or Bearish by 13:30")
            changed = True; notes.append("late: no switch")
            continue
        b = checklist_bias(oc, live_day, t.get("ph"), t.get("p50y"))
        if b["bias"] not in ("Bullish", "Bearish"):
            continue
        x, k, sm, strd = oc["ex"][0]["d"], b["atm"][0], b["sm"], b["strd"]
        ce, pe = _price(oc, x, k, "CE"), _price(oc, x, k, "PE")
        if (ce if b["bias"] == "Bullish" else pe) is None:
            continue
        t.update(x=x, bias=b["bias"], score=b["score"], sig=b["sig"], inAt=hm, spotIn=S, pcr=sm["pcr"], mp=sm["mp"],
                 cw=sm["cw"], pw=sm["pw"], strd=round(strd, 2), status="open", hiS=S, loS=S)
        _dir_legs(t, b["bias"], k, ce, pe, S, strd, sm)
        changed = True; notes.append(f"late: entered {b['bias']}")
    final = False
    for t in today:
        if "hold" in t or "rev" in t:
            continue
        if t["status"] == "watch":
            _track(t, hm, None, S)
            continue
        if t["status"] == "skip":
            _track(t, hm, None, S)
            if mins >= PAPER_EXIT:
                t["holdSpot"] = S
                t["rev"], t["rvv"] = _review(t), 2
                final = True
            changed = True
            continue
        cur, _ = _pts(oc, t)
        if t["status"] == "open":
            _track(t, hm, cur, S)
            changed = True
        elif cur is not None:
            t.setdefault("path", []).append([hm, round(cur, 1), round(S)])
            t["hiS"], t["loS"] = max(t.get("hiS") or S, S), min(t.get("loS") or S, S)
            changed = True
        if t["status"] == "open":
            why = None
            if t["k"] in ("chk", "late") and t["bias"] == "Bullish":
                why = "target" if S >= t["target"] else "stop" if S <= t["stop"] else None
            elif t["k"] in ("chk", "late") and t["bias"] == "Bearish":
                why = "target" if S <= t["target"] else "stop" if S >= t["stop"] else None
            elif isinstance(t.get("stop"), list):
                why = "stop" if S <= t["stop"][0] or S >= t["stop"][1] else None
            if why:
                pts, ex = _pts(oc, t)
                if pts is not None:
                    for l, v in zip(t["legs"], ex):
                        l["ex"] = v
                    t.update(status="closed", outAt=hm, spotOut=S, why=why, pts=pts,
                             net=round(pts - PAPER_COST * len(t["legs"]), 2))
                    changed = True; notes.append(f"{t['k']} {why}")
        if mins >= PAPER_EXIT:
            pts, ex = _pts(oc, t)
            if pts is None:
                continue
            t["hold"] = pts
            t["holdNet"] = round(pts - PAPER_COST * len(t["legs"]), 2)
            t["holdSpot"] = S
            if t["status"] == "open":
                for l, v in zip(t["legs"], ex):
                    l["ex"] = v
                t.update(status="closed", outAt=hm, spotOut=S, why="time 15:15", pts=pts, net=t["holdNet"])
            t["rev"], t["rvv"] = _review(t), 2
            final = True
            changed = True; notes.append(f"{t['k']} 15:15")
    for t in today:   # rupees for 1 lot
        if t.get("net") is not None:
            t["rs"] = round(t["net"] * PAPER_LOT)
    if changed:
        kv_put(ns, "paper", json.dumps(P, separators=(",", ":")))
    if final:
        _archive(ns, P, d)
        notes.append("reviewed + archived")
    return "; ".join(notes) or "holding"


# ---------------------------------------------------------------- 5paisa (backup)
_CLIENT = None
_NS = ""          # KV namespace, set by fetch_once (for the cached 5paisa session)
_FRESH = False    # True once this run has done a real login


def fp_client(fresh: bool = False):
    """5paisa client shared by the stock top-up and the option chain. Reuses today's session token
    (KV "fp_sess", private: the Worker never serves it) so the job logs in about once a day."""
    global _CLIENT, _FRESH
    if _CLIENT is not None and not (fresh and not _FRESH):
        return _CLIENT
    d = ist().strftime("%Y-%m-%d")
    if not fresh and _NS:
        try:
            c = kv_get(_NS, "fp_sess") or {}
            if c.get("d") == d and c.get("a"):
                from py5paisa import FivePaisaClient
                cl = quiet(FivePaisaClient, cred=_cred())
                cl.set_access_token(c["a"], c["c"])
                _CLIENT = cl
                return cl
        except Exception:
            pass
    _CLIENT, _FRESH = login(), True
    try:
        if _NS:
            kv_put(_NS, "fp_sess", json.dumps({"d": d, "a": _CLIENT.access_token, "c": _CLIENT.client_code}), ttl=20 * 3600)
    except Exception:
        pass
    return _CLIENT


def with_fp(fn, ok=bool):
    """Run fn(client); if it fails or ok(result) is false on a reused session, log in afresh and retry once."""
    try:
        res = fn(fp_client())
        if ok(res) or _FRESH:
            return res
    except Exception:
        if _FRESH:
            raise
    return fn(fp_client(fresh=True))


def _cred() -> dict:
    return {"APP_NAME": S["FP_APP_NAME"], "APP_SOURCE": S["FP_APP_SOURCE"], "USER_ID": S["FP_USER_ID"],
            "PASSWORD": S["FP_PASSWORD"], "USER_KEY": S["FP_USER_KEY"], "ENCRYPTION_KEY": S["FP_ENCRYPTION_KEY"]}


def login():
    from py5paisa import FivePaisaClient
    client = quiet(FivePaisaClient, cred=_cred())
    code = pyotp.TOTP(S["FP_TOTP_SECRET"].replace(" ", "")).now()
    quiet(client.get_totp_session, S["FP_CLIENT_CODE"], code, S["FP_PIN"])
    if not (getattr(client, "access_token", None) or getattr(client, "Jwt_token", None)):
        raise RuntimeError("5paisa TOTP login refused (check FP_* secrets, PIN and TOTP secret)")
    return client


def feed(client, items):
    fn = getattr(client, "fetch_market_feed_scrip", None) or client.fetch_market_feed
    resp = quiet(fn, items)
    if not isinstance(resp, dict):
        return []
    return resp.get("Data") or (resp.get("body") or {}).get("Data") or []


def tick_date(s) -> str | None:
    m = re.search(r"Date\((\d+)", s or "")
    return ist(int(m.group(1)) / 1000).strftime("%Y-%m-%d") if m else None


def fivepaisa_fill(q: list, codes: list, want: list) -> tuple[int, str | None, list]:
    """5paisa quotes for the rows in want (indexes into codes), written into q. Returns the number
    priced, the quote date and the index list."""
    return with_fp(lambda cl: _fill(cl, q, codes, want), ok=lambda r: r[0] > 0)


def _fill(client, q: list, codes: list, want: list) -> tuple[int, str | None, list]:
    got, last = 0, None
    for i in range(0, len(want), BATCH):
        part = want[i:i + BATCH]
        try:
            data = feed(client, [{"Exch": codes[j][0], "ExchType": "C", "ScripCode": codes[j][1]} for j in part])
        except Exception:
            data = []
        by = {f"{d.get('Exch')}{d.get('Token')}": d for d in data}
        for j in part:
            d = by.get(f"{codes[j][0]}{codes[j][1]}")
            if d and (d.get("LastRate") or 0) > 0:
                q[j] = [d["LastRate"], d.get("High"), d.get("Low"), d.get("PClose"), d.get("TotalQty")]
                got += 1
                last = tick_date(d.get("TickDt")) or last
        time.sleep(0.3)
    idx = []
    try:
        d = feed(client, [{"Exch": x, "ExchType": "C", "ScripCode": c} for x, c, _ in INDICES])
        for x, c, n in INDICES:
            r = next((z for z in d if str(z.get("Token")) == str(c)), None)
            if r and (r.get("LastRate") or 0) > 0:
                k = 100 if n == "India VIX" and r["LastRate"] < 5 else 1   # 5paisa sends VIX / 100
                idx.append([n, round(r["LastRate"] * k, 2), round((r.get("PClose") or 0) * k, 2)])
    except Exception:
        pass
    return got, last, idx


def fetch_once(ns: str) -> dict:
    """Read every quote (NSE first, 5paisa for the rest) and write KV "live". Returns counts for the log."""
    global _NS
    _NS = ns
    now = ist()
    codes = requests.get(SITE + "data/live_codes.json", timeout=30).json()
    refs = requests.get(SITE + "data/refs.json", timeout=30).json()
    C = codes["codes"]
    q = [None] * len(C)
    info: dict = {"src": []}
    idx, last = [], None
    # 1. NSE: rows of NSE stocks, by symbol (refs rows are in live_codes order).
    nse_rows = {}
    if refs.get("asOf") == codes.get("asOf") and len(refs["rows"]) == len(C):
        ci = {c: i for i, c in enumerate(refs["cols"])}
        nse_rows = {r[ci["s"]]: i for i, r in enumerate(refs["rows"]) if r[ci["x"]] == "N"}
    nse_ok = False
    if nse_rows:
        try:
            got, idx, last, age = nse_quotes(set(nse_rows))
            for sy, z in got.items():
                q[nse_rows[sy]] = z
            share = len(got) / len(nse_rows)
            mins = now.hour * 60 + now.minute
            live_hours = now.weekday() < 5 and 9 * 60 + 20 <= mins <= 15 * 60 + 30
            info.update(nse=len(got), nseAge=None if age is None else round(age, 1))
            if share < NSE_MIN_SHARE:
                raise RuntimeError(f"NSE priced only {len(got)} of {len(nse_rows)} NSE stocks")
            if live_hours and age is not None and age > NSE_MAX_AGE:
                raise RuntimeError(f"NSE data is {age:.0f} min old")
            nse_ok = True
            info["src"].append("nse")
        except Exception as e:
            print(f"::warning::NSE source failed, using 5paisa: {type(e).__name__}: {clean(e)}")
            info["nseError"] = f"{type(e).__name__}: {clean(e)}"
            q = [None] * len(C)
            idx, last = [], None
    # 2. 5paisa: everything NSE did not price (all rows if NSE failed). While NSE works, the few rows
    # it lacks (BSE-only stocks) are fetched from 5paisa every FP_EVERY minutes and carried over from
    # the previous run in between, so 5paisa is mostly on standby.
    want = [i for i, z in enumerate(q) if z is None]
    prev = None
    if want and nse_ok and (now.minute % FP_EVERY) >= 5:
        try:
            prev = kv_get(ns, "live") or {}
            pq = prev.get("q") or []
            if prev.get("d") == now.strftime("%Y-%m-%d") and prev.get("refs") == codes.get("asOf") and len(pq) == len(q):
                kept = [i for i in want if pq[i]]
                for i in kept:
                    q[i] = pq[i]
                if kept:
                    info["kept"] = len(kept)
                    info["src"].append("kept")
                want = [i for i in want if not q[i]] if len(kept) == len(want) else want
        except Exception as e:
            print("carry-over skipped:", clean(e))
    if want:
        try:
            if any(not S[k] for k in NAMES):
                raise RuntimeError("5paisa secrets missing")
            n5, last5, idx5 = fivepaisa_fill(q, C, want)
            info["fp"] = n5
            if n5:
                info["src"].append("5paisa")
            last = last or last5
            idx = idx or idx5
        except Exception as e:
            if not nse_ok:
                raise
            print(f"::warning::5paisa top-up skipped: {type(e).__name__}: {clean(e)}")
            info["fpError"] = f"{type(e).__name__}: {clean(e)}"
    got = sum(1 for z in q if z)
    if not got:
        raise RuntimeError("no source returned prices")
    live = {"t": int(time.time() * 1000), "d": now.strftime("%Y-%m-%d"), "hm": now.strftime("%H:%M"),
            "tick": last, "refs": codes.get("asOf"), "n": got, "q": q, "idx": idx, "day": [],
            "src": "+".join(info["src"])}
    # Breadth through the day: keep today's earlier points, add this one in market hours.
    try:
        prev = kv_get(ns, "live") or {}
        if prev.get("d") == live["d"]:
            live["day"] = [p for p in prev.get("day") or [] if p.get("hm") != live["hm"]]
        mins = now.hour * 60 + now.minute
        if now.weekday() < 5 and 9 * 60 + 14 <= mins <= 15 * 60 + 36:
            if refs.get("asOf") == codes.get("asOf"):
                pt = snapshot(q, refs, idx, live["hm"])
                if pt:
                    live["day"].append(pt)
        live["day"].sort(key=lambda p: p["hm"])
    except Exception as e:
        print("intraday history skipped:", clean(e))
    kv_put(ns, "live", json.dumps(live, separators=(",", ":")))
    # Nifty option chain: separate, never affects the stock prices above.
    try:
        if any(not S[k] for k in NAMES):
            raise RuntimeError("5paisa secrets missing")
        spot = next((v for n, v, p in idx if n == "Nifty 50"), None)
        oc = with_fp(lambda cl: option_chain(cl, spot))
        sm = store_option_chain(ns, oc, now)
        try:
            ocd = kv_get(ns, "oc") or {}
            oc_full = dict(oc, day=ocd.get("day") or [], d=now.strftime("%Y-%m-%d"))
            info["paper"] = paper_step(ns, now, oc_full, live.get("day") or [])
        except Exception as e:
            info["paper"] = f"error {type(e).__name__}: {clean(e)}"
            print(f"::warning::Paper trade step failed: {info['paper']}")
        info.update(oc=len(oc["ex"]), ocRows=sum(len(e["r"]) for e in oc["ex"]), ocPcr=sm["pcr"])
        if oc["keys"]:
            info["ocKeys"] = ",".join(oc["keys"])[:300]
    except Exception as e:
        info["ocError"] = f"{type(e).__name__}: {clean(e)}"
        print(f"::warning::Option chain skipped: {info['ocError']}")
    return {"priced": got, "of": len(q), "tick": last, "idx": len(idx), **info,
            "src": "+".join(info["src"])}


def main() -> int:
    started = time.time()
    log = {"at": ist().strftime("%Y-%m-%d %H:%M"), "why": WHY, "via": "github"}
    if not (CF_ACCOUNT and CF_TOKEN):
        print("::error::CLOUDFLARE_API_TOKEN / CLOUDFLARE_ACCOUNT_ID secrets missing")
        return 1
    ns = ""
    for attempt in range(1, TRIES + 1):
        try:
            ns = ns or kv_namespace()
            for k in ("nse", "nseAge", "nseError", "fp", "fpError", "kept", "oc", "ocRows", "ocPcr", "ocKeys", "ocError", "paper"):
                log.pop(k, None)
            log.update(ok=True, **fetch_once(ns))
            log.pop("error", None)
            break
        except Exception as e:
            err = f"{type(e).__name__}: {clean(e)}"
            log.update(ok=False, error=err)
            last_try = attempt == TRIES
            # Shown as a run annotation, readable without a GitHub login (clean() removes secrets).
            print(f"::{'error' if last_try else 'warning'}::Attempt {attempt} failed: {err}")
            if last_try:
                break
            log["retried"] = err
            time.sleep(RETRY_WAIT)
    log["ms"] = int((time.time() - started) * 1000)
    if ns:
        kv_put(ns, "live_log", json.dumps(log))
    if log.get("ok"):   # counts only (the Actions log is public)
        print(f"::notice::Priced {log.get('priced')}/{log.get('of')} via {log.get('src')} "
              f"(NSE {log.get('nse', 0)}, 5paisa {log.get('fp', 0)}, carried over {log.get('kept', 0)}, "
              f"NSE data age {log.get('nseAge')} min); options: {log.get('oc', 0)} expiries, "
              f"{log.get('ocRows', 0)} strikes, PCR {log.get('ocPcr')}; paper trade: {log.get('paper', '-')}")
    print(json.dumps(log))
    return 0 if log.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
