"""Store feeds: many boutiques publish their whole catalog as free, public JSON.

- Shopify stores: /products.json (price, compare-at price, in-stock sizes)
- WooCommerce stores: /wp-json/wc/store/v1/products (the public Store API)

Each store in config/sites.yaml is tried as Shopify first, then WooCommerce.
Stores that expose neither are skipped."""
from __future__ import annotations

import logging
from typing import Iterator

from ..http import SESSION, Throttle, allowed_by_robots
from ..models import Listing
from .base import Source
from .ebay import html_to_text

log = logging.getLogger(__name__)


class StoreFeedSource(Source):
    name = "store_feeds"

    def __init__(self, cfg, db):
        super().__init__(cfg, db)
        self.throttle = Throttle(1.5)

    def search(self) -> Iterator[Listing]:
        stores = self.cfg.sites.get("store_feeds") or self.cfg.sites.get("shopify_stores") or []
        for entry in stores:
            domain = entry["domain"] if isinstance(entry, dict) else entry
            currency = (entry.get("currency") if isinstance(entry, dict) else None) or "USD"
            got = False
            for l in self._shopify(domain, currency):
                got = True
                yield l
            if not got:
                yield from self._woocommerce(domain, currency)

    def _fetch_json(self, url: str):
        if not allowed_by_robots(url):
            return None
        try:
            self.throttle.wait(url)
            r = SESSION.get(url, timeout=30)
        except Exception as e:
            self.stats["errors"] += 1
            log.info("store feed %s failed: %s", url, e)
            return None
        if r.status_code != 200 or "json" not in r.headers.get("content-type", ""):
            return None
        try:
            return r.json()
        except ValueError:
            return None

    def _shopify(self, domain: str, currency: str) -> Iterator[Listing]:
        max_pages = int(self.settings.get("max_pages_per_store", 20))
        for page in range(1, max_pages + 1):
            data = self._fetch_json(f"https://{domain}/products.json?limit=250&page={page}")
            products = data.get("products") if isinstance(data, dict) else None
            if not products:
                return
            self.stats["queries"] += 1
            for p in products:
                l = self._to_listing(p, domain, currency)
                if l:
                    self.stats["listings"] += 1
                    yield l

    def _woocommerce(self, domain: str, currency: str) -> Iterator[Listing]:
        max_pages = int(self.settings.get("max_pages_per_store", 20))
        for page in range(1, max_pages + 1):
            data = self._fetch_json(f"https://{domain}/wp-json/wc/store/v1/products?per_page=100&page={page}")
            if not isinstance(data, list) or not data:
                if page == 1:
                    log.info("store feeds: %s exposes no Shopify or WooCommerce feed; skipping", domain)
                return
            self.stats["queries"] += 1
            for p in data:
                l = self._woo_listing(p, domain, currency)
                if l:
                    self.stats["listings"] += 1
                    yield l

    def _woo_listing(self, p: dict, domain: str, currency: str) -> Listing | None:
        if not p.get("is_in_stock", True):
            return None
        pr = p.get("prices") or {}
        try:
            unit = 10 ** int(pr.get("currency_minor_unit", 2))
            price = float(pr["price"]) / unit
            regular = float(pr.get("regular_price") or 0) / unit
        except (KeyError, TypeError, ValueError):
            return None
        sizes = []
        for a in p.get("attributes") or []:
            if "size" in str(a.get("name", "")).lower():
                sizes += [t.get("name", "") for t in a.get("terms") or []]
        images = p.get("images") or []
        return Listing(
            source=self.name,
            source_id=f"{domain}:{p.get('id')}",
            url=p.get("permalink") or f"https://{domain}",
            title=html_to_text(p.get("name", "")),
            price=price,
            currency=pr.get("currency_code") or currency,
            description=html_to_text(f"{p.get('short_description', '')} {p.get('description', '')}"),
            condition_raw="new (retail store) unless the description says otherwise",
            size_raw=("Sizes: " + ", ".join(sizes)) if sizes else None,
            original_price=regular if regular > price else None,
            image_url=images[0].get("src") if images else None,
            site=domain,
        )

    def _to_listing(self, p: dict, domain: str, currency: str = "USD") -> Listing | None:
        variants = [v for v in p.get("variants", []) if v.get("available", True)]
        if not variants:
            return None
        cheapest = min(variants, key=lambda v: float(v.get("price") or 1e12))
        try:
            price = float(cheapest["price"])
        except (TypeError, ValueError, KeyError):
            return None
        compare = cheapest.get("compare_at_price")
        try:
            compare_f = float(compare) if compare else None
        except ValueError:
            compare_f = None
        sizes = sorted({v.get("title", "") for v in variants if v.get("title") and v.get("title") != "Default Title"})
        images = p.get("images") or []
        desc = html_to_text(p.get("body_html"))
        tags = p.get("tags")
        if isinstance(tags, list):
            tags = ", ".join(tags)
        return Listing(
            source=self.name,
            source_id=f"{domain}:{p.get('id')}",
            url=f"https://{domain}/products/{p.get('handle')}",
            title=p.get("title", ""),
            price=price,
            currency=currency,
            description=f"Product type: {p.get('product_type', '')}. Tags: {tags or ''}.\n{desc}",
            condition_raw="new (retail store) unless the description says otherwise",
            brand_raw=p.get("vendor"),
            size_raw=("In-stock sizes: " + ", ".join(sizes)) if sizes else None,
            original_price=compare_f if compare_f and compare_f > price else None,
            image_url=images[0].get("src") if images else None,
            site=domain,
        )
