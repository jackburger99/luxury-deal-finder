"""Grailed listings (active + sold) through a Grailed scraper on Apify. Apify's free plan
includes $5 of usage a month with no credit card; when it's used up, runs simply pause
until next month. Optional: runs only when APIFY_TOKEN is set.

Sold prices from Grailed are the best comparable data available, because eBay's
sold-price API is closed to new developers.

Different Apify scrapers use different input/output field names. The input is set in
settings.yaml (input_template) and the output is mapped defensively below."""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Iterator

from ..http import SESSION
from ..models import Listing
from .base import Source

log = logging.getLogger(__name__)

DEFAULT_INPUT = {"searchQuery": "{query}", "maxItems": "{max_items}", "includeSold": "{include_sold}"}


def _first(d: dict, *keys: str) -> Any:
    for k in keys:
        v = d.get(k)
        if v not in (None, "", []):
            return v
    return None


def _fill(template: Any, values: dict[str, Any]) -> Any:
    if isinstance(template, dict):
        return {k: _fill(v, values) for k, v in template.items()}
    if isinstance(template, list):
        return [_fill(v, values) for v in template]
    if isinstance(template, str) and template.startswith("{") and template.endswith("}"):
        key = template[1:-1]
        if key in values:
            return values[key]
    if isinstance(template, str):
        return template.format(**{k: v for k, v in values.items() if isinstance(v, (str, int, float))})
    return template


class GrailedApifySource(Source):
    name = "grailed_apify"

    def available(self):
        if not self.settings.get("enabled", True):
            return False, "disabled in settings"
        if not os.environ.get("APIFY_TOKEN"):
            return False, "APIFY_TOKEN not set (optional source)"
        return True, ""

    def search(self) -> Iterator[Listing]:
        budget = int(self.settings.get("daily_query_budget", 3))
        actor = self.settings.get("actor_id", "bovi~grailed-listings")
        template = self.settings.get("input_template") or DEFAULT_INPUT
        url = f"https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items"
        for brand, cat, query in self.rotating_pairs(budget):
            payload = _fill(template, {
                "query": f"{brand.name} {query}",
                "max_items": int(self.settings.get("max_items_per_query", 20)),
                "include_sold": bool(self.settings.get("include_sold", True)),
            })
            try:
                r = SESSION.post(url, params={"token": os.environ["APIFY_TOKEN"]}, json=payload, timeout=300)
                r.raise_for_status()
                items = r.json()
            except Exception as e:
                self.stats["errors"] += 1
                log.warning("Grailed (Apify) failed for %s %s: %s", brand.name, query, e)
                continue
            self.stats["queries"] += 1
            for it in items if isinstance(items, list) else []:
                l = self._to_listing(it, cat, brand.name)
                if l:
                    self.stats["listings"] += 1
                    yield l

    def _to_listing(self, it: dict, cat: str, brand: str) -> Listing | None:
        lid = _first(it, "listing_id", "id", "objectID")
        sold = bool(_first(it, "sold", "is_sold"))
        price = _first(it, "sold_price", "soldPrice") if sold else None
        price = price or _first(it, "price", "price_i", "current_price")
        if lid is None or price is None:
            return None
        try:
            price = float(price)
        except (TypeError, ValueError):
            return None
        designers = _first(it, "designer", "designer_names", "designers")
        if isinstance(designers, list):
            designers = ", ".join(d if isinstance(d, str) else str(d.get("name", "")) for d in designers)
        photo = _first(it, "cover_photo", "image", "photo")
        if isinstance(photo, dict):
            photo = photo.get("url")
        return Listing(
            source="grailed",
            source_id=str(lid),
            url=_first(it, "listing_url", "url") or f"https://www.grailed.com/listings/{lid}",
            title=str(_first(it, "title", "name") or ""),
            price=price,
            description=str(_first(it, "description") or ""),
            condition_raw=str(_first(it, "condition") or ""),
            brand_raw=designers,
            size_raw=str(_first(it, "size") or ""),
            category_hint=cat,
            brand_hint=brand,
            image_url=photo if isinstance(photo, str) else None,
            site="Grailed",
            sold=sold,
            extra={"raw_keys": sorted(it.keys())[:40]},
        )


def describe_input() -> str:
    return json.dumps(DEFAULT_INPUT)
