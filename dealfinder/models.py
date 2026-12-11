from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

CATEGORIES = ["dress_shirt", "dress_shoes", "trousers", "suit", "belt", "bag"]

# Ordered best -> worst. Comparisons are made only within the same grade.
CONDITION_GRADES = [
    "new_with_tags",
    "new_without_tags",
    "excellent",
    "very_good",
    "good",
    "fair",
    "poor",
    "unknown",
]


def condition_rank(grade: str | None) -> int:
    try:
        return CONDITION_GRADES.index(grade or "unknown")
    except ValueError:
        return CONDITION_GRADES.index("unknown")


def condition_bucket(grade: str | None) -> str:
    """Grades are merged into comparable buckets (NWT and NWOT trade at similar prices)."""
    if grade in ("new_with_tags", "new_without_tags"):
        return "new"
    return grade or "unknown"


@dataclass
class Listing:
    source: str                     # ebay, google_shopping, shopify, site_sweep, grailed
    source_id: str
    url: str
    title: str
    price: float
    currency: str = "USD"
    description: str = ""
    condition_raw: Optional[str] = None
    brand_raw: Optional[str] = None
    size_raw: Optional[str] = None
    category_hint: Optional[str] = None
    brand_hint: Optional[str] = None
    original_price: Optional[float] = None   # MSRP / "was" price if the site shows one
    is_auction: bool = False
    end_time: Optional[str] = None
    image_url: Optional[str] = None
    seller: Optional[str] = None
    site: Optional[str] = None                # human-readable store name
    sold: bool = False                        # True = a sold record (used only for comps)
    needs_detail: bool = False                # description must be fetched before AI reading
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.source}:{self.source_id}"

    def to_json(self) -> str:
        return json.dumps(asdict(self), default=str)
