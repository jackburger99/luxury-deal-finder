"""Read schema.org Product data that most shop pages embed for search engines."""
from __future__ import annotations

import json
import re
from typing import Any, Optional

_LD = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)


def _walk(obj: Any):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def _is_product(d: dict) -> bool:
    t = d.get("@type")
    types = t if isinstance(t, list) else [t]
    return any(str(x).lower() in ("product", "productgroup", "individualproduct") for x in types)


def extract_product(page_html: str) -> Optional[dict[str, Any]]:
    for block in _LD.findall(page_html or ""):
        try:
            data = json.loads(block.strip())
        except json.JSONDecodeError:
            continue
        for d in _walk(data):
            if not (isinstance(d, dict) and _is_product(d)):
                continue
            offers = d.get("offers") or {}
            if isinstance(offers, dict) and "offers" in offers and isinstance(offers["offers"], list):
                offers = offers["offers"]
            offer_list = offers if isinstance(offers, list) else [offers]
            price = currency = cond = avail = None
            for o in offer_list:
                if not isinstance(o, dict):
                    continue
                p = o.get("price") or o.get("lowPrice")
                if p is not None:
                    try:
                        price = float(str(p).replace(",", ""))
                    except ValueError:
                        continue
                    currency = o.get("priceCurrency")
                    cond = o.get("itemCondition")
                    avail = o.get("availability")
                    break
            brand = d.get("brand")
            if isinstance(brand, dict):
                brand = brand.get("name")
            return {
                "name": d.get("name"),
                "description": d.get("description") or "",
                "brand": brand if isinstance(brand, str) else None,
                "price": price,
                "currency": currency,
                "condition": str(cond).rsplit("/", 1)[-1] if cond else None,
                "availability": str(avail).rsplit("/", 1)[-1] if avail else None,
                "sku": d.get("sku"),
                "size": d.get("size") if isinstance(d.get("size"), str) else None,
            }
    return None
