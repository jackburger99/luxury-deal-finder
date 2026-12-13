"""Manual check: read each auction site's robots.txt and terms page once and print the rules that matter
for an automated deal search (robots rules for search and lot pages, terms lines about bots, scraping,
data mining, alerts, feeds and APIs). One request per page, nothing else is fetched."""
from __future__ import annotations

import re
import time
import urllib.robotparser

import requests

UA = "Mozilla/5.0 (compatible; luxury-deal-finder site check; +https://github.com/jackburger99/luxury-deal-finder)"

SITES = {
    "HiBid": ("https://hibid.com", ["/terms", "/termsofuse", "/terms-of-use", "/help/terms"],
              ["/lots?q=gucci", "/catalog/1/x", "/lot/1/x", "/search?q=gucci"]),
    "EBTH": ("https://www.ebth.com", ["/terms", "/terms-of-service", "/termsofservice", "/terms_of_use"],
             ["/search?q=gucci", "/items/1-x", "/sales/1-x"]),
    "EstateSales.org": ("https://www.estatesales.org", ["/terms", "/terms-of-use", "/terms-of-service", "/legal/terms"],
                        ["/search?q=gucci", "/estate-sales/ny/new-york", "/auctions"]),
    "CTBids": ("https://ctbids.com", ["/terms", "/terms-of-service", "/terms-and-conditions", "/legal/terms"],
               ["/search?q=gucci", "/estate-sale/1", "/item/1"]),
    "MaxSold": ("https://maxsold.com", ["/terms-and-conditions", "/terms"], ["/search?q=gucci", "/auction/1", "/listing/1"]),
    "GovDeals": ("https://www.govdeals.com", ["/en/terms-and-conditions", "/terms"], ["/en/search?kWord=gucci", "/asset/1"]),
    "LiveAuctioneers": ("https://www.liveauctioneers.com", ["/terms/", "/terms-of-use/"],
                        ["/search/?keyword=gucci", "/item/1_x", "/catalog/1_x"]),
    "AuctionNinja": ("https://www.auctionninja.com", ["/terms", "/terms-of-use"], ["/search?q=gucci", "/sale/1", "/item/1"]),
    "AuctionZip": ("https://www.auctionzip.com", ["/terms-of-use", "/terms"], ["/cgi-bin/auctionlist.cgi", "/auction-lot/1"]),
    "Proxibid": ("https://www.proxibid.com", ["/terms-of-use", "/asp/TermsOfUse.asp"], ["/search?q=gucci", "/lotInformation/1"]),
    "Public Surplus": ("https://www.publicsurplus.com", ["/sms/docs/terms", "/sms/browse/terms"],
                       ["/sms/browse/search?keyword=gucci", "/sms/auction/view?auc=1"]),
}

WORDS = re.compile(r"robot|spider|scrap|crawl|automat|data min|harvest|bot\b|bots\b|script|rss|feed|\bapi\b|"
                   r"alert|saved search|notif|commercial use|personal use|reproduc|aggregat", re.I)


def _text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html)
    return re.sub(r"\s+", " ", re.sub(r"(?s)<[^>]+>", " ", html))


def check(name, base, terms, paths, s) -> None:
    print(f"\n===== {name} ({base})")
    try:
        r = s.get(base + "/robots.txt", timeout=30)
        print(f"robots.txt HTTP {r.status_code}, {len(r.text)} chars")
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(r.text.splitlines())
        for p in paths:
            print(f"  allowed for * : {p} -> {rp.can_fetch('*', base + p)} | for our bot -> {rp.can_fetch(UA, base + p)}")
        star, lines = False, []
        for ln in r.text.splitlines():
            l = ln.strip()
            if l.lower().startswith("user-agent"):
                star = l.split(":", 1)[1].strip() == "*"
            elif star and l.lower().startswith(("disallow", "allow", "crawl-delay")):
                lines.append(l)
        print("  rules for *:", lines[:40])
        print("  sitemaps:", [l for l in r.text.splitlines() if l.lower().startswith("sitemap")][:5])
    except Exception as e:
        print("robots.txt failed:", type(e).__name__)
    for t in terms:
        time.sleep(2)
        try:
            r = s.get(base + t, timeout=30)
        except Exception as e:
            print(f"terms {t}: failed {type(e).__name__}")
            continue
        txt = _text(r.text)
        print(f"terms {t}: HTTP {r.status_code} -> {r.url} | {len(txt)} chars of text")
        if r.status_code != 200 or len(txt) < 2000:
            continue
        sents = re.split(r"(?<=[.;:])\s+", txt)
        hits = [x.strip()[:400] for x in sents if WORDS.search(x)]
        for h in hits[:30]:
            print("   *", h)
        break


def main() -> int:
    s = requests.Session()
    s.headers["User-Agent"] = UA
    for name, (base, terms, paths) in SITES.items():
        check(name, base, terms, paths, s)
        time.sleep(2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
