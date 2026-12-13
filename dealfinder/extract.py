"""AI reading of each listing: a title + description become structured facts
(brand, item type, every size field, condition, flaws, red flags).

The default reader is Gemini's free tier (see gemini.py). This file holds the shared
schema and instructions, plus an optional pay-as-you-go Claude reader.
Each listing is read once (results are stored), so only *new* listings use AI."""
from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass
from typing import Any, Optional, Protocol

from .models import CATEGORIES, CONDITION_GRADES, Listing

log = logging.getLogger(__name__)

# USD per million tokens (Claude Haiku 5.5, prompts under 100K tokens).
PRICE_IN, PRICE_OUT = 0.10, 0.50

ITEM_TYPES = ["oxford", "derby", "loafer", "monk_strap", "boot", "sneaker", "sandal_or_slipper", "other_shoe",
              "suit", "blazer_or_jacket", "trousers", "shorts", "jeans_or_chinos", "dress_shirt", "casual_shirt", "belt",
              "briefcase", "holdall_weekender", "tote", "messenger", "backpack", "crossbody", "handbag_or_purse", "belt_bag",
              "toiletry_bag", "small_leather_goods", "other_bag", "other"]
MATERIALS = ["leather", "suede", "exotic_leather", "canvas", "nylon", "wool", "cotton", "linen", "silk",
             "synthetic", "mixed", "other", "unknown"]

NUM = {"type": ["number", "null"]}
STR = {"type": ["string", "null"]}

TOOL = {
    "name": "record_listing",
    "description": "Record the structured facts of one marketplace listing.",
    "input_schema": {
        "type": "object",
        "properties": {
            "is_relevant": {
                "type": "boolean",
                "description": "True only if this is a genuine listing for ONE item of the given type (not a lot, "
                               "not a box/dust bag/accessory alone, not a replica), menswear or unisex.",
            },
            "category": {"type": "string", "enum": CATEGORIES + ["other"]},
            "brand": {"type": "string", "description": "Maker of the item as stated, or 'unknown'."},
            "condition_grade": {"type": "string", "enum": CONDITION_GRADES},
            "condition_notes": {"type": "string", "description": "Short evidence for the grade."},
            "primary_color": {"type": "string", "description": "One lowercase word: black, white, navy, grey, brown, burgundy, blue, green, tan, cream, other."},
            "item_type": {"type": "string", "enum": ITEM_TYPES,
                          "description": "What the item actually is. A wash bag/dopp kit is toiletry_bag; a "
                                         "wallet, card holder or pouch is small_leather_goods. A women's handbag, "
                                         "purse, shoulder bag, clutch, top-handle bag or women's crossbody is "
                                         "handbag_or_purse; a men's crossbody, sling or messenger is messenger."},
            "main_material": {"type": "string", "enum": MATERIALS,
                              "description": "What most of the item is made of. A canvas or nylon bag with leather "
                                             "trim is canvas/nylon, not leather. Calfskin, cordovan, bridle = leather."},
            "material": STR,
            "model_line": {**STR, "description": "Named model if stated, e.g. 'Chelsea', 'Belgravia', 'Kelly', 'Avenue'. Null if none."},
            "handmade_or_bespoke": {"type": "boolean", "description": "Listing says handmade, hand-stitched, bespoke, made-to-measure or made-to-order."},
            "sizes": {
                "type": "object",
                "description": "Sizes exactly as stated, in the system stated. Null when not stated. Do not convert.",
                "properties": {
                    "shoe_us": NUM, "shoe_uk": NUM, "shoe_eu": NUM, "shoe_width": STR,
                    "jacket_us": NUM, "jacket_eu": NUM, "jacket_length": STR,
                    "trouser_waist_in": NUM, "trouser_waist_eu": NUM,
                    "neck_in": NUM, "neck_cm": NUM, "sleeve_in_min": NUM, "sleeve_in_max": NUM,
                    "belt_in": NUM, "belt_cm": NUM,
                },
            },
            "original_retail_usd": {**NUM, "description": "Original retail price ONLY if the listing text states a number "
                                                         "for it. Never estimate or recall one; otherwise null."},
            "flaws": {"type": "array", "items": {"type": "string"}},
            "red_flags": {
                "type": "array", "items": {"type": "string"},
                "description": "Authenticity doubts, alterations (e.g. shortened sleeves/hemmed), resoling, missing "
                               "parts (suit sold without trousers), stains, odors, 'as is', no returns on a costly item.",
            },
            "summary": {"type": "string", "description": "Under 20 words."},
        },
        "required": ["is_relevant", "category", "item_type", "main_material", "brand", "condition_grade", "primary_color",
                     "handmade_or_bespoke", "sizes", "flaws", "red_flags", "summary"],
    },
}

SYSTEM = """You read luxury menswear listings and record their facts. Read the
whole description: sizes, condition and brand are often only stated there.

Condition grades:
- new_with_tags: unworn, tags attached. new_without_tags: unworn, no tags, or "new in box".
- excellent: worn very little, no visible flaws ("like new", "worn once", "mint").
- very_good: light normal wear only. good: visible wear, no damage. fair: flaws/damage. poor: heavy damage.
- unknown: no information beyond a bare "pre-owned"/"used".
A retail store selling an item with no used-condition note is new_with_tags.

Sizes: record them in the system the listing uses; never convert.
- Shoes: "UK 10" -> shoe_uk 10. "EU 44"/"IT 44"/"44" on Italian or French shoes -> shoe_eu 44. A bare size
  like "10E" or "10 F" from English makers (Edward Green, John Lobb, Gaziano & Girling, Crockett & Jones,
  Church's, Cleverley, Foster & Son) is UK. Alden and Allen Edmonds bare sizes are US. "US 11 D" -> shoe_us 11, width "D".
- Suits/jackets: "44R" -> jacket_us 44, length "R". "IT 54"/"EU 54"/"54" on Italian tailoring -> jacket_eu 54.
  Suit trouser waist goes in trouser_waist_in or trouser_waist_eu.
- Trousers: "34" or "W34" -> trouser_waist_in 34. "IT 50"/"EU 50"/"50" on Italian trousers -> trouser_waist_eu 50.
- Shirts: "16.5/36" -> neck_in 16.5, sleeve 36-36. "16.5 34/35" -> sleeves 34-35. "42" alone -> neck_cm 42.
- Belts: "90"/"95" or "cm" -> belt_cm. "36" -> belt_in 36.
Measurements in inches (e.g. "pit to pit 23") are not sizes; mention them in condition_notes only if useful.

Brand is the maker of the item, never the shop selling it: an Il Bisonte bag sold by Drake's has brand
"Il Bisonte"; an Epperson bag sold by Drake's has brand "Epperson Mountaineering".

Shorts (any garment ending above the knee: "short", "shorts", Bermuda, swim or board shorts) are item_type
"shorts", never "trousers", whatever the title's other words say.

Mark is_relevant false for women's items, lots, replicas or "inspired" items, and anything that is not a
single item of the requested type (a shoe-tree, a belt buckle alone, a garment bag sold alone, a blazer
sold as a "suit")."""


@dataclass
class ExtractionResult:
    key: str
    data: Optional[dict[str, Any]]
    error: Optional[str] = None
    input_tokens: int = 0
    output_tokens: int = 0


class Extractor(Protocol):
    def extract_batch(self, items: list[tuple[str, Listing]]) -> list[ExtractionResult]: ...


def listing_prompt(l: Listing, char_limit: int) -> str:
    desc = (l.description or "")[:char_limit]
    lines = [
        f"Item type searched for: {l.category_hint or 'unknown'}",
        f"Title: {l.title}",
        f"Site: {l.site or l.source}",
        f"Price: {l.price} {l.currency}",
    ]
    for label, val in [("Brand field", l.brand_raw), ("Condition field", l.condition_raw),
                       ("Size field", l.size_raw), ("Original price shown", l.original_price)]:
        if val:
            lines.append(f"{label}: {val}")
    lines.append(f"Description:\n{desc or '(none)'}")
    return "\n".join(lines)


class ClaudeExtractor:
    """Optional, paid (no subscription): set ai.provider: anthropic and pip install anthropic."""

    exhausted = False
    batch_size = 8

    def __init__(self, model: str, char_limit: int = 4000, concurrency: int = 6):
        import anthropic  # imported here so tests run without the package

        self.client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"], max_retries=4)
        self.model = model
        self.char_limit = char_limit
        self.concurrency = concurrency
        self._lock = threading.Lock()
        self.input_tokens = 0
        self.output_tokens = 0

    def extract(self, key: str, l: Listing) -> ExtractionResult:
        try:
            msg = self.client.messages.create(
                model=self.model,
                max_tokens=800,
                system=SYSTEM,
                tools=[TOOL],
                tool_choice={"type": "tool", "name": "record_listing"},
                messages=[{"role": "user", "content": listing_prompt(l, self.char_limit)}],
            )
        except Exception as e:
            return ExtractionResult(key, None, f"api error: {e}")
        it, ot = msg.usage.input_tokens, msg.usage.output_tokens
        with self._lock:
            self.input_tokens += it
            self.output_tokens += ot
        if getattr(msg, "stop_reason", None) == "refusal":
            return ExtractionResult(key, None, "model declined", it, ot)
        for block in msg.content:
            if getattr(block, "type", None) == "tool_use" and block.name == "record_listing":
                data = block.input if isinstance(block.input, dict) else json.loads(block.input)
                return ExtractionResult(key, data, None, it, ot)
        return ExtractionResult(key, None, "no structured output", it, ot)

    def extract_batch(self, items: list[tuple[str, Listing]]) -> list[ExtractionResult]:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            return list(pool.map(lambda kl: self.extract(*kl), items))

    def cost_usd(self) -> float:
        return round(self.input_tokens / 1e6 * PRICE_IN + self.output_tokens / 1e6 * PRICE_OUT, 4)
