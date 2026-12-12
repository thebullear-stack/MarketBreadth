// Breadth Live — private intraday version of the NSE Breadth Gauge.
//
// Every 15 minutes during market hours (cron) this Worker logs in to 5paisa with the owner's TOTP,
// fetches live quotes for ~1,300 stocks in batches of 50 and stores them in KV. It does only that:
// Cloudflare's free plan allows ~10 ms of CPU per run, so all breadth maths happens in the browser
// (public/index.html) using reference levels the daily GitHub build publishes (data/refs.json).
//
// Read-only: this file calls 5paisa's login and market-feed services only, never order services.
//
// Secrets (set by the deploy workflow from GitHub secrets): FP_USER_KEY, FP_ENCRYPTION_KEY,
// FP_USER_ID, FP_CLIENT_CODE, FP_PIN, FP_TOTP_SECRET, LIVE_USERS ("name:code,name2:code2").

const BASE = "https://Openapi.5paisa.com/VendorsAPI/Service1.svc/";
const API_UID = "ka7SFqAU6SC";                       // the value 5paisa's own Python SDK sends
const SITE = "https://thebullear-stack.github.io/MarketBreadth/";
const INDICES = [["N", 999920000, "Nifty 50"], ["N", 999920005, "Bank Nifty"], ["N", 999920019, "India VIX"]];
const BATCH = 50;                                    // 5paisa rejects more than 50 scrips per request
const COOKIE = "bl_session";

// ---------------------------------------------------------------- time
function ist(d = new Date()) {
  const t = new Date(d.getTime() + 5.5 * 3600e3);
  return { date: t.toISOString().slice(0, 10), hm: t.toISOString().slice(11, 16), dow: t.getUTCDay(),
           mins: t.getUTCHours() * 60 + t.getUTCMinutes() };
}
const inSession = (n = ist()) => n.dow >= 1 && n.dow <= 5 && n.mins >= 9 * 60 + 14 && n.mins <= 15 * 60 + 36;

// ---------------------------------------------------------------- TOTP (RFC 6238)
function base32(s) {
  const a = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
  let bits = "", out = [];
  for (const ch of s.toUpperCase().replace(/[^A-Z2-7]/g, "")) bits += a.indexOf(ch).toString(2).padStart(5, "0");
  for (let i = 0; i + 8 <= bits.length; i += 8) out.push(parseInt(bits.slice(i, i + 8), 2));
  return new Uint8Array(out);
}
async function totp(secret) {
  const key = await crypto.subtle.importKey("raw", base32(secret), { name: "HMAC", hash: "SHA-1" }, false, ["sign"]);
  const counter = Math.floor(Date.now() / 30000), msg = new ArrayBuffer(8), view = new DataView(msg);
  view.setUint32(4, counter);
  const h = new Uint8Array(await crypto.subtle.sign("HMAC", key, msg)), o = h[19] & 15;
  const code = ((h[o] & 127) << 24 | h[o + 1] << 16 | h[o + 2] << 8 | h[o + 3]) % 1e6;
  return String(code).padStart(6, "0");
}

// ---------------------------------------------------------------- 5paisa
async function post(url, body, token) {
  const headers = { "Content-Type": "application/json", Accept: "application/json, */*",
                    "User-Agent": "python-requests/2.32.3" };
  if (token) { headers.Authorization = `Bearer ${token}`; headers["5Paisa-API-Uid"] = API_UID; }
  const r = await fetch(url, { method: "POST", headers, body: JSON.stringify(body) });
  const text = await r.text();
  try { return JSON.parse(text); } catch {
    const who = r.headers.get("server") || "?", snip = text.replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim().slice(0, 90);
    throw new Error(`5paisa ${r.status} from ${url.split("/").pop()} (server ${who}): ${snip || "empty"}`);
  }
}

async function login(env) {
  const today = ist().date;
  const cached = await env.KV.get("fp_token", "json");
  if (cached && cached.d === today) return cached;
  const a = await post(BASE + "TOTPLogin", { head: { Key: env.FP_USER_KEY },
    body: { Email_ID: env.FP_CLIENT_CODE, TOTP: await totp(env.FP_TOTP_SECRET), PIN: env.FP_PIN } });
  if (!a.body || a.body.Status !== 0 || !a.body.RequestToken) throw new Error("TOTP login refused: " + (a.body?.Message || "no request token"));
  const b = await post(BASE + "GetAccessToken", { head: { Key: env.FP_USER_KEY },
    body: { RequestToken: a.body.RequestToken, EncryKey: env.FP_ENCRYPTION_KEY, UserId: env.FP_USER_ID } });
  if (b.body?.Message !== "Success") throw new Error("access token refused: " + (b.body?.Message || "?"));
  const tok = { t: b.body.AccessToken, c: b.body.ClientCode, d: today };
  await env.KV.put("fp_token", JSON.stringify(tok), { expirationTtl: 20 * 3600 });
  return tok;
}

async function feed(env, tok, items) {
  const j = await post(BASE + "V1/MarketFeed", {
    head: { key: env.FP_USER_KEY, requestCode: "5PMF" },
    body: { ClientCode: tok.c, COUNT: tok.c, MarketFeedData: items, ClientLoginType: 0,
            LastRequestTime: `/Date(${Math.floor(Date.now() / 1000)})/`, RefreshRate: "H" } }, tok.t);
  return j.body?.Data || [];
}

const tickDate = s => { const m = /Date\((\d+)/.exec(s || ""); return m ? ist(new Date(+m[1])).date : null; };

// ---------------------------------------------------------------- refresh
async function refresh(env, why) {
  const started = Date.now(), now = ist();
  const log = { at: now.date + " " + now.hm, why };
  try {
    const codes = await (await fetch(SITE + "data/live_codes.json", { cf: { cacheTtl: 900 } })).json();
    let tok = await login(env);
    const q = new Array(codes.codes.length).fill(null);
    let got = 0, last = null, relogged = false;
    for (let i = 0; i < codes.codes.length; i += BATCH) {
      const slice = codes.codes.slice(i, i + BATCH);
      let data;
      try { data = await feed(env, tok, slice.map(([x, c]) => ({ Exch: x, ExchType: "C", ScripCode: c }))); }
      catch (e) { data = []; }
      if (!data.length && !relogged) {                     // token may have expired: log in again once
        await env.KV.delete("fp_token"); tok = await login(env); relogged = true;
        data = await feed(env, tok, slice.map(([x, c]) => ({ Exch: x, ExchType: "C", ScripCode: c })));
      }
      const byCode = new Map(data.map(d => [`${d.Exch}${d.Token}`, d]));
      slice.forEach(([x, c], k) => {
        const d = byCode.get(`${x}${c}`);
        if (d && d.LastRate > 0) {
          q[i + k] = [d.LastRate, d.High, d.Low, d.PClose, d.TotalQty];
          got++; last = tickDate(d.TickDt) || last;
        }
      });
      await new Promise(r => setTimeout(r, 300));          // stay well under 50 requests a minute
    }
    let idx = [];
    try {
      const d = await feed(env, tok, INDICES.map(([x, c]) => ({ Exch: x, ExchType: "C", ScripCode: c })));
      idx = INDICES.map(([x, c, n]) => { const r = d.find(z => String(z.Token) === String(c)); return r && r.LastRate > 0 ? [n, r.LastRate, r.PClose] : null; }).filter(Boolean);
    } catch { /* indices are optional */ }
    const live = { t: Date.now(), d: now.date, hm: now.hm, tick: last, refs: codes.asOf, n: got, q, idx };
    await env.KV.put("live", JSON.stringify(live));
    Object.assign(log, { ok: true, priced: got, of: codes.codes.length, tick: last, idx: idx.length, ms: Date.now() - started });
  } catch (e) {
    Object.assign(log, { ok: false, error: String(e.message || e).slice(0, 200), ms: Date.now() - started });
  }
  await env.KV.put("live_log", JSON.stringify(log));
  return log;
}

// ---------------------------------------------------------------- login for viewers
async function sessionKey(env) {
  const raw = new TextEncoder().encode((env.FP_TOTP_SECRET || "") + "|" + (env.FP_ENCRYPTION_KEY || "") + "|bl-session");
  return crypto.subtle.importKey("raw", await crypto.subtle.digest("SHA-256", raw), { name: "HMAC", hash: "SHA-256" }, false, ["sign", "verify"]);
}
const b64 = buf => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
function users(env) {
  const m = new Map();
  for (const pair of String(env.LIVE_USERS || "").split(",")) {
    const i = pair.indexOf(":");
    if (i > 0) m.set(pair.slice(0, i).trim().toLowerCase(), pair.slice(i + 1).trim());
  }
  return m;
}
async function makeCookie(env, name) {
  const exp = Date.now() + 30 * 86400e3, payload = `${name}|${exp}`;
  const sig = b64(await crypto.subtle.sign("HMAC", await sessionKey(env), new TextEncoder().encode(payload)));
  return `${COOKIE}=${encodeURIComponent(payload + "|" + sig)}; Path=/; Max-Age=${30 * 86400}; HttpOnly; Secure; SameSite=Lax`;
}
async function viewer(env, req) {
  const m = (req.headers.get("Cookie") || "").match(new RegExp(`${COOKIE}=([^;]+)`));
  if (!m) return null;
  const [name, exp, sig] = decodeURIComponent(m[1]).split("|");
  if (!name || !sig || Date.now() > +exp || !users(env).has(name)) return null;   // removed users lose access
  const ok = b64(await crypto.subtle.sign("HMAC", await sessionKey(env), new TextEncoder().encode(`${name}|${exp}`))) === sig;
  return ok ? name : null;
}
const eq = (a, b) => { if (a.length !== b.length) return false; let r = 0; for (let i = 0; i < a.length; i++) r |= a.charCodeAt(i) ^ b.charCodeAt(i); return r === 0; };

const page = (msg = "") => new Response(`<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Breadth Live · sign in</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0b0c;color:#f3f3f4;font:16px/1.5 system-ui,sans-serif}
form{width:min(360px,90vw);display:grid;gap:12px}h1{font-size:26px;margin:0 0 4px}p{color:#a9abb1;margin:0 0 8px}
input,button{font:inherit;font-size:16px;padding:12px;border-radius:8px;border:1px solid #34363b;background:#1c1d20;color:#f3f3f4}
button{background:#ff4f00;border-color:#ff4f00;color:#0b0b0c;font-weight:700;cursor:pointer}.e{color:#ff6b55}</style></head>
<body><form method="post" action="/login"><h1>Breadth Live</h1><p>Private. Enter your name and access code.</p>
${msg ? `<div class="e">${msg}</div>` : ""}<input name="name" placeholder="Name" autocomplete="username" required>
<input name="code" type="password" placeholder="Access code" autocomplete="current-password" required><button>Sign in</button></form></body></html>`,
  { headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" }, status: msg ? 401 : 200 });

const json = (o, status = 200) => new Response(typeof o === "string" ? o : JSON.stringify(o),
  { status, headers: { "Content-Type": "application/json", "Cache-Control": "no-store" } });

export default {
  async scheduled(event, env, ctx) {
    if (inSession()) ctx.waitUntil(refresh(env, "schedule"));
  },

  async fetch(req, env, ctx) {
    const url = new URL(req.url);
    if (url.pathname === "/login") {
      if (req.method !== "POST") return page();
      const f = await req.formData(), name = String(f.get("name") || "").trim().toLowerCase(), code = String(f.get("code") || "");
      const want = users(env).get(name);
      if (!want || !eq(code, want)) { await new Promise(r => setTimeout(r, 800)); return page("Name or code not recognised."); }
      return new Response(null, { status: 303, headers: { Location: "/", "Set-Cookie": await makeCookie(env, name) } });
    }
    if (url.pathname === "/logout")
      return new Response(null, { status: 303, headers: { Location: "/login", "Set-Cookie": `${COOKIE}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax` } });

    const who = await viewer(env, req);
    if (!who) return url.pathname.startsWith("/api/") ? json({ error: "sign in" }, 401) : Response.redirect(url.origin + "/login", 303);

    if (url.pathname === "/api/live") return json((await env.KV.get("live")) || "{}");
    if (url.pathname === "/api/status") return json({ viewer: who, log: await env.KV.get("live_log", "json"), now: ist(), session: inSession() });
    if (url.pathname === "/api/refresh" && req.method === "POST") {
      const lock = await env.KV.get("refresh_lock");
      if (lock) return json({ queued: false, reason: "refreshed less than 2 minutes ago" });
      await env.KV.put("refresh_lock", "1", { expirationTtl: 120 });
      ctx.waitUntil(refresh(env, "manual by " + who));
      return json({ queued: true });
    }
    return env.ASSETS.fetch(req);
  },
};
