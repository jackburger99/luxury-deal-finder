"""The deal math: how far below comparable items of the same condition is this listing?

Comparables use every size (size barely moves price) and come from the stored history.
The program tries the tightest group first and widens only when there is too little data:
  1. same brand + same model line + same item type + same condition
  2. same brand + same item type + same condition
  3. same brand tier + same item type + same condition
"Item type" keeps like with like: a wash bag is never priced against briefcases,
a loafer never against boots.
Sold prices are preferred when there are enough of them; otherwise asking prices.
For new items with a stated original retail price and no comparables yet, retail is the fallback."""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from typing import Optional

from .db import DB

NEW_GRADES = ("new_with_tags", "new_without_tags")


@dataclass
class Valuation:
    baseline: Optional[float] = None
    basis: str = ""                 # e.g. "sold prices, Edward Green Chelsea, excellent"
    n_comps: int = 0
    discount_pct: Optional[float] = None
    retail: Optional[float] = None
    retail_discount_pct: Optional[float] = None
    notes: list[str] = field(default_factory=list)


def trimmed_median(prices: list[float], trim_pct: float) -> float:
    xs = sorted(prices)
    k = int(len(xs) * trim_pct / 100)
    if k and len(xs) - 2 * k >= 3:
        xs = xs[k:len(xs) - k]
    return float(statistics.median(xs))


def grades_for(condition: str) -> tuple[str, ...]:
    return NEW_GRADES if condition in NEW_GRADES else (condition,)


def value_listing(db: DB, row, rules: dict, retail_hint: Optional[float] = None) -> Valuation:
    v = Valuation()
    price = float(row["price_usd"])
    cat, brand, tier = row["category"], row["brand"], row["tier"]
    cond, model = row["condition_grade"], row["model_line"]
    min_n = int(rules.get("min_comps", 8))
    window = int(rules.get("comp_window_days", 90))
    trim = float(rules.get("trim_outliers_pct", 10))
    grades = grades_for(cond)
    cond_label = "new" if cond in NEW_GRADES else cond.replace("_", " ")

    itype = row["item_type"] if "item_type" in row.keys() else None
    what = (itype or "").replace("_", " ")
    groups = []
    if model:
        groups.append((f"{brand} {model} {what}".strip(), dict(brand=brand, model_line=model)))
    groups.append((f"{brand} {what}".strip(), dict(brand=brand)))
    if tier is not None:
        groups.append((f"tier-{tier} brands, {what or 'same category'}", dict(tier=tier)))

    for label, kw in groups:
        comps = db.comps(cat, grades, window, exclude_key=row["key"], item_type=itype, **kw)
        sold = [c["price_usd"] for c in comps if c["sold"]]
        if len(sold) >= min_n:
            prices, kind = sold, "sold prices"
        elif len(comps) >= min_n:
            prices, kind = [c["price_usd"] for c in comps], "asking prices"
        else:
            continue
        v.baseline = round(trimmed_median(prices, trim), 2)
        v.n_comps = len(prices)
        v.basis = f"median of {len(prices)} {kind}: {label}, {cond_label}"
        v.discount_pct = round(100 * (1 - price / v.baseline), 1) if v.baseline > 0 else None
        break

    if cond in NEW_GRADES and retail_hint and retail_hint > price:
        # Ignore inflated "compare at" prices: if comps exist, retail must be within 1.5x of them.
        plausible = v.baseline is None or retail_hint <= 1.5 * v.baseline
        if plausible:
            v.retail = round(retail_hint, 2)
            v.retail_discount_pct = round(100 * (1 - price / retail_hint), 1)
        else:
            v.notes.append("stated original price looks inflated; ignored")

    if v.baseline is None:
        v.notes.append("not enough comparable listings yet")
    return v


def is_deal(v: Valuation, threshold: float) -> tuple[bool, str]:
    if v.discount_pct is not None and v.discount_pct >= threshold:
        return True, "comps"
    if v.baseline is None and v.retail_discount_pct is not None and v.retail_discount_pct >= threshold:
        return True, "retail"
    return False, ""


def best_discount(v: Valuation) -> Optional[float]:
    if v.discount_pct is not None:
        return v.discount_pct
    return v.retail_discount_pct
