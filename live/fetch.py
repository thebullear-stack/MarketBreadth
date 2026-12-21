"""Breadth Live price fetcher: runs in GitHub Actions (live-fetch.yml), started by the Worker.

5paisa's firewall refuses requests from Cloudflare's servers, but it accepts GitHub's. So the
Worker only keeps time: every 15 minutes in market hours (or on "Refresh now") it starts this job,
which logs in to 5paisa with the official SDK (the same path live/fp_test.py proved), reads quotes
for every stock in site/data/live_codes.json in batches of 50 and writes them to the Worker's KV
store through the Cloudflare API. The page then reads them from the Worker as before.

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


def kv_put(ns: str, key: str, value: str) -> None:
    r = requests.put(f"{KV_API}/{ns}/values/{key}", data=value.encode(),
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


# ---------------------------------------------------------------- 5paisa
def login():
    from py5paisa import FivePaisaClient
    cred = {"APP_NAME": S["FP_APP_NAME"], "APP_SOURCE": S["FP_APP_SOURCE"], "USER_ID": S["FP_USER_ID"],
            "PASSWORD": S["FP_PASSWORD"], "USER_KEY": S["FP_USER_KEY"], "ENCRYPTION_KEY": S["FP_ENCRYPTION_KEY"]}
    client = quiet(FivePaisaClient, cred=cred)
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


def fetch_once(ns: str) -> dict:
    """Log in, read every quote and write KV "live". Returns the counts for the log."""
    now = ist()
    codes = requests.get(SITE + "data/live_codes.json", timeout=30).json()
    client = login()
    q = [None] * len(codes["codes"])
    got, last = 0, None
    for i in range(0, len(codes["codes"]), BATCH):
        sl = codes["codes"][i:i + BATCH]
        try:
            data = feed(client, [{"Exch": x, "ExchType": "C", "ScripCode": c} for x, c in sl])
        except Exception:
            data = []
        by = {f"{d.get('Exch')}{d.get('Token')}": d for d in data}
        for k, (x, c) in enumerate(sl):
            d = by.get(f"{x}{c}")
            if d and (d.get("LastRate") or 0) > 0:
                q[i + k] = [d["LastRate"], d.get("High"), d.get("Low"), d.get("PClose"), d.get("TotalQty")]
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
    if not got:
        raise RuntimeError("5paisa returned no prices")
    live = {"t": int(time.time() * 1000), "d": now.strftime("%Y-%m-%d"), "hm": now.strftime("%H:%M"),
            "tick": last, "refs": codes.get("asOf"), "n": got, "q": q, "idx": idx, "day": []}
    # Breadth through the day: keep today's earlier points, add this one in market hours.
    try:
        prev = kv_get(ns, "live") or {}
        if prev.get("d") == live["d"]:
            live["day"] = [p for p in prev.get("day") or [] if p.get("hm") != live["hm"]]
        mins = now.hour * 60 + now.minute
        if now.weekday() < 5 and 9 * 60 + 14 <= mins <= 15 * 60 + 36:
            refs = requests.get(SITE + "data/refs.json", timeout=30).json()
            if refs.get("asOf") == codes.get("asOf"):
                pt = snapshot(q, refs, idx, live["hm"])
                if pt:
                    live["day"].append(pt)
        live["day"].sort(key=lambda p: p["hm"])
    except Exception as e:
        print("intraday history skipped:", clean(e))
    kv_put(ns, "live", json.dumps(live, separators=(",", ":")))
    return {"priced": got, "of": len(q), "tick": last, "idx": len(idx)}


def main() -> int:
    started = time.time()
    log = {"at": ist().strftime("%Y-%m-%d %H:%M"), "why": WHY, "via": "github"}
    missing = [k for k, v in S.items() if not v]
    if not (CF_ACCOUNT and CF_TOKEN):
        print("::error::CLOUDFLARE_API_TOKEN / CLOUDFLARE_ACCOUNT_ID secrets missing")
        return 1
    ns = ""
    for attempt in range(1, TRIES + 1):
        try:
            ns = ns or kv_namespace()
            if missing:
                raise RuntimeError("missing GitHub secrets: " + ", ".join(missing))
            log.update(ok=True, **fetch_once(ns))
            log.pop("error", None)
            break
        except Exception as e:
            err = f"{type(e).__name__}: {clean(e)}"
            log.update(ok=False, error=err)
            last_try = attempt == TRIES or missing
            # Shown as a run annotation, readable without a GitHub login (clean() removes secrets).
            print(f"::{'error' if last_try else 'warning'}::Attempt {attempt} failed: {err}")
            if last_try:
                break
            log["retried"] = err
            time.sleep(RETRY_WAIT)
    log["ms"] = int((time.time() - started) * 1000)
    if ns:
        kv_put(ns, "live_log", json.dumps(log))
    print(json.dumps(log))
    return 0 if log.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
