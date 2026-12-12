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


def main() -> int:
    started, now = time.time(), ist()
    log = {"at": now.strftime("%Y-%m-%d %H:%M"), "why": WHY, "via": "github"}
    if not (CF_ACCOUNT and CF_TOKEN):
        print("::error::CLOUDFLARE_API_TOKEN / CLOUDFLARE_ACCOUNT_ID secrets missing")
        return 1
    ns = kv_namespace()
    try:
        missing = [k for k, v in S.items() if not v]
        if missing:
            raise RuntimeError("missing GitHub secrets: " + ", ".join(missing))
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
                "tick": last, "refs": codes.get("asOf"), "n": got, "q": q, "idx": idx}
        kv_put(ns, "live", json.dumps(live, separators=(",", ":")))
        log.update(ok=True, priced=got, of=len(q), tick=last, idx=len(idx))
    except Exception as e:
        log.update(ok=False, error=clean(e))
    log["ms"] = int((time.time() - started) * 1000)
    kv_put(ns, "live_log", json.dumps(log))
    print(json.dumps(log))
    return 0 if log.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
