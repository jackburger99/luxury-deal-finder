"""Check which marketplaces can be read from this computer/network, and that the AI key works.

  python -m dealfinder.probe                 # every enabled marketplace
  python -m dealfinder.probe grailed vinted  # just some
  python -m dealfinder.probe --ai            # list Gemini models for your key and read one sample listing

For each site it opens one results page and one listing (with the usual robots.txt
checks and delays) and prints what it found. Nothing is saved."""
from __future__ import annotations

import argparse
import sys

from .config import load_config
from .http import allowed_by_robots
from .models import Listing
from .sources.marketplaces import Fetcher, fill, find_listing_links, looks_blocked, parse_listing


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
        l = parse_listing(lp.html, link, name, lid)
        if l is None and f.can_render:
            lp = f.get(link, render=True)
            l = parse_listing(lp.html, link, name, lid)
        if l is None:
            why = lp.blocked or looks_blocked(lp.status, lp.html)
            print(f"   -> listing HTTP {lp.status}: {'BLOCKED: ' + why if why else 'no title/price found'}")
            return
        print(f"   OK: {l.title[:70]!r}  {l.price} {l.currency}  sold={l.sold}  description {len(l.description)} chars")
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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sites", nargs="*")
    ap.add_argument("--ai", action="store_true", help="check the Gemini key and models instead")
    args = ap.parse_args(argv)
    cfg = load_config()
    if args.ai:
        probe_ai(cfg)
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
