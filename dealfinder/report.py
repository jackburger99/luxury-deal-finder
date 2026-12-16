"""Daily HTML report (published to GitHub Pages) and the email version."""
from __future__ import annotations

import html
from datetime import datetime
from typing import Any
from urllib.parse import quote_plus

CSS = """
:root{--ink:#1d1d1f;--mute:#6e6e73;--line:#e5e5ea;--bg:#fafaf8;--card:#fff;--good:#1f7a4d;--warn:#a15c00;--bad:#b42318}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;color:var(--ink);background:var(--bg)}
main{max-width:1100px;margin:0 auto;padding:24px 16px 60px}
h1{font:600 26px/1.2 Georgia,"Times New Roman",serif;margin:0 0 4px}h2{font:600 19px Georgia,serif;margin:36px 0 12px}
.sub{color:var(--mute);margin:0 0 18px}.banner{background:#fff7e6;border:1px solid #f3d9a4;border-radius:10px;padding:12px 14px;margin:12px 0}
.stats{display:flex;flex-wrap:wrap;gap:10px;margin:14px 0}.stat{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px}
.stat b{display:block;font-size:20px}.stat span{color:var(--mute);font-size:13px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(310px,1fr));gap:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden;display:flex;flex-direction:column}
.card img{width:100%;height:230px;object-fit:cover;background:#f0f0f0}.body{padding:12px 14px;display:flex;flex-direction:column;gap:6px;flex:1}
.brand{font-weight:600;font-size:13px;letter-spacing:.04em;text-transform:uppercase;color:var(--mute)}
.title{font-weight:600}.price{font-size:22px;font-weight:700}.was{color:var(--mute);text-decoration:line-through;font-size:14px;margin-left:6px}
.pct{display:inline-block;background:#e8f5ee;color:var(--good);font-weight:700;border-radius:6px;padding:2px 8px;font-size:13px}
.meta{color:var(--mute);font-size:13px}.flag{color:var(--warn);font-size:13px}.bad{color:var(--bad)}
.btn{margin-top:auto;display:inline-block;text-align:center;background:var(--ink);color:#fff;text-decoration:none;border-radius:8px;padding:9px 12px;font-weight:600}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden;font-size:14px}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--mute);font-weight:600;font-size:12px;text-transform:uppercase}
td.num{text-align:right;white-space:nowrap}a{color:inherit}
.empty{background:var(--card);border:1px dashed var(--line);border-radius:12px;padding:22px;color:var(--mute)}
"""

e = html.escape


def money(x: Any) -> str:
    return "—" if x is None else f"${x:,.0f}"


def _flags(d: dict) -> str:
    out = []
    if d.get("size_status") == "close":
        out.append(f"Fit check: {e(d.get('size_note') or '')}")
    if d.get("deal_basis") == "retail":
        out.append("Compared with original retail (not enough comparable listings yet)")
    for f in d.get("red_flags") or []:
        out.append(e(f))
    if d.get("is_auction"):
        end = str(d.get('end_time') or '')
        zone = " UTC" if end.endswith(("Z", "+00:00")) else " (site's local time)" if end else ""
        out.append(f"Auction: current bid; ends {e(end[:16].replace('T', ' '))}{zone}")
    return "".join(f'<div class="flag">⚑ {x}</div>' for x in out)


def _label(c: dict) -> str:
    t = c['title'][:90]
    return t if t.lower().startswith(c['brand'].lower()) else f"{c['brand']}: {t}"


def card(d: dict) -> str:
    img = f'<img src="{e(d["image"])}" alt="" loading="lazy">' if d.get("image") else ""
    was = d.get("baseline") if d.get("deal_basis") == "comps" else d.get("retail")
    label = "estimated sold price" if d.get("deal_basis") == "comps" else "retail"
    return f"""<div class="card">{img}<div class="body">
<div class="brand">{e(d['brand'])} · {e(d['category_label'])}</div>
<div class="title">{e(d['title'][:140])}</div>
<div><span class="price">{money(d['price'])}</span><span class="was" title="{label}">{money(was)}</span>
 <span class="pct">{d['discount_pct']:.0f}% below</span></div>
<div class="meta">{e(d.get('item_type') or '')}{' · ' if d.get('item_type') else ''}{e(d.get('condition_label',''))} · {e(d.get('size_note') or 'size n/a')} · {e(d.get('site') or '')}</div>
<div class="meta">{e(d.get('basis') or '')}</div>
{f'<div class="meta">{e(d["summary"])}</div>' if d.get('summary') else ''}
{_flags(d)}
<a class="btn" href="{e(d['url'])}" target="_blank" rel="noopener">View listing</a></div></div>"""


CONF_WORDS = {"high": "high confidence", "medium": "medium confidence", "low": "low confidence"}


def find_block(f: dict, page: bool = False) -> str:
    """One collectible: what the AI thinks it is, value range, sold comparables, verdict, confidence, caveat."""
    p = "style='margin:4px 0'" if not page else ""
    cost = f["price"] * (1 + (f.get("premium") or 0))
    head = (f"<b>{e(f['category_label'])}</b> · {e(f.get('site') or '')}"
            f"{' · auction, current bid' if f.get('is_auction') else ''}")
    if f.get("is_auction") and f.get("end_time"):
        head += f", ends {e(str(f['end_time'])[:16].replace('T', ' '))} UTC"
    value = f"{money(f.get('value_low_usd'))}–{money(f.get('value_high_usd'))}"
    verdict = "Likely bargain" if f["verdict"] == "bargain" else "Worth a closer look"
    lines = [
        head,
        f"<a href='{e(f['url'])}'>{e(f['title'][:140])}</a>",
        f"<b>{money(f['price'])}</b>{f' (about {money(cost)} with buyer premium)' if f.get('premium') else ''}"
        f" · AI value estimate <b>{value}</b> · <b style='color:#1f7a4d'>{verdict}</b>, "
        f"{e(CONF_WORDS.get(f.get('confidence'), 'unknown confidence'))}",
        f"AI thinks it is: {e(str(f.get('identified_as') or '')[:300])}",
    ]
    # Comparables are shown only when they came from a Google Search; from memory they may be made up.
    comps = [c for c in f.get("comparables") or [] if isinstance(c, dict)][:3] if f.get("looked_up_online") else []
    if comps:
        lines.append("Sold comparables: " + "; ".join(
            f"{e(str(c.get('venue') or ''))} {e(str(c.get('date') or ''))} {money(c.get('price_usd'))}"
            + (f" ({e(str(c.get('note'))[:80])})" if c.get('note') else '') for c in comps))
    if f.get("ebay_asking"):
        a = f["ebay_asking"]
        lines.append(f"eBay asking prices for similar items now: median {money(a.get('median_usd'))} ({a.get('count')} listings)")
    if not f.get("looked_up_online"):
        lines.append("Value from the AI's own knowledge; no online price lookup this time.")
    lines.append(f"<span style='color:#a15c00'>⚑ {e(str(f.get('caveat') or 'Check authenticity before buying.')[:300])}"
                 " AI identification from photos, not verified by an expert.</span>")
    src = [s for s in f.get("sources") or [] if s.get("uri")][:4]
    if src:
        lines.append("Sources: " + ", ".join(f"<a href='{e(s['uri'])}'>{e(s.get('title') or 'link')}</a>" for s in src))
    if f.get("google_queries"):
        lines.append("Google searches: " + ", ".join(
            f"<a href='https://www.google.com/search?q={quote_plus(q)}'>{e(q)}</a>" for q in f["google_queries"]))
    if page and f.get("search_widget"):
        lines.append(f["search_widget"])
    return "".join(f"<div {p}>{x}</div>" for x in lines)


def render_html(deals: list[dict], close_calls: list[dict], stats: dict, title: str,
                finds: list[dict] | None = None) -> str:
    now = datetime.now().strftime("%A, %B %-d, %Y")
    lo, hi = stats.get("watch_pct", 25), stats.get("min_pct", 35)
    banner = ""
    if stats.get("history_days", 0) < 21:
        banner = ("<div class='banner'><b>Learning period.</b> The program is still building price history "
                  f"({stats.get('history_days', 0)} days so far). Discounts become reliable after about 3 weeks; "
                  "until then most items show 'not enough comparable listings yet'.</div>")
    stat_items = [
        ("Deals today", stats.get("deals", 0)),
        ("Listings checked", f"{stats.get('listings_seen', 0):,}"),
        ("New listings read by AI", f"{stats.get('ai_reads', 0):,}"),
        ("AI cost today", f"${stats.get('ai_cost_usd', 0):.2f}"),
        ("Waiting for AI", f"{stats.get('ai_backlog', 0):,}"),
        ("Price history", f"{stats.get('history_days', 0)} days"),
    ]
    stats_html = "".join(f"<div class='stat'><b>{v}</b><span>{k}</span></div>" for k, v in stat_items)
    deals_html = (f"<div class='grid'>{''.join(card(d) for d in deals)}</div>" if deals
                  else f"<div class='empty'>No listings are {hi:.0f}%+ below what similar items sell for today. That's normal; real deals at this level are rare.</div>")
    rows = "".join(
        f"<tr><td><a href='{e(c['url'])}' target='_blank' rel='noopener'>{e(_label(c))}</a>"
        f"<div class='meta'>{e(c.get('condition_label',''))} · {e(c.get('size_note') or '')} · {e(c.get('site') or '')}</div></td>"
        f"<td class='num'>{money(c['price'])}</td><td class='num'>{money(c.get('baseline') or c.get('retail'))}</td>"
        f"<td class='num'>{c['discount_pct']:.0f}%</td></tr>"
        for c in close_calls
    )
    close_html = (f"<table><tr><th>Item</th><th>Price</th><th>Sells for</th><th>Below</th></tr>{rows}</table>"
                  if close_calls else "<div class='empty'>None today.</div>")
    finds_html = ("".join(f"<div class='card' style='padding:12px 14px;margin-bottom:12px'>{find_block(f, True)}</div>"
                          for f in finds) if finds else "<div class='empty'>No likely collectible bargains today.</div>")
    src_rows = "".join(
        f"<tr><td>{e(name)}</td><td>{e(s.get('status',''))}</td><td class='num'>{s.get('queries',0):,}</td>"
        f"<td class='num'>{s.get('listings',0):,}</td><td class='num'>{s.get('errors',0)}</td></tr>"
        for name, s in (stats.get("sources") or {}).items()
    )
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(title)}</title><style>{CSS}</style></head>
<body><main><h1>{e(title)}</h1><p class="sub">{now} · luxury menswear in your sizes, at least {hi:.0f}% below what similar items in the same condition sell for</p>
{banner}<div class="stats">{stats_html}</div>
<h2>Deals</h2>{deals_html}
<h2>Close calls ({lo:.0f}–{hi:.0f}% below)</h2>{close_html}
<h2>Collectibles: coins, watches, Hebrew books, Judaica</h2>{finds_html}
<h2>Sources</h2><table><tr><th>Source</th><th>Status</th><th>Searches</th><th>Listings</th><th>Errors</th></tr>{src_rows}</table>
</main></body></html>"""


def render_email(deals: list[dict], report_url: str | None, stats: dict | None = None,
                 finds: list[dict] | None = None, vote_to: str | None = None,
                 taste: dict | None = None, vote_site=None) -> tuple[str, str]:
    from .taste import vote_links
    finds = finds or []
    subject = (f"{len(deals)} luxury deal{'s' if len(deals) != 1 else ''} in your size" if deals
               else "No new luxury deals today")
    if finds:
        subject += f" + {len(finds)} collectible find{'s' if len(finds) != 1 else ''}"
    def row(d: dict) -> str:
        return (f"<tr><td style='padding:10px 0;border-bottom:1px solid #eee'>"
                f"<b>{e(d['brand'])}</b>{' · ' + e(d['item_type']) if d.get('item_type') else ''}<br>"
                f"<a href='{e(d['url'])}'>{e(d['title'][:120])}</a><br>"
                f"<b>{money(d['price'])}</b> vs {money(d.get('baseline') or d.get('retail'))} {'usual sold price' if d.get('deal_basis') == 'comps' else 'retail'}, "
                f"<b style='color:#1f7a4d'>{d['discount_pct']:.0f}% below</b><br>"
                f"<span style='color:#666'>{e(d.get('condition_label',''))} · {e(d.get('size_note') or '')} · {e(d.get('site') or '')}</span>"
                + "".join(f"<br><span style='color:#a15c00'>⚑ {e(f)}</span>" for f in (d.get('red_flags') or []))
                + vote_links(d, vote_to, vote_site)
                + "</td></tr>")

    # Grouped by item type (an email can't re-sort when tapped), in a fixed order, with a count line on top.
    order = ["suit", "dress_shirt", "trousers", "dress_shoes", "belt", "bag"]
    groups: dict[str, list[dict]] = {}
    for d in deals:
        groups.setdefault(d.get("category") or "other", []).append(d)
    cats = sorted(groups, key=lambda c: order.index(c) if c in order else len(order))
    toc = " · ".join(f"{e(groups[c][0].get('category_label') or c)} {len(groups[c])}" for c in cats)
    items = (f"<tr><td style='color:#666;font-size:13px;padding-bottom:6px'>By type: {toc}</td></tr>" if len(cats) > 1 else "")
    for c in cats:
        items += (f"<tr><td style='padding:18px 0 4px;font-size:17px;font-weight:700;border-bottom:2px solid #1d1d1f'>"
                  f"{e(groups[c][0].get('category_label') or c)} ({len(groups[c])})</td></tr>")
        items += "".join(row(d) for d in groups[c])
    link = f"<p><a href='{e(report_url)}'>Full report</a></p>" if report_url else ""
    if not deals:
        items = (f"<tr><td>The search ran. Nothing new was {(stats or {}).get('min_pct', 35):.0f}% or more below "
                 "what similar items sell for.</td></tr>")
    foot = ""
    if stats is not None:
        names = {"gemini": "Gemini", "cloudflare": "Cloudflare", "mistral": "Mistral", "openrouter": "OpenRouter", "groq": "Groq"}
        by = stats.get("ai_by_reader") or {}
        reads = " · ".join(f"{names.get(k, k)} {v:,}" for k, v in by.items()) or "none"
        foot = (f"<p style='color:#666;font-size:13px;border-top:1px solid #eee;padding-top:8px'>"
                f"Listings read by AI today: {reads} · Left unread: {stats.get('ai_backlog', 0):,} · "
                f"Run time: {stats.get('run_minutes', 0)} min</p>")
    coll = ""
    if finds:
        rows = "".join(f"<tr><td style='padding:10px 0;border-bottom:1px solid #eee'>{find_block(f)}</td></tr>" for f in finds[:15])
        coll = (f"<h3>Collectibles: coins, watches, Hebrew books, Judaica</h3>"
                f"<p style='color:#666;font-size:13px'>Picked by AI from the photos and sold-price searches. "
                f"Treat values as a starting point and check authenticity before bidding.</p><table width='100%'>{rows}</table>")
    if stats is not None and stats.get("collectibles"):
        c = stats["collectibles"]
        foot += (f"<p style='color:#666;font-size:13px'>Collectibles: {c.get('new', 0):,} new listings, "
                 f"{c.get('photo_checked', 0):,} photo-checked, {c.get('researched', 0)} researched"
                 f"{'' if c.get('status', 'ok') == 'ok' else ' · ' + e(str(c.get('status')))}</p>")
    intro = ""
    one_tap = bool(vote_site is not None and getattr(vote_site, 'ready', False))
    if (vote_to or one_tap) and deals:
        t = taste or {}
        if t.get("ready"):
            note = (f"Sorted by your taste, from {t.get('likes', 0)} likes and {t.get('passes', 0)} passes: "
                    f"likely favourites first, ones like your passes lower down."
                    + (f" {t['hidden']} deal{'s' if t['hidden'] != 1 else ''} that look like ones you passed on "
                       f"{'were' if t['hidden'] != 1 else 'was'} left out." if t.get("hidden") else ""))
        else:
            how = ("Tap 👍 or 👎 under a deal. You can add a reason on the page that opens." if one_tap else
                   "Tap 👍 or 👎 under a deal, then press Send on the email that opens.")
            note = (f"{how} So far: "
                    f"{t.get('likes', 0)} likes, {t.get('passes', 0)} passes. Sorting by your taste starts after "
                    f"20 taps, with at least 5 of each.")
        intro = f"<p style='color:#666;font-size:13px'>{e(note)}</p>"
    body = f"<div style='font-family:-apple-system,Segoe UI,sans-serif;max-width:640px'><h2>{e(subject)}</h2>{intro}<table width='100%'>{items}</table>{coll}{link}{foot}</div>"
    return subject, body
