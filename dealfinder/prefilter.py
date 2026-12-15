"""Cheap checks that run before any AI reading, to keep the AI bill small."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from .config import Brand, Config
from .models import Listing
from .textnorm import contains_phrase, normalize

# Used when a listing arrives without a category hint (e.g. a whole Shopify catalog).
CATEGORY_KEYWORDS = {
    "dress_shirt": ["shirt", "camicia"],
    "dress_shoes": ["shoe", "shoes", "oxford", "oxfords", "derby", "derbies", "loafer", "loafers",
                    "monk", "monkstrap", "balmoral", "chelsea", "boot", "boots", "brogue", "brogues", "adelaide"],
    "trousers": ["trouser", "trousers", "pant", "pants", "slacks", "pantaloni"],
    "suit": ["suit", "abito", "tuxedo"],
    "belt": ["belt", "belts"],
    "bag": ["bag", "briefcase", "tote", "weekender", "holdall", "duffle", "duffel", "messenger",
            "portfolio", "attache", "satchel", "backpack", "document case", "carryall"],
}


# "Logo Tape Short", "swim shorts", "Bermuda"... but not "short sleeve" or "short length" (a shirt or a cut).
_SHORTS = re.compile(r"\b(shorts?|bermudas?|swim ?trunks|board ?shorts|swimwear)\b(?!\s*(sleeve|sleeved|length|wing|cut|rise|term|inseam))")


def is_shorts(title: str | None) -> bool:
    return bool(_SHORTS.search(normalize(title or "")))


@dataclass
class PrefilterResult:
    ok: bool
    reason: str = ""
    brand: Optional[Brand] = None


def to_usd(price: float, currency: str | None, cfg: Config) -> Optional[float]:
    rate = cfg.settings.get("fx_to_usd", {}).get((currency or "USD").upper())
    return None if rate is None else round(price * float(rate), 2)


def guess_category(title: str) -> Optional[str]:
    t = normalize(title)
    # Order matters: "suit bag" is a bag, "shirt" before "suit" is fine.
    for cat in ["bag", "belt", "dress_shoes", "dress_shirt", "trousers", "suit"]:
        if any(contains_phrase(t, k) for k in CATEGORY_KEYWORDS[cat]):
            return cat
    return None


def prefilter(l: Listing, price_usd: Optional[float], cfg: Config) -> PrefilterResult:
    if price_usd is None or price_usd <= 0:
        return PrefilterResult(False, "no usable price")

    title_n = normalize(l.title)
    for kw in cfg.settings.get("exclude_keywords", []):
        if contains_phrase(title_n, kw):
            return PrefilterResult(False, f"excluded keyword: {kw}")

    brand = cfg.matcher.find(l.title, l.brand_raw)
    if brand is None and l.description:
        brand = cfg.matcher.find(l.description[:600])
    if brand is None:
        return PrefilterResult(False, "no listed brand found")

    cat = l.category_hint or guess_category(l.title)
    if cat is None:
        return PrefilterResult(False, "not one of the six item types")
    if cfg.paused(cat):
        return PrefilterResult(False, f"{cat} paused")

    if cat in ("trousers", "suit") and is_shorts(l.title):
        return PrefilterResult(False, "shorts are not trousers")

    for kw in cfg.category(cat).get("exclude_title_words") or []:
        if contains_phrase(title_n, kw):
            return PrefilterResult(False, f"{cat}: {kw}")

    lo, hi = cfg.category(cat)["price_usd"]
    # Sold records are kept even if outside the range only when they are inside it; same rule.
    if not (lo <= price_usd <= hi):
        return PrefilterResult(False, f"price ${price_usd:,.0f} outside {cat} range")

    return PrefilterResult(True, "", brand)
