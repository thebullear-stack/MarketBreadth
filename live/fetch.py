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
OC_ARCHIVE_DAYS = 90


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
            kv_put(ns, f"oc_{d}", json.dumps(arch, separators=(",", ":")), ttl=OC_ARCHIVE_DAYS * 86400)
        except Exception as e:
            print("option archive skipped:", clean(e))
    return sm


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
            for k in ("nse", "nseAge", "nseError", "fp", "fpError", "kept", "oc", "ocRows", "ocPcr", "ocKeys", "ocError"):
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
              f"{log.get('ocRows', 0)} strikes, PCR {log.get('ocPcr')}; fields {log.get('ocKeys', '-')}")
    print(json.dumps(log))
    return 0 if log.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
