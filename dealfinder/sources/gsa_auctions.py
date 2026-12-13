"""GSA Auctions (US government surplus) through its official public API at api.gsa.gov.

One call returns every open lot (no pagination). Only lots whose name or description names one of
our brands are kept. Needs a free api.data.gov key in GSA_API_KEY (no card); skipped without it.
Prices are the current high bid; lots are usually pickup only, so the pickup city is shown."""
from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Iterator, Optional

from ..http import SESSION
from ..models import Listing
from .base import Source

log = logging.getLogger(__name__)

API = "https://api.gsa.gov/assets/gsaauctions/v2/auctions"


def lots_from(data) -> list:
    """The lot list, whether the API wraps it in a key ("Results", "results", ...) or not."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k, v in data.items():
            if k.lower() in ("results", "result", "auctions", "data", "lots") and isinstance(v, list):
                return v
    return []


def _get(lot: dict, *keys) -> str:
    """First non-empty field among keys, as text. The API uses lowerCamel names (itemName, lotInfo...);
    older docs show Capitalized ones, so both are tried. Lists (lotInfo can be one) are joined."""
    for k in keys:
        for name in (k, k[:1].upper() + k[1:]):
            v = lot.get(name)
            if isinstance(v, list):
                v = " ".join(str(x.get("LotDescript") or x.get("lotDescript") or x) if isinstance(x, dict) else str(x) for x in v)
            if v not in (None, ""):
                return str(v).strip()
    return ""


def _money(v) -> Optional[float]:
    try:
        return float(str(v).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _end_time(lot: dict) -> Optional[str]:
    raw = _get(lot, "aucEndDt")
    for fmt in ("%m/%d/%Y %H:%M:%S", "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).isoformat()
        except ValueError:
            continue
    return raw or None


class GsaAuctionsSource(Source):
    name = "gsa_auctions"

    def available(self) -> tuple[bool, str]:
        if not self.settings.get("enabled", True):
            return False, "disabled in settings"
        if not os.environ.get("GSA_API_KEY"):
            return False, "GSA_API_KEY not set (free key from api.data.gov)"
        return True, ""

    def search(self) -> Iterator[Listing]:
        self.stats["queries"] += 1
        try:
            r = SESSION.get(API, params={"api_key": os.environ["GSA_API_KEY"], "format": "JSON"}, timeout=60)
            r.raise_for_status()
            lots = lots_from(r.json())
        except Exception as e:   # never print the key: the URL holds it
            self.stats["errors"] += 1
            log.warning("gsa_auctions: could not read the lot list (%s)", type(e).__name__)
            return
        log.info("gsa_auctions: %d open lots", len(lots))
        for lot in lots:
            l = self._listing(lot)
            if l:
                self.stats["listings"] += 1
                yield l

    def _listing(self, lot: dict) -> Optional[Listing]:
        name = _get(lot, "itemName")
        desc = _get(lot, "lotInfo", "lotDescript")
        brand = self.cfg.matcher.find(name, desc)
        if not brand:
            return None
        bid = _money(_get(lot, "highBidAmount"))
        if not bid:   # no bids yet: the opening price is the reserve or the bid step
            bid = max(_money(_get(lot, "reserve")) or 0, _money(_get(lot, "aucIncrement")) or 0) or None
        if not bid:
            return None
        url = _get(lot, "itemDescURL")
        if not url.startswith("https://"):
            return None
        place = ", ".join(x for x in (_get(lot, "locationCity").title(), _get(lot, "locationST")) if x)
        notes = " ".join(_get(lot, k) for k in ("instruction", "instruction1", "instruction2", "instruction3")).strip()
        shipping = "ship" in notes.lower() and "no ship" not in notes.lower() and "not ship" not in notes.lower()
        where = f"pickup in {place}" if not shipping else f"located in {place}"
        return Listing(
            source=self.name,
            source_id=f"{_get(lot, 'saleNo')}-{_get(lot, 'lotNo')}",
            url=url,
            title=name,
            price=bid,
            description=f"{desc}\nGovernment surplus auction lot, {where}. {notes}".strip(),
            condition_raw="used (government surplus) unless the description says otherwise",
            brand_hint=brand.name,
            is_auction=True,
            end_time=_end_time(lot),
            image_url=_get(lot, "imageURL") or None,
            site=f"GSA Auctions ({'pickup only, ' if not shipping else ''}{place or 'location n/a'})",
        )
