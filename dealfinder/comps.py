"""The deal math: how far below comparable items of the same condition is this listing?

Comparables use every size (size barely moves price) and come from the stored history.
The program tries the tightest group first and widens only when there is too little data:
  1. same brand + same model line + same item type + same condition
  2. same brand + same item type + same condition
  3. same brand tier + same item type + same condition
"Item type" keeps like with like: a wash bag is never priced against briefcases,
a loafer never against boots.
Sold prices are preferred when there are enough of them; otherwise asking prices.
For new items with a stated original retail price and no comparables yet, retail is the fallback.

Accuracy rules added Dec 16 (Jack asked how accurate the "X% below" is; it ran high):
- Old and licensed lines (vintage, 80s/90s, "Christian Dior Monsieur", "Yves Saint Laurent"/"YSL") are
  priced only against the same kind of listing, never against current-season items, and the other way round.
- Same colour first, when there are enough of those.
- Asking prices run above what sells, so with asking prices the typical price is the lower third of them, not
  the middle. Listings that left the search within a few weeks (most of them sold) count as sold prices.
- When the comparable prices are spread too widely to mean anything, that group is not used."""
from __future__ import annotations

import re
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
    asking_median: Optional[float] = None   # median asking price, when the baseline is estimated from asking prices
    retail: Optional[float] = None
    retail_discount_pct: Optional[float] = None
    notes: list[str] = field(default_factory=list)


def trimmed_median(prices: list[float], trim_pct: float) -> float:
    xs = sorted(prices)
    k = int(len(xs) * trim_pct / 100)
    if k and len(xs) - 2 * k >= 3:
        xs = xs[k:len(xs) - k]
    return float(statistics.median(xs))


OLD_LINE = re.compile(r"\b(vintage|vtg|vntg|retro|[6-9]0s|19[5-9]\d|monsieur|yves saint laurent|ysl)\b", re.I)


def is_old_line(title: str) -> bool:
    """Vintage and licensed lines sell for far less than the brand's current items."""
    return bool(OLD_LINE.search(title or ""))


def percentile(xs: list[float], pct: float) -> float:
    xs = sorted(xs)
    if len(xs) == 1:
        return float(xs[0])
    pos = (len(xs) - 1) * pct / 100
    lo = int(pos)
    hi = min(lo + 1, len(xs) - 1)
    return float(xs[lo] + (xs[hi] - xs[lo]) * (pos - lo))


def trimmed(prices: list[float], trim_pct: float) -> list[float]:
    xs = sorted(prices)
    k = int(len(xs) * trim_pct / 100)
    if k and len(xs) - 2 * k >= 3:
        xs = xs[k:len(xs) - k]
    return xs


def _days(a: str, b: str) -> float:
    from datetime import datetime
    try:
        return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 86400
    except (TypeError, ValueError):
        return 1e9


def grades_for(condition: str) -> tuple[str, ...]:
    return NEW_GRADES if condition in NEW_GRADES else (condition,)


def sold_factor(rules: dict, category: str, condition: str, old: bool) -> Optional[float]:
    """What eBay sold prices run at, as a share of the median asking price for the same kind of item.

    Measured by hand on Dec 16, 2026 from eBay sold listings (see config/settings.yaml)."""
    f = rules.get("asking_to_sold")
    if not f:
        return None
    if old:
        return float(f.get("old_line", 0.15))
    if condition in NEW_GRADES:
        return float(f.get("new", 0.6))
    used = f.get("used") or {}
    return float(used.get(category, used.get("default", 0.3)))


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

    old = is_old_line(row["title"] if "title" in row.keys() else "")
    color = row["color"] if "color" in row.keys() else None
    asking_pct = float(rules.get("asking_price_percentile", 35))
    max_spread = float(rules.get("max_comp_spread", 1.5))
    gone_days = float(rules.get("gone_quickly_days", 21))
    newest = max((c for c in [row["last_seen"]] if c), default=None) if "last_seen" in row.keys() else None
    if old:
        label_extra = "vintage or older line"
    else:
        label_extra = ""

    tries = []
    for label, kw in groups:
        if color:
            tries.append((f"{label}, {color}", kw, True))
        tries.append((label, kw, False))

    for label, kw, same_color in tries:
        factor = None
        comps = db.comps(cat, grades, window, exclude_key=row["key"], item_type=itype, **kw)
        comps = [c for c in comps if is_old_line(c["title"] if "title" in c.keys() else "") == old]
        if same_color:
            comps = [c for c in comps if (c["color"] if "color" in c.keys() else None) == color]
        sold = [c["price_usd"] for c in comps if c["sold"]]
        # A listing that left the search within a few weeks of first showing up most likely sold. Its price
        # is still the asking price, though, and Dec 17 showed those run 2-3x above what eBay sold listings
        # really fetch (Hermes loafers $1,322 vs about $350). So with measured asking-to-sold factors set,
        # gone listings count as asking prices and get scaled like the rest.
        if newest and not rules.get("asking_to_sold"):
            sold += [c["price_usd"] for c in comps if not c["sold"] and "first_seen" in c.keys()
                     and _days(c["last_seen"], newest) >= 2 and _days(c["first_seen"], c["last_seen"]) <= gone_days]
        if len(sold) >= min_n:
            prices, kind = sold, "sold prices"
            baseline = trimmed_median(prices, trim)
        elif len(comps) >= min_n:
            prices, kind = [c["price_usd"] for c in comps], "asking prices"
            factor = sold_factor(rules, cat, cond, old)
            if factor:
                # Asking prices run far above what things sell for, so scale them down to an estimated sold price.
                baseline = trimmed_median(prices, trim) * factor
            else:
                baseline = percentile(trimmed(prices, trim), asking_pct)
        else:
            continue
        core = trimmed(prices, trim)
        mid = statistics.median(core)
        spread = (percentile(core, 75) - percentile(core, 25)) / mid if mid else 1e9
        if spread > max_spread:
            v.notes.append(f"prices for {label} vary too much to judge")
            continue
        v.baseline = round(baseline, 2)
        v.asking_median = round(mid, 2) if kind == "asking prices" else None
        v.n_comps = len(prices)
        if kind == "asking prices" and factor:
            what_kind = f"estimated sold price ({round(100 * factor)}% of the median of"
            kind_txt = f"{kind})"
        else:
            what_kind = "lower third of" if kind == "asking prices" else "median of"
            kind_txt = kind
        v.basis = (f"{what_kind} {len(prices)} {kind_txt}: {label}"
                   + (f", {label_extra}" if label_extra else "") + f", {cond_label}")
        v.discount_pct = round(100 * (1 - price / v.baseline), 1) if v.baseline > 0 else None
        break

    if cond in NEW_GRADES and retail_hint and retail_hint > price:
        # Ignore inflated "compare at" prices: if comps exist, retail must be within 1.5x of them.
        ref = v.asking_median or v.baseline
        plausible = ref is None or retail_hint <= 1.5 * ref
        if plausible:
            v.retail = round(retail_hint, 2)
            v.retail_discount_pct = round(100 * (1 - price / retail_hint), 1)
        else:
            v.notes.append("stated original price looks inflated; ignored")

    if v.baseline is None and not v.notes:
        v.notes.append("not enough comparable listings yet")
    return v


def is_deal(v: Valuation, threshold: float, retail_threshold: Optional[float] = None) -> tuple[bool, str]:
    rt = threshold if retail_threshold is None else retail_threshold
    if v.discount_pct is not None and v.discount_pct >= threshold:
        return True, "comps"
    if v.baseline is None and v.retail_discount_pct is not None and v.retail_discount_pct >= rt:
        return True, "retail"
    return False, ""


def best_discount(v: Valuation) -> Optional[float]:
    if v.discount_pct is not None:
        return v.discount_pct
    return v.retail_discount_pct
