"""Google Shopping via SerpApi's free plan (250 searches a month, no subscription).
One search covers hundreds of retailers and resale shops, so even a few a day add reach.

Runs on a small daily budget and rotates through brand/category combinations,
top-tier brands first."""
from __future__ import annotations

import hashlib
import logging
import os
from typing import Iterator

from ..http import SESSION
from ..models import Listing
from .base import Source

log = logging.getLogger(__name__)

SERPAPI = "https://serpapi.com/search.json"


def serpapi_get(params: dict) -> dict:
    p = {**params, "api_key": os.environ["SERPAPI_KEY"]}
    r = SESSION.get(SERPAPI, params=p, timeout=60)
    r.raise_for_status()
    return r.json()


class GoogleShoppingSource(Source):
    name = "google_shopping"

    def available(self):
        if not self.settings.get("enabled", True):
            return False, "disabled in settings"
        if not os.environ.get("SERPAPI_KEY"):
            return False, "SERPAPI_KEY not set (optional; free plan at serpapi.com)"
        return True, ""

    def search(self) -> Iterator[Listing]:
        budget = int(self.settings.get("daily_search_budget", 8))
        pairs = [p for p in self.cfg.search_pairs() if p[0].tier <= 2]  # stretch the free plan
        for brand, cat, query in self.rotating_pairs(budget, pairs):
            q = f"{brand.name} {query} men"
            try:
                data = serpapi_get({"engine": "google_shopping", "q": q, "gl": "us", "hl": "en"})
            except Exception as e:
                self.stats["errors"] += 1
                log.warning("Google Shopping failed for %r: %s", q, e)
                continue
            self.stats["queries"] += 1
            results = (data.get("shopping_results") or []) + (data.get("inline_shopping_results") or [])
            for it in results:
                l = self._to_listing(it, cat, brand.name)
                if l:
                    self.stats["listings"] += 1
                    yield l

    def _to_listing(self, it: dict, cat: str, brand: str) -> Listing | None:
        price = it.get("extracted_price")
        link = it.get("link") or it.get("product_link")
        if price is None or not link:
            return None
        sid = str(it.get("product_id") or hashlib.sha1(link.encode()).hexdigest()[:16])
        sid = f"{sid}:{(it.get('source') or '').lower()}"
        cond = it.get("second_hand_condition")
        extras = [x for x in (it.get("extensions") or []) if isinstance(x, str)]
        desc = " | ".join(filter(None, [it.get("snippet"), " ".join(extras)]))
        return Listing(
            source=self.name,
            source_id=sid,
            url=link,
            title=it.get("title", ""),
            price=float(price),
            currency="USD",
            description=desc,
            condition_raw=cond or "new (no used condition shown)",
            category_hint=cat,
            brand_hint=brand,
            original_price=it.get("extracted_old_price"),
            image_url=it.get("thumbnail"),
            site=it.get("source"),
        )
