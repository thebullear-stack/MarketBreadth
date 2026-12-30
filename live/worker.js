// Breadth Live — private intraday version of the NSE Breadth Gauge.
//
// Every 5 minutes during market hours (cron), or when a viewer presses "Refresh now", this Worker
// starts the GitHub Actions job live-fetch.yml, which fetches 5paisa quotes for ~1,300 stocks and
// writes them to this Worker's KV store (5paisa's firewall refuses Cloudflare's servers, GitHub's
// are accepted). The Worker handles sign-in and serves the page; all breadth maths happens in the
// browser (public/index.html) using reference levels the daily build publishes (data/refs.json).
//
// Secrets (set by the deploy workflow from GitHub secrets): GH_DISPATCH_TOKEN (fine-grained token,
// this repo only, Actions read/write), FP_TOTP_SECRET + FP_ENCRYPTION_KEY (sign the session cookie),
// LIVE_USERS ("name:code,name2:code2").

const REPO = "thebullear-stack/MarketBreadth";
const COOKIE = "bl_session";

// ---------------------------------------------------------------- time
function ist(d = new Date()) {
  const t = new Date(d.getTime() + 5.5 * 3600e3);
  return { date: t.toISOString().slice(0, 10), hm: t.toISOString().slice(11, 16), dow: t.getUTCDay(),
           mins: t.getUTCHours() * 60 + t.getUTCMinutes() };
}
const inSession = (n = ist()) => n.dow >= 1 && n.dow <= 5 && n.mins >= 9 * 60 + 14 && n.mins <= 15 * 60 + 36;

// ---------------------------------------------------------------- start a fetch on GitHub
// 5paisa's firewall refuses Cloudflare's servers ("Access Denied"), so prices are fetched by the
// GitHub Actions workflow live-fetch.yml (live/fetch.py), which writes KV "live" and "live_log".
// This Worker only starts it, with a fine-grained GitHub token (this repo, Actions read/write).
async function refresh(env, why) {
  const now = ist(), at = now.date + " " + now.hm;
  let log;
  if (!env.GH_DISPATCH_TOKEN) log = { at, why, ok: false, error: "GH_DISPATCH_TOKEN secret missing: add it in GitHub, then run Deploy Breadth Live" };
  else {
    const r = await fetch(`https://api.github.com/repos/${REPO}/actions/workflows/live-fetch.yml/dispatches`, {
      method: "POST",
      headers: { Authorization: `Bearer ${env.GH_DISPATCH_TOKEN}`, Accept: "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "breadth-live-worker", "Content-Type": "application/json" },
      body: JSON.stringify({ ref: "main", inputs: { why } }) });
    log = r.status === 204 ? { at, why, pending: true }
      : { at, why, ok: false, error: `GitHub refused to start the fetch: HTTP ${r.status} ${(await r.text()).slice(0, 120)}` };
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
    if (url.pathname === "/api/oc") return json((await env.KV.get("oc")) || "{}");
    if (url.pathname === "/api/paper") return json((await env.KV.get("paper")) || '{"trades":[]}');
    if (url.pathname === "/api/paperm") {   // monthly paper-trade archive (with 5-minute paths)
      const m = url.searchParams.get("m") || "";
      if (!/^\d{4}-\d{2}$/.test(m)) return json({ error: "m=YYYY-MM" }, 400);
      return json((await env.KV.get("paper_" + m)) || '{"trades":[]}');
    }
    if (url.pathname === "/api/journal") {   // each viewer's own option trades journal
      const key = "journal_" + who;
      if (req.method === "PUT") {
        const body = await req.text();
        if (body.length > 1000000) return json({ error: "journal too large" }, 413);
        try { const j = JSON.parse(body); if (!Array.isArray(j.trades)) throw 0; } catch { return json({ error: "bad journal" }, 400); }
        await env.KV.put(key, body);
        return json({ ok: true });
      }
      return json((await env.KV.get(key)) || '{"trades":[]}');
    }
    if (url.pathname === "/api/ochist") {   // archived 5-minute option chain snapshots of one day
      const d = url.searchParams.get("d") || "";
      if (!/^\d{4}-\d{2}-\d{2}$/.test(d)) return json({ error: "d=YYYY-MM-DD" }, 400);
      return json((await env.KV.get("oc_" + d)) || "{}");
    }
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
