// One-tap 👍 / 👎 votes for the daily deal email.
// The email links here with a signed link (?r=<deal ref>&v=like|pass&t=<signature>). Opening the link saves the
// vote (a short script presses "Save" for you, so link checkers that only fetch the page never vote), then
// offers an optional "why?" box. Votes are kept in Workers KV as key metadata; the daily run reads them with
// the Cloudflare API. VOTE_KEY (the signing key) is set by the daily run when it uploads this script.
const STYLE = `body{font-family:-apple-system,Segoe UI,sans-serif;max-width:480px;margin:40px auto;padding:0 18px;color:#1d1d1f}
h1{font-size:24px}textarea{width:100%;height:90px;font-size:16px;padding:8px;box-sizing:border-box}
button{font-size:17px;padding:10px 20px;border-radius:20px;border:1px solid #888;background:#fff;margin-top:10px}
.small{color:#666;font-size:14px}a{color:#0a58ca}`;
const LABEL = { like: "👍 Like", pass: "👎 Not for me" };
const DAYS_KEPT = 200;

async function sign(key, text) {
  const k = await crypto.subtle.importKey("raw", new TextEncoder().encode(key), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const sig = await crypto.subtle.sign("HMAC", k, new TextEncoder().encode(text));
  return [...new Uint8Array(sig)].map(b => b.toString(16).padStart(2, "0")).join("").slice(0, 20);
}
function same(a, b) {
  if (typeof a !== "string" || a.length !== b.length) return false;
  let d = 0;
  for (let i = 0; i < a.length; i++) d |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return d === 0;
}
function esc(s) {
  return String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function page(title, inner, status = 200) {
  return new Response(`<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>${esc(title)}</title><style>${STYLE}</style></head><body>${inner}</body></html>`,
    { status, headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store", "referrer-policy": "no-referrer" } });
}
function cutBytes(s, max) {            // KV metadata is limited, so keep a reason short
  let out = "";
  for (const ch of String(s || "").replace(/\s+/g, " ").trim()) {
    if (new TextEncoder().encode(out + ch).length > max) break;
    out += ch;
  }
  return out;
}
async function valid(env, r, v, t) {
  return /^[0-9a-f]{10}$/.test(r || "") && (v === "like" || v === "pass") && same(t, await sign(env.VOTE_KEY, `${r}:${v}`));
}
function hidden(f) {
  return Object.entries(f).map(([k, v]) => `<input type="hidden" name="${k}" value="${esc(v)}">`).join("");
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/health") return new Response("ok", { headers: { "cache-control": "no-store" } });
    if (url.pathname === "/robots.txt") return new Response("User-agent: *\nDisallow: /\n");
    if (url.pathname !== "/v" && url.pathname !== "/why") return page("Not found", "<p>Nothing here.</p>", 404);

    const f = request.method === "POST" ? Object.fromEntries(await request.formData()) : Object.fromEntries(url.searchParams);
    const { r, v, t } = f;
    if (!(await valid(env, r, v, t))) return page("Link not valid", "<h1>That link isn't valid</h1><p>Open it again from the deal email.</p>", 400);
    const base = { r, v, t };

    if (url.pathname === "/v" && request.method !== "POST") {
      // Pressed for you by the script; shown as a button if scripts are off.
      return page("Saving…", `<form method="post" action="/v">${hidden(base)}
<p>Saving ${LABEL[v]}…</p><noscript><button>Save ${LABEL[v]}</button></noscript></form>
<script>document.forms[0].submit()</script>`);
    }

    let id = f.id;
    if (!/^v:\d{13}:[0-9a-z]{6}$/.test(id || "")) {
      id = `v:${Date.now()}:${Math.random().toString(36).slice(2, 8).padEnd(6, "0")}`;
    }
    const prev = (await env.VOTES.getWithMetadata(id)).metadata || {};
    const meta = { r, v, at: prev.at || new Date().toISOString(), why: prev.why || "" };
    if (url.pathname === "/why") meta.why = cutBytes(f.why, 600);
    await env.VOTES.put(id, "", { metadata: meta, expirationTtl: DAYS_KEPT * 86400 });

    const other = v === "like" ? "pass" : "like";
    const switchLink = `/v?r=${r}&v=${other}&t=${await sign(env.VOTE_KEY, `${r}:${other}`)}`;
    if (url.pathname === "/why") {
      return page("Thanks", `<h1>Thanks, saved</h1><p>${LABEL[v]}${meta.why ? `: “${esc(meta.why)}”` : ""}</p>
<p class="small">You can close this page. Tomorrow's email will use it.</p>`);
    }
    return page("Saved", `<h1>Saved: ${LABEL[v]}</h1>
<form method="post" action="/why">${hidden({ ...base, id })}
<label for="why">Why? (optional) The search learns from your words, like “too shiny” or “love the color”.</label>
<textarea id="why" name="why" maxlength="400"></textarea><button>Save reason</button></form>
<p class="small">Tapped by mistake? <a href="${switchLink}">Change to ${LABEL[other]}</a></p>`);
  },
};
