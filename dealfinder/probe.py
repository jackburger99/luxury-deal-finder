"""Check which marketplaces can be read from this computer/network, and that the AI key works.

  python -m dealfinder.probe                 # every enabled marketplace
  python -m dealfinder.probe grailed vinted  # just some
  python -m dealfinder.probe --ai            # list Gemini models for your key and read one sample listing
  python -m dealfinder.probe --readers       # test the backup AI readers (Cloudflare, Mistral, OpenRouter, Groq)

For each site it opens one results page and one listing (with the usual robots.txt
checks and delays) and prints what it found. Nothing is saved."""
from __future__ import annotations

import argparse
import re
import json
import os
import sys

from .config import load_config
from .http import allowed_by_robots
from .extract import listing_prompt
from .models import Listing
from .sources.marketplaces import Fetcher, fill, find_listing_links, looks_blocked, meta_tags, parse_listing


def probe_site(cfg, name: str, site: dict, defaults: dict) -> None:
    b, cat, q = cfg.search_pairs()[0]
    for pb, pc, pq in cfg.search_pairs():
        if site.get("only_categories") and pc not in site["only_categories"]:
            continue
        if "{cat}" in site["list_url"] and pc not in (site.get("categories") or {}):
            continue
        b, cat, q = pb, pc, pq
        break
    url = fill(site["list_url"], b.name, q, str((site.get("categories") or {}).get(cat, "")), site.get("brand_slugs"))
    print(f"\n== {name}\n   results page: {url}")
    if not allowed_by_robots(url):
        print("   robots.txt: DISALLOWED - this site will be skipped")
        return
    f = Fetcher(float(site.get("delay_seconds", defaults.get("delay_seconds", 6))),
                site.get("render", defaults.get("render", "auto")))
    try:
        page = f.get(url)
        links = find_listing_links(page.html, url, site["listing_pattern"])
        how = "plain"
        if not links and f.can_render:
            page = f.get(url, render=True)
            links = find_listing_links(page.html, url, site["listing_pattern"])
            how = "headless browser"
        print(f"   HTTP {page.status} ({how}), {len(page.html):,} bytes, {len(links)} listing links")
        if not links:
            why = page.blocked or looks_blocked(page.status, page.html)
            if page.status == 0:
                print("   -> could not connect (network error or timeout)")
            elif page.status == 404:
                print("   -> page not found; the list_url for this site may need updating")
            else:
                print(f"   -> {'BLOCKED: ' + why if why else 'no listing links found; listing_pattern may need updating'}")
            if not f.can_render:
                print("   (Playwright not installed, so JavaScript pages can't be tried: pip install playwright && playwright install chromium)")
            return
        link, lid = links[0]
        print(f"   first listing: {link}")
        if not allowed_by_robots(link):
            print("   robots.txt: listing pages DISALLOWED")
            return
        lp = f.get(link)
        l = parse_listing(lp.html, link, name, lid, price_text=site.get("price_text"))
        if l is None and f.can_render:
            lp = f.get(link, render=True)
            l = parse_listing(lp.html, link, name, lid, price_text=site.get("price_text"))
        if l is None and lp.html:
            from .sources.ebay import html_to_text
            t = html_to_text(re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", lp.html))
            print("   page <title>:", (re.search(r"(?is)<title>(.*?)</title>", lp.html) or [None, ""])[1][:120])
            print("   h1:", [re.sub(r"<[^>]+>", "", h)[:100] for h in re.findall(r"(?is)<h1[^>]*>(.*?)</h1>", lp.html)][:3])
            print("   og/meta:", {k: v[:80] for k, v in meta_tags(lp.html).items() if "title" in k or "price" in k or "image" in k})
            for m in list(re.finditer(r"\$\s?[\d,]+(?:\.\d\d)?", t))[:6]:
                print("   price text:", repr(t[max(0, m.start() - 80): m.end() + 40]))
        if l is None:
            why = lp.blocked or looks_blocked(lp.status, lp.html)
            print(f"   -> listing HTTP {lp.status}: {'BLOCKED: ' + why if why else 'no title/price found'}")
            return
        print(f"   OK: {l.title[:70]!r}  {l.price} {l.currency}  sold={l.sold}  auction={l.is_auction} ends={l.end_time}"
              f"  description {len(l.description)} chars")
    finally:
        f.close()


def probe_ai(cfg) -> None:
    from .gemini import GeminiExtractor, list_models
    g = cfg.settings.get("ai", {}).get("gemini", {})
    wanted = g.get("models", [])
    have = list_models()
    print("Gemini models your key can use:", ", ".join(m for m in have if "lite" in m or "flash" in m) or have)
    for m in wanted:
        print(f"  {m}: {'available' if m in have else 'NOT FOUND - pick an id from the list above'}")
    ex = GeminiExtractor([m for m in wanted if m in have] or have[:1], batch_size=1, min_interval=0)
    sample = Listing(source="test", source_id="1", url="https://example.com", title="Edward Green Chelsea black calf oxford 10E",
                     price=420, currency="USD", description="Worn twice, excellent condition, original sole. UK 10 E fitting.",
                     category_hint="dress_shoes")
    res = ex.extract_batch([("test:1", sample)])[0]
    print("Sample reading:", res.data if res.data else f"FAILED ({res.error})")


def _samples() -> list[tuple[str, Listing]]:
    rows = [
        ("Edward Green Chelsea black calf oxford 10E", 420, "dress_shoes",
         "Worn twice, excellent condition, original sole. UK 10 E fitting."),
        ("Charvet white cotton dress shirt 16 35 French cuff", 95, "dress_shirt",
         "Made in France. Collar 16, sleeve 35. Pre-owned, very good, no stains."),
        ("Brioni navy wool suit 42R flat front trousers 34W", 650, "suit",
         "Super 150s wool, jacket 42 regular, trousers 34 waist 30 inseam. New without tags."),
        ("Hermes black leather belt 32mm reversible H buckle size 90", 380, "belt",
         "Size 90 cm. Light marks on the buckle, leather good."),
    ]
    return [(f"test:{i}", Listing(source="test", source_id=str(i), url=f"https://example.com/{i}", title=t,
                                  price=p, currency="USD", description=d, category_hint=c))
            for i, (t, p, c, d) in enumerate(rows, 1)]


def _probe_gemma(key: str) -> None:
    """Gemma models on the Gemini key have their own free quota; read the sample batch with each (2 requests)."""
    import time
    from .gemini import GeminiExtractor
    items = _samples()
    for m in ["gemma-4-31b-it", "gemma-4-26b-a4b-it"]:
        g = GeminiExtractor([m], batch_size=8, api_key=key, max_requests_per_model=2)
        t = time.monotonic()
        res = g.extract_batch(items)
        ok = [r for r in res if r.data]
        print(f"\n===== gemini {m}: {len(ok)} of {len(res)} read in {time.monotonic() - t:.0f}s;"
              f" errors: {sorted({r.error for r in res if r.error})}")
        if ok:
            d = ok[0].data
            print("  first:", {k: d.get(k) for k in ("is_relevant", "category", "brand", "item_type", "condition_grade")},
                  "sizes:", d.get("sizes"))


def probe_readers(cfg) -> None:
    """Send one small batch to every backup reader whose key is set (never Gemini) and print exactly what came
    back, plus each service's free allowance where it reports one. Keys and account ids are never printed."""
    import time
    import requests
    from .main import make_extractor
    gemini_key = os.environ.pop("GEMINI_API_KEY", None)
    if gemini_key:
        _probe_gemma(gemini_key)
    try:
        ex = make_extractor(cfg)
    except KeyError:
        print("No backup reader keys are set.")
        return
    readers = getattr(ex, "readers", [ex])
    items = _samples()
    for r in readers:
        print(f"\n===== {r.label}: models {r.models}, batch {r.batch_size}, mode {r.schema_mode}")
        if r.label == "openrouter":
            try:
                k = requests.get("https://openrouter.ai/api/v1/key", timeout=30,
                                 headers={"Authorization": f"Bearer {r.api_key}"}).json().get("data") or {}
                print("  free-model requests today:", k.get("free_model_daily_requests"), "| free tier:", k.get("is_free_tier"))
                free = requests.get("https://openrouter.ai/api/v1/models", timeout=30).json().get("data") or []
                free = [m for m in free if str(m.get("id", "")).endswith(":free")]
                print(f"  {len(free)} free models now:")
                for m in sorted(free, key=lambda m: -(m.get("context_length") or 0)):
                    sp = m.get("supported_parameters") or []
                    print(f"    {m['id']}  ctx={m.get('context_length')}  "
                          f"json={'response_format' in sp}  schema={'structured_outputs' in sp}")
            except Exception as e:   # diagnostics only
                print("  could not read OpenRouter account info:", e)
        if r.label == "cloudflare":
            try:
                acct = os.environ["CLOUDFLARE_ACCOUNT_ID"]
                j = requests.get(f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/models/search",
                                 params={"task": "Text Generation", "per_page": 100}, timeout=30,
                                 headers={"Authorization": f"Bearer {r.api_key}"}).json()
                names = sorted(m.get("name", "") for m in (j.get("result") or []))
                print(f"  {len(names)} text models:", ", ".join(names))
            except Exception as e:
                print("  could not list Cloudflare models:", e)
        for model in r.models:
            for mode in dict.fromkeys([r.schema_mode, "prompt", "plain"]):
                r.schema_mode = mode
                prompt = "\n\n".join(f"=== Listing id={i + 1} ===\n{listing_prompt(l, r.char_limit)}"
                                       for i, (_, l) in enumerate(items[:r.batch_size]))
                t = time.monotonic()
                try:
                    resp = r.session.post(r.api_url, json=r._body(model, prompt, min(len(items), r.batch_size)),
                                          timeout=180, headers={"Authorization": f"Bearer {r.api_key}"})
                except requests.RequestException as e:
                    print(f"  {model} [{mode}]: network error {e}")
                    continue
                secs = time.monotonic() - t
                if resp.status_code != 200:
                    try:
                        err = json.dumps(resp.json())[:600]
                    except ValueError:
                        err = resp.text[:600]
                    print(f"  {model} [{mode}]: HTTP {resp.status_code} in {secs:.0f}s retry-after={resp.headers.get('retry-after')}: {err}")
                    continue
                data = resp.json()
                status, results = r._parse(data)
                ch = (data.get("choices") or [{}])[0]
                text = ((ch.get("message") or {}).get("content") or "")
                ok = sum(1 for x in results if isinstance(x, dict) and "is_relevant" in x)
                print(f"  {model} [{mode}]: HTTP 200 in {secs:.0f}s, parse={status}, listings read={ok}, "
                      f"finish={ch.get('finish_reason')}, usage={data.get('usage')}")
                print("    answer starts:", repr(text[:300]))
                if status != "ok":
                    print("    answer ends:", repr(text[-300:]))
                time.sleep(4)


def _gsa_lots(data):
    from .sources.gsa_auctions import lots_from
    return lots_from(data)


def probe_gsa(cfg) -> None:
    """One call to the GSA Auctions API (GSA_API_KEY, or the public DEMO_KEY for a one-off check): field names,
    a sample lot and the lots that name one of our brands. The key is never printed."""
    import requests
    from .sources.gsa_auctions import API, GsaAuctionsSource
    key = os.environ.get("GSA_API_KEY") or "DEMO_KEY"
    try:
        r = requests.get(API, params={"api_key": key, "format": "JSON"}, timeout=60)
        print("GSA HTTP", r.status_code, "| key:", "own" if key != "DEMO_KEY" else "DEMO_KEY",
              "| type:", r.headers.get("content-type"))
        data = r.json()
        print("top level:", type(data).__name__, sorted(data)[:20] if isinstance(data, dict) else len(data))
        print("start:", r.text[:300].replace(key, "<key>"))
        lots = _gsa_lots(data)
    except Exception as e:
        print("GSA failed:", type(e).__name__)
        return
    print(f"{len(lots)} open lots")
    if lots:
        print("fields:", sorted(lots[0]))
        print("sample:", {k: lots[0].get(k) for k in ("itemName", "highBidAmount", "reserve", "aucIncrement",
                                                       "aucEndDt", "locationCity", "locationST", "itemDescURL")})
    src = GsaAuctionsSource(cfg, None)
    hits = [l for l in (src._listing(x) for x in lots) if l]
    print(f"{len(hits)} lots name one of our brands")
    for l in hits[:15]:
        print("  ", l.title[:70], "|", l.price, "|", l.end_time, "|", l.site)
    words = ("cloth", "apparel", "shoe", "jacket", "coat", "suit", "jewel", "watch", "handbag", "leather")
    print("clothing-like lots:", [x.get("itemName") for x in lots
                                  if any(w in (str(x.get("itemName")) + " " + str(x.get("lotInfo"))).lower()
                                         for w in words)][:25])


def probe_collectibles(cfg) -> None:
    import tempfile
    from .collectibles import Collectibles, CollectiblesAI, load_conf
    from .db import DB
    from .sources.ebay import EbaySource
    import logging
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    conf = load_conf()
    for c in conf["categories"].values():
        c["queries"] = c["queries"][:2]
    conf["caps"].update({"max_new_per_run": 24, "max_research_per_run": 2, "max_ebay_calls": 16, "max_minutes": 12})
    db = DB(tempfile.mkdtemp() + "/probe.db")
    eb = EbaySource(cfg, db)
    try:
        from .gemini import list_models
        print("Flash and Gemma models this key can use:",
              [m for m in list_models() if "flash" in m or "gemma" in m])
    except Exception as e:
        print("could not list models:", type(e).__name__)
    coll = Collectibles(db, conf, CollectiblesAI(conf, models=conf["ai"]["triage_models"]),
                        research_ai=CollectiblesAI(conf))
    print("photo check models:", conf["ai"]["triage_models"], "| in-depth models:", conf["ai"]["research_models"])
    stats = coll.run(eb, None)
    if not stats["researched"]:   # nothing looked promising: still try one in-depth look so it is tested
        row = db.conn.execute("SELECT key, payload, triage FROM collectibles WHERE triage IS NOT NULL "
                              "ORDER BY CAST(json_extract(triage, '$.value_low_usd') AS REAL) / price_usd DESC LIMIT 1").fetchone()
        if row:
            from .collectibles import Item
            it = Item(**json.loads(row[1]))
            coll._ebay_detail(eb, it, __import__("dealfinder.collectibles", fromlist=["Budget"]).Budget(conf))
            try:
                res = coll._look_up(it, json.loads(row[2]))
            except Exception as e:
                print("in-depth look failed:", type(e).__name__)
                res = None
            if res:
                res["verdict_by_rules"] = coll.judge(res, it.price, it.source)
                db.conn.execute("UPDATE collectibles SET research=? WHERE key=?", (json.dumps(res), row[0]))
    print("stats:", stats, "| models that failed or ran out:", sorted(coll.ai.dead | coll.rai.dead),
          "| no Google Search on:", sorted(coll.rai.no_search))
    for key, title, price, triage, verdict in db.conn.execute(
            "SELECT key, title, price_usd, triage, verdict FROM collectibles ORDER BY triage IS NULL, key").fetchall()[:30]:
        t = json.loads(triage) if triage else {}
        print(f"- ${price:,.0f} {title[:70]!r} -> {t.get('identified_as', '-')!s:.70} "
              f"${t.get('value_low_usd', '?')}-{t.get('value_high_usd', '?')} | {verdict}")
    for f in coll.for_report() + [dict(zip(("title", "research"), r)) for r in db.conn.execute(
            "SELECT title, research FROM collectibles WHERE research IS NOT NULL").fetchall()]:
        r = json.loads(f["research"]) if "research" in f else f
        print("\nRESEARCHED:", f.get("title", "")[:90])
        print({k: r.get(k) for k in ("identified_as", "value_low_usd", "value_high_usd", "verdict", "confidence",
                                     "authenticity", "comparables", "google_queries", "ebay_asking", "caveat")})


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sites", nargs="*")
    ap.add_argument("--ai", action="store_true", help="check the Gemini key and models instead")
    ap.add_argument("--readers", action="store_true", help="test every backup AI reader whose key is set")
    ap.add_argument("--gsa", action="store_true", help="one call to the GSA Auctions API")
    ap.add_argument("--public-surplus", action="store_true", help="read Public Surplus's category pages once")
    ap.add_argument("--site-run", nargs="+", metavar=("SITE", "BRAND"),
                    help="run one marketplace exactly as the daily run does, for the given brands")
    ap.add_argument("--collectibles", action="store_true",
                    help="run the collectibles step once, small (one eBay search per category, 2 in-depth looks)")
    ap.add_argument("--raw", nargs="+", metavar="URL",
                    help="fetch public pages once (robots.txt checked) and print status and a slice of the HTML")
    args = ap.parse_args(argv)
    if args.raw:
        import re as _re, time as _time
        from .http import SESSION, allowed_by_robots
        for u in args.raw:
            ok = allowed_by_robots(u)
            print("\n=== ", u, "robots allows:", ok)
            if not ok:
                continue
            r = SESSION.get(u, timeout=30)
            t = r.text
            print("status", r.status_code, "bytes", len(t))
            i = max(0, t.find("Current High Bid") - 4000)
            print(_re.sub(r"\n\s*\n+", "\n", t[i:i + 6000]))
            _time.sleep(6)
        return 0
    cfg = load_config()
    if args.collectibles:
        probe_collectibles(cfg)
        return 0
    if args.ai:
        probe_ai(cfg)
        return 0
    if args.readers:
        probe_readers(cfg)
        return 0
    if args.gsa:
        probe_gsa(cfg)
        return 0
    if args.site_run:
        from .sources.marketplaces import MarketplaceSource
        name, brands = args.site_run[0], args.site_run[1:]
        site = (cfg.marketplaces or {})["sites"][name]
        src = MarketplaceSource.__new__(MarketplaceSource)
        src.cfg, src.db, src.settings = cfg, None, {}
        src.defaults = (cfg.marketplaces or {}).get("defaults", {})
        src.site_stats, src.stats = {}, {"queries": 0, "listings": 0, "errors": 0}
        site = {**site, "max_listing_pages": 8}
        jobs = [(b, None, fill(site["list_url"], b)) for b in brands]
        out = src._run_site(name, site, jobs, set())
        print(name, src.site_stats.get(name))
        for l in out:
            print("  ", l.title[:70], "|", l.price, "| auction", l.is_auction, l.end_time, "|", l.url[:90])
        return 0
    if args.public_surplus:
        from .sources.public_surplus import PublicSurplusSource
        src = PublicSurplusSource(cfg, None)
        src.settings = {**src.settings, "max_pages_per_category": 2}
        hits = list(src.search())
        print("public_surplus:", src.stats, f"{len(hits)} lots name a brand")
        for l in hits[:10]:
            l = src.enrich(l)
            print("  ", l.title[:60], "|", l.price, "|", l.end_time, "|", l.site, "| desc chars", len(l.description))
        return 0
    mk = cfg.marketplaces or {}
    for name, site in (mk.get("sites") or {}).items():
        if args.sites and name not in args.sites:
            continue
        if not args.sites and not site.get("enabled", True):
            continue
        probe_site(cfg, name, site, mk.get("defaults", {}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
