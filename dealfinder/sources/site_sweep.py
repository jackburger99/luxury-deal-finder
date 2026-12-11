"""Site sweep: searches resale and retail sites without an API (The RealReal, Vestiaire,
Poshmark, Etsy, etc.; the list lives in config/sites.yaml) for listings added in the past
week, using Tavily's free search API (1,000 searches a month, no credit card).

One search covers every site on the list at once (Tavily's include_domains), so the
program rotates through every brand and item combination about every 12 days.

For each result, the listing page is read for its schema.org product data, but only
when the site's robots.txt allows it. Sites that block automated reading are skipped
for that step; the search result itself still carries the title and sometimes a price."""
from __future__ import annotations

import hashlib
import logging
import os
import re
from typing import Iterator
from urllib.parse import urlparse

from ..http import SESSION, Throttle, allowed_by_robots
from ..models import Listing
from .base import Source
from .jsonld import extract_product

log = logging.getLogger(__name__)

TAVILY = "https://api.tavily.com/search"
_PRICE = re.compile(r"(?:US\s?)?\$\s?([0-9][0-9,]*(?:\.[0-9]{2})?)")


def tavily_search(query: str, domains: list[str], time_range: str = "week", max_results: int = 20) -> dict:
    r = SESSION.post(
        TAVILY,
        headers={"Authorization": f"Bearer {os.environ['TAVILY_API_KEY']}"},
        json={
            "query": query,
            "include_domains": domains,
            "time_range": time_range,
            "max_results": max_results,
            "search_depth": "basic",   # 1 credit per search
            "topic": "general",
        },
        timeout=60,
    )
    r.raise_for_status()
    return r.json()


class SiteSweepSource(Source):
    name = "site_sweep"

    def __init__(self, cfg, db):
        super().__init__(cfg, db)
        self.throttle = Throttle(2.0)

    def available(self):
        if not self.settings.get("enabled", True):
            return False, "disabled in settings"
        if not os.environ.get("TAVILY_API_KEY"):
            return False, "TAVILY_API_KEY not set (free at tavily.com)"
        return True, ""

    def search(self) -> Iterator[Listing]:
        budget = int(self.settings.get("daily_search_budget", 30))
        domains = self.cfg.sites.get("site_sweep_domains", [])
        if not domains:
            return
        for brand, cat, query in self.rotating_pairs(budget):
            q = f"{brand.name} {query} for sale"
            try:
                data = tavily_search(q, domains, self.settings.get("time_range", "week"))
            except Exception as e:
                self.stats["errors"] += 1
                log.warning("site sweep failed for %r: %s", q, e)
                continue
            self.stats["queries"] += 1
            for r in data.get("results", []) or []:
                l = self._from_result(r, cat, brand.name)
                if l:
                    self.stats["listings"] += 1
                    yield l

    def _from_result(self, r: dict, cat: str, brand: str) -> Listing | None:
        link = r.get("url")
        if not link:
            return None
        title = r.get("title", "") or ""
        content = r.get("content", "") or ""
        m = _PRICE.search(f"{title} {content[:600]}")
        l = Listing(
            source=self.name,
            source_id=hashlib.sha1(link.encode()).hexdigest()[:20],
            url=link,
            title=title,
            price=float(m.group(1).replace(",", "")) if m else 0.0,
            description=content[:3000],
            category_hint=cat,
            brand_hint=brand,
            site=urlparse(link).netloc.replace("www.", ""),
        )
        if self.settings.get("fetch_product_pages", True):
            self._read_page(l)
        return l if l.price > 0 else None

    def _read_page(self, l: Listing) -> None:
        if not allowed_by_robots(l.url):
            return
        try:
            self.throttle.wait(l.url)
            r = SESSION.get(l.url, timeout=20)
            if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
                return
        except Exception:
            return
        p = extract_product(r.text)
        if not p:
            return
        if p.get("availability") and p["availability"].lower() in ("soldout", "outofstock", "discontinued"):
            l.price = 0.0  # gone; drop it
            return
        if p.get("price"):
            l.price = p["price"]
            l.currency = (p.get("currency") or "USD").upper()
        l.title = p.get("name") or l.title
        l.description = f"{p.get('description') or ''}\n{l.description}".strip()
        l.brand_raw = p.get("brand")
        l.condition_raw = p.get("condition")
        l.size_raw = p.get("size")
