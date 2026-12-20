"""Send the daily breadth summary to Telegram.

Runs in GitHub Actions after build.py. Needs two repository secrets:
  TELEGRAM_BOT_TOKEN  from @BotFather
  TELEGRAM_CHAT_ID    your chat id (or a channel / group id)
Optional NVIDIA_API_KEY adds a 3-4 line AI summary (Nemotron 3 Ultra); without it, or if the
call fails, the message is sent without it.
Skips quietly when they are missing, or when the data is not from today (holiday, failed update).

Local test without sending:  python notify.py --dry
"""
from __future__ import annotations

import html
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "site" / "data"
SITE = "https://thebullear-stack.github.io/MarketBreadth/"
MAX_LIST = 6


def e(x) -> str:
    return html.escape(str(x))


def sg(v, d=1) -> str:
    if v is None:
        return "–"
    r = round(float(v), d) or 0.0                 # no "-0.00"
    return f"{'+' if r > 0 else ''}{r:.{d}f}"


def names(rows, label=lambda r: r["symbol"]) -> str:
    rows = list(rows)
    shown = ", ".join(e(label(r)) for r in rows[:MAX_LIST])
    more = f" +{len(rows) - MAX_LIST} more" if len(rows) > MAX_LIST else ""
    return (shown + more) if rows else "none"


def last_weekday(d: datetime) -> datetime:
    nxt = (d.replace(day=28) + timedelta(days=4)).replace(day=1)      # first day of next month
    last = nxt - timedelta(days=1)
    while last.weekday() >= 5:
        last -= timedelta(days=1)
    return last


def nifty_vs_200(days: list, date: str) -> float | None:
    """% the Nifty closed above (+) or below (-) its 200-day average on that date."""
    i = next((k for k, x in enumerate(days) if x["date"] == date), None)
    if i is None or i < 199:
        return None
    w = [x.get("nifty") for x in days[i - 199:i + 1]]
    if any(v is None for v in w):
        return None
    return (w[-1] / (sum(w) / 200) - 1) * 100


def momentum_lines(as_of: str, prev: str | None, days: list | None = None) -> list[str]:
    """Month-end reminder for the dashboard's Momentum portfolio (Nifty 200 top 30, 6-month).
    On the month's last weekday: today's buys/sells. If that day was a holiday, the next message
    repeats the trade made at the actual last session."""
    try:
        m = json.loads((DATA / "momentum.json").read_text(encoding="utf-8"))
        r = m["rules"]["r6"]
    except Exception:
        return []
    d = datetime.strptime(as_of, "%Y-%m-%d")
    track = r.get("track", [])
    if d.date() == last_weekday(d).date():
        head, buy, sell, top = "rebalance at the close today", r["in"], r["out"], [x["s"] for x in r["today"]]
        when, before = as_of, m.get("rebal")                  # this month end, and the one before
    elif prev and m.get("rebal") == prev and prev != str(last_weekday(datetime.strptime(prev, "%Y-%m-%d")).date()):
        head = f"month-end rebalance was at the close of {datetime.strptime(prev, '%Y-%m-%d').strftime('%d %b')}"
        buy, sell, top = r.get("rebIn", []), r.get("rebOut", []), [x["s"] for x in r["hold"]]
        when, before = prev, (track[-2]["from"] if len(track) > 1 else None)
    else:
        return []
    full = lambda L: ", ".join(e(x) for x in L) or "none"
    out = ["", f"<b>Momentum portfolio</b> (Nifty 200 top {m.get('n', 30)}, 6-month): {e(head)}"]
    # Market filter: hold the portfolio only while the Nifty closes the month above its 200-day average.
    now_v = nifty_vs_200(days or [], when)
    was_v = nifty_vs_200(days or [], before) if before else None
    if now_v is None:
        return out + [f"Buy ({len(buy)}): {full(buy)}", f"Sell ({len(sell)}): {full(sell)}"]
    filt = f"Market filter: Nifty {abs(now_v):.1f}% {'above' if now_v >= 0 else 'below'} its 200-day average"
    if now_v < 0:
        return out + [f"{filt} → <b>sell all and hold cash</b> (liquid fund) until a month end above it"]
    if was_v is not None and was_v < 0:
        return out + [f"{filt} → <b>back in: buy all {len(top)}</b>: {full(top)}"]
    return out + [f"{filt} → stay invested", f"Buy ({len(buy)}): {full(buy)}", f"Sell ({len(sell)}): {full(sell)}"]


def phase_txt(ph: dict | None) -> str:
    """' · Phase: Confirmed uptrend (2 distribution days)' etc., empty if the build had no phase."""
    if not ph or not ph.get("state"):
        return ""
    extra = {"U": f"{len(ph['dd'])} distribution days", "P": f"{len(ph['dd'])} distribution days",
             "R": f"day {ph.get('rallyDay')}", "C": ""}[ph["state"]]
    return f" · Phase: <b>{e(ph['name'])}</b>" + (f" ({e(extra)})" if extra else "")


def build_message() -> tuple[str, str]:
    B = json.loads((DATA / "breadth.json").read_text(encoding="utf-8"))
    S = json.loads((DATA / "stocks.json").read_text(encoding="utf-8"))
    days, idx, meta = B["days"], B.get("indices", {}), S["meta"]
    L, P = days[-1], days[-6] if len(days) > 5 else days[0]
    C = meta.get("compass", {})
    st = S["stocks"]
    date = datetime.strptime(L["date"], "%Y-%m-%d").strftime("%a %d %b %Y")

    def tick(key, label, dec=0):
        x = idx.get(key)
        return f"{label} {x['close']:,.{dec}f} ({sg(x['chg'], 2)}%)" if x else None

    ticker = " · ".join(t for t in (tick("nifty", "Nifty"), tick("midcap", "Midcap"),
                                    tick("smallcap", "Smallcap"), tick("vix", "VIX", 2)) if t)
    net = L["nh1m"] - L["nl1m"]
    lines = [
        f"<b>NSE breadth · {e(date)}</b>",
        f"Read: <b>{e(L['read'])}</b>" + phase_txt(B["meta"].get("phase")),
        e(ticker),
        "",
        f"Above 50-day: <b>{L['pct50']:.1f}%</b> ({sg(L['pct50'] - P['pct50'])} pts in 5 days)",
        f"Above 200-day: {L['pct200']:.1f}%",
        f"1M highs / lows: {L['nh1m']} / {L['nl1m']} (net {sg(net, 0)})",
        f"52W highs / lows: {L['nh52']} / {L['nl52']}",
        f"Up / down 4%+: {L['up4']} / {L['dn4']} · thrust {sg(L['thrust'], 0)}",
    ]
    inds = [i for i in S.get("industries", []) if i["stocks"] >= 5][:3]
    if inds:
        lines += ["", "<b>Leading industries</b> (share at 3-month high)"]
        lines += [f"• {e(i['industry'])} {i['pct3m']:.0f}% ({i['at3m']}/{i['stocks']})" for i in inds]

    if C:
        def by_score(rows):
            uniq = {r["symbol"]: r for r in rows}.values()          # one entry per stock
            return sorted(uniq, key=lambda r: (-(r.get("score") or 0), -(r.get("rs") or 0)))
        bo = by_score(r for r in st if r.get("breakout"))
        pause = by_score(r for r in st if r.get("pause"))
        pbo = by_score(r for r in st for x in (r.get("pats") or []) if x["s"] == "bo")
        zone = by_score(r for r in st for x in (r.get("pats") or []) if x["s"] == "z")
        cwh = by_score(r for r in st for x in (r.get("pats") or []) if x["k"] == "cwh" and x["s"] == "f" and x["x"] >= -5)
        rsnh = by_score(r for r in st if r.get("rsNHbp"))
        lines += ["", "<b>Setup scanner</b>",
                  f"Stage 2: {100 * C['stage2'] / max(C['scored'], 1):.0f}% · strongly favourable: {C['strongCount']}",
                  f"BO ({len(bo)}): {names(bo, lambda r: f'{r['symbol']} {int(r['score'])}/9')}",
                  f"Tight-pause BUY ({len(pause)}): {names(pause, lambda r: f'{r['symbol']} {int(r['score'])}/9')}",
                  f"Pattern breakouts ({len(pbo)}): {names(pbo)}",
                  f"In buy zone ({len(zone)}): {names(zone)}",
                  f"Cup with handle within 5% ({len(cwh)}): {names(cwh)}",
                  f"RS new high before price ({len(rsnh)}): {names(rsnh)}"]
    lines += momentum_lines(L["date"], days[-2]["date"] if len(days) > 1 else None, days)
    lines += ["", f'<a href="{SITE}">Open the dashboard</a>',
              "<i>Market information, not investment advice.</i>"]
    note = ai_note(lines, days, idx)
    if note:
        lines[2:2] = ["", f"<i>{e(note)}</i>", "<i>(AI summary, Nemotron 3 Ultra)</i>"]
    return "\n".join(lines), L["date"]


AI_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
AI_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
AI_PROMPT = (
    "You write a short evening note on Indian stock market breadth for a swing trader. "
    "Use ONLY the figures given; never invent numbers, news or reasons. "
    "Write 3 or 4 short plain sentences, no headings, no bullet points, no emojis, under 80 words. "
    "Say what breadth shows today, how it changed over recent sessions, and anything that does not "
    "fit (e.g. index up while most stocks fall, more new lows than highs). "
    "Do not name individual stocks and do not give buy/sell advice or predictions."
)


def ai_note(lines, days, idx) -> str | None:
    """3-4 plain lines from Nemotron 3 Ultra (NVIDIA API). None if no key or anything fails:
    the Telegram message then goes out without it."""
    key = os.environ.get("NVIDIA_API_KEY")
    if not key:
        return None
    import re
    facts = [re.sub(r"<[^>]+>", "", l) for l in lines if l and "Setup scanner" not in l]
    facts = [html.unescape(f) for f in facts]
    pts = days[-21::5]                             # today and 5, 10, 15, 20 sessions back
    hist = ", ".join(f"{(len(pts) - 1 - i) * 5} sessions ago {d['pct50']:.1f}%"
                     for i, d in enumerate(pts[:-1]))
    facts.append(f"% above 50-day: today {pts[-1]['pct50']:.1f}%; {hist}")
    facts.append(f"Advancers / decliners today: {days[-1]['adv']} / {days[-1]['dec']}")
    if idx.get("niftyFromHigh") is not None:
        facts.append(f"Nifty is {idx['niftyFromHigh']}% from its high and {idx.get('niftyVs50')}% "
                     "above its 50-day average")
    try:
        r = requests.post(AI_URL, timeout=90, headers={"Authorization": f"Bearer {key}"}, json={
            "model": AI_MODEL, "temperature": 0.4, "max_tokens": 400,
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [{"role": "system", "content": AI_PROMPT},
                         {"role": "user", "content": "\n".join(facts)}]})
        r.raise_for_status()
        text = (r.json()["choices"][0]["message"]["content"] or "").strip()
    except Exception as ex:                       # never print the key or the response body
        print(f"AI summary skipped: {type(ex).__name__}")
        return None
    text = " ".join(text.split())                  # one paragraph
    return text[:700] if len(text) > 40 else None


def main() -> int:
    text, as_of = build_message()
    if "--dry" in sys.argv:
        print(text)
        print(f"\n({len(text)} characters)")
        return 0
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("::warning::Telegram secrets not set (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID): nothing sent.")
        return 0
    # Send once per trading day: only when the data is newer than the last summary sent (a holiday,
    # a failed update or a second run the same evening sends nothing) and at most 2 days old.
    marker = DATA / "notify.json"
    try:
        last = json.loads(marker.read_text(encoding="utf-8")).get("lastSent")
    except Exception:
        last = None
    ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    age = (ist.date() - datetime.strptime(as_of, "%Y-%m-%d").date()).days
    if "--force" not in sys.argv:
        if last and as_of <= last:
            print(f"Summary for {as_of} already sent (last sent {last}): nothing sent.")
            return 0
        if age > 2:
            print(f"Data is for {as_of}, {age} days old: nothing sent.")
            return 0
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=30,
                      json={"chat_id": chat, "text": text, "parse_mode": "HTML",
                            "disable_web_page_preview": True})
    if not r.ok:
        print(f"::warning::Telegram refused the message: {r.status_code} {r.text[:300]}")
        return 1
    print("::notice::Summary sent to Telegram.")
    if "--force" not in sys.argv:
        marker.write_text(json.dumps({"lastSent": as_of}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
