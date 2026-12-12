"""5paisa feasibility test for the private live version (runs in GitHub Actions, manual only).

Checks: TOTP login works, NSE scrip master maps our stocks, how many scrips one MarketFeed request
returns, and how fast. Writes ONLY counts and timings to live/test_result.json — never keys,
tokens, client code or prices. The 5paisa SDK's own printing is suppressed so nothing sensitive
reaches the public Actions log.

Secrets (GitHub → Settings → Secrets → Actions): FP_APP_NAME, FP_APP_SOURCE, FP_USER_ID,
FP_PASSWORD, FP_USER_KEY, FP_ENCRYPTION_KEY, FP_CLIENT_CODE, FP_PIN, FP_TOTP_SECRET.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pyotp
import requests

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "live" / "test_result.json"
SECRET_NAMES = ["FP_APP_NAME", "FP_APP_SOURCE", "FP_USER_ID", "FP_PASSWORD", "FP_USER_KEY",
                "FP_ENCRYPTION_KEY", "FP_CLIENT_CODE", "FP_PIN", "FP_TOTP_SECRET"]
SECRETS = {k: (os.environ.get(k) or "").strip() for k in SECRET_NAMES}
SCRIP_MASTER = "https://Openapi.5paisa.com/VendorsAPI/Service1.svc/ScripMaster/segment/nse_eq"
result: dict = {"ran": datetime.now(timezone.utc).isoformat(timespec="minutes"), "steps": []}


def clean(msg) -> str:
    """Error text without any secret value, digits runs or tokens; short."""
    s = str(msg)
    for v in SECRETS.values():
        if v and len(v) >= 4:
            s = s.replace(v, "***")
    import re
    s = re.sub(r"[A-Za-z0-9_\-\.]{25,}", "***", s)          # long tokens
    s = re.sub(r"\d{5,}", "***", s)                          # long numbers (codes, ids)
    return s[:160]


def step(name, ok, **info):
    result["steps"].append({"step": name, "ok": bool(ok), **info})
    print(f"{'OK  ' if ok else 'FAIL'} {name} {json.dumps(info)}")


def save():
    OUT.write_text(json.dumps(result, indent=1))


def quiet(fn, *a, **k):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return fn(*a, **k)


def main() -> None:
    missing = [k for k, v in SECRETS.items() if not v]
    step("secrets present", not missing, missing=missing)
    if missing:
        return
    try:
        ip = requests.get("https://ipinfo.io/json", timeout=10).json()
        result["runner"] = {"country": ip.get("country"), "org": (ip.get("org") or "")[:40]}
    except Exception:
        pass

    # 1. TOTP login through the official SDK
    from py5paisa import FivePaisaClient
    cred = {"APP_NAME": SECRETS["FP_APP_NAME"], "APP_SOURCE": SECRETS["FP_APP_SOURCE"],
            "USER_ID": SECRETS["FP_USER_ID"], "PASSWORD": SECRETS["FP_PASSWORD"],
            "USER_KEY": SECRETS["FP_USER_KEY"], "ENCRYPTION_KEY": SECRETS["FP_ENCRYPTION_KEY"]}
    try:
        client = quiet(FivePaisaClient, cred=cred)
        code = pyotp.TOTP(SECRETS["FP_TOTP_SECRET"].replace(" ", "")).now()
        quiet(client.get_totp_session, SECRETS["FP_CLIENT_CODE"], code, SECRETS["FP_PIN"])
        token = getattr(client, "access_token", None) or getattr(client, "Jwt_token", None)
        step("TOTP login", bool(token), tokenReceived=bool(token))
        if not token:
            return
    except Exception as e:
        step("TOTP login", False, error=clean(e))
        return

    # 2. scrip master -> our stock list
    try:
        r = requests.get(SCRIP_MASTER, timeout=60)
        lines = r.text.splitlines()
        head = [h.strip() for h in lines[0].split(",")]
        idx = {h: i for i, h in enumerate(head)}
        rows = [l.split(",") for l in lines[1:]]
        sym_col = idx.get("ScripData") if "ScripData" in idx else idx.get("Name")
        codes = {}
        for row in rows:
            if len(row) <= max(idx.get("ScripCode", 0), sym_col or 0):
                continue
            sd = row[sym_col].strip()
            if sd.endswith("_EQ"):
                codes[sd[:-3]] = int(float(row[idx["ScripCode"]]))
        ours = json.loads((ROOT / "site" / "data" / "stocks.json").read_text(encoding="utf-8"))["stocks"]
        nse = [s["symbol"] for s in ours if s.get("exch", "NSE") == "NSE"]
        mapped = [codes[s] for s in nse if s in codes]
        step("scrip master", len(codes) > 1000, scripsInMaster=len(codes), ourNseStocks=len(nse),
             mapped=len(mapped))
    except Exception as e:
        step("scrip master", False, error=clean(e))
        return

    # 3. market feed: how many scrips per request, how fast
    feed = getattr(client, "fetch_market_feed_scrip", None) or getattr(client, "fetch_market_feed", None)
    best = 0
    for size in (25, 50, 100, 200, 500, 1000):
        batch = [{"Exch": "N", "ExchType": "C", "ScripCode": c} for c in mapped[:size]]
        t0 = time.time()
        try:
            resp = quiet(feed, batch)
            data = (resp or {}).get("Data") if isinstance(resp, dict) else None
            if data is None and isinstance(resp, dict):
                data = (resp.get("body") or {}).get("Data")
            got = len(data or [])
            priced = sum(1 for d in (data or []) if (d.get("LastRate") or 0) > 0)
            step(f"market feed x{size}", got > 0, returned=got, withPrice=priced,
                 seconds=round(time.time() - t0, 2))
            if got >= 0.9 * size:
                best = size
            else:
                break
        except Exception as e:
            step(f"market feed x{size}", False, error=clean(e), seconds=round(time.time() - t0, 2))
            break
        time.sleep(1.5)
    result["maxScripsPerRequest"] = best
    if best:
        result["requestsFor1300"] = -(-1300 // best)


if __name__ == "__main__":
    try:
        main()
    finally:
        save()
