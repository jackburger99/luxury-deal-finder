"""Etsy via its official Open API v3 (free; needs an approved Etsy app keystring + shared secret).

Useful for vintage and pre-owned luxury pieces (bags and belts especially) listed by
small sellers. Only brands on the list count, like every other source."""
from __future__ import annotations

import logging
import os
from typing import Iterator

from ..http import SESSION
from ..models import Listing
from .base import Source
from .ebay import html_to_text

log = logging.getLogger(__name__)

API = "https://api.etsy.com/v3/application/listings/active"


class EtsySource(Source):
    name = "etsy"

    def available(self):
        if not self.settings.get("enabled", True):
            return False, "disabled in settings"
        if not (os.environ.get("ETSY_API_KEY") and os.environ.get("ETSY_SHARED_SECRET")):
            return False, "ETSY_API_KEY / ETSY_SHARED_SECRET not set (free at etsy.com/developers)"
        return True, ""

    def search(self) -> Iterator[Listing]:
        headers = {"x-api-key": f"{os.environ['ETSY_API_KEY']}:{os.environ['ETSY_SHARED_SECRET']}",
                   "Accept": "application/json"}
        budget = int(self.settings.get("daily_query_budget", 400))
        for brand, cat, query in self.rotating_pairs(budget):
            lo, hi = self.cfg.category(cat)["price_usd"]
            params = {"keywords": f"{brand.name} {query}", "min_price": lo, "max_price": hi,
                      "sort_on": "created", "sort_order": "desc", "limit": 100}
            try:
                r = SESSION.get(API, params=params, headers=headers, timeout=30)
                r.raise_for_status()
                results = r.json().get("results", [])
            except Exception as e:
                self.stats["errors"] += 1
                log.warning("Etsy search failed for %r: %s", params["keywords"], e)
                continue
            self.stats["queries"] += 1
            for it in results:
                l = self._to_listing(it, cat, brand.name)
                if l:
                    self.stats["listings"] += 1
                    yield l

    def _to_listing(self, it: dict, cat: str, brand: str) -> Listing | None:
        p = it.get("price") or {}
        try:
            price = float(p["amount"]) / float(p.get("divisor") or 100)
        except (KeyError, TypeError, ValueError):
            return None
        when = it.get("when_made") or ""
        cond = "vintage / pre-owned" if ("before" in when or when[:1].isdigit()) else "see description"
        tags = ", ".join(it.get("tags") or [])
        mats = ", ".join(it.get("materials") or [])
        return Listing(
            source=self.name,
            source_id=str(it.get("listing_id")),
            url=it.get("url") or f"https://www.etsy.com/listing/{it.get('listing_id')}",
            title=it.get("title", ""),
            price=price,
            currency=p.get("currency_code", "USD"),
            description=f"Tags: {tags}. Materials: {mats}. Made: {when}.\n{html_to_text(it.get('description'))}",
            condition_raw=cond,
            category_hint=cat,
            brand_hint=brand,
            site="Etsy",
        )
