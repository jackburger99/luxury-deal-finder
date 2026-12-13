"""Public Surplus (government and school surplus auctions) read from its public category pages.

robots.txt allows these pages and the site posts no terms that forbid reading them. To stay light, it reads
only a few categories once a day (a page every 5 s, at most a few pages each) and keeps only lots whose title
names one of our brands; the lot page is opened only for those, to read the description."""
from __future__ import annotations

import html as htmlmod
import logging
import re
import time
from datetime import datetime, timezone
from typing import Iterator, Optional

from ..http import SESSION, allowed_by_robots
from ..models import Listing
from .base import Source
from .ebay import html_to_text

log = logging.getLogger(__name__)

BASE = "https://www.publicsurplus.com"
# Clothing, Jewelry (watches live here too), Collectibles
DEFAULT_CATEGORIES = {16: "Clothing", 11: "Jewelry", 18: "Collectibles"}

_CARD = re.compile(r'<div class="auction-item" id="(?P<id>\d+)catGrid">(?P<body>.*?)(?=<div class="auction-item" id="|\Z)', re.S)


def parse_cards(page: str) -> list[dict]:
    out = []
    for m in _CARD.finditer(page or ""):
        body = m.group("body")
        title = re.search(r'title="#\d+\s*-\s*([^"]*)"', body)
        price = re.search(r'id="val_\d+catGrid">\s*\$?([\d,]+(?:\.\d+)?)', body)
        state = re.search(r'class="auction-item-state">\s*([A-Z]{2})\s*<', body)
        img = re.search(r'<img[^>]+src="(https://[^"]+)"', body)
        times = re.search(r'updateTimeLeftSpan\([^,]+,\s*\d+,\s*"[^"]+",\s*\d+,\s*(\d{12,14})', body)
        if not (title and price):
            continue
        end = None
        if times:
            end = datetime.fromtimestamp(int(times.group(1)) / 1000, tz=timezone.utc).isoformat()
        out.append({"id": m.group("id"), "title": htmlmod.unescape(title.group(1)).strip(),
                    "price": float(price.group(1).replace(",", "")), "state": state.group(1) if state else "",
                    "image": img.group(1) if img else None, "end": end})
    return out


class PublicSurplusSource(Source):
    name = "public_surplus"

    def __init__(self, cfg, db):
        super().__init__(cfg, db)
        self.all_cards: list[dict] = []   # every lot seen today, kept for the collectibles step (no extra visits)

    def search(self) -> Iterator[Listing]:
        cats = self.settings.get("categories") or DEFAULT_CATEGORIES
        max_pages = int(self.settings.get("max_pages_per_category", 5))
        for catid, label in cats.items():
            seen: set[str] = set()
            for page_no in range(1, max_pages + 1):
                url = f"{BASE}/sms/browse/cataucs?catid={catid}" + (f"&page={page_no}" if page_no > 1 else "")
                if not allowed_by_robots(url):
                    log.info("public_surplus: robots.txt disallows %s", url)
                    return
                self.stats["queries"] += 1
                try:
                    r = SESSION.get(url, timeout=30)
                except Exception as e:
                    self.stats["errors"] += 1
                    log.warning("public_surplus: %s failed (%s)", label, type(e).__name__)
                    break
                time.sleep(5)
                if r.status_code != 200:
                    self.stats["errors"] += 1
                    log.warning("public_surplus: %s HTTP %s", label, r.status_code)
                    break
                cards = [c for c in parse_cards(r.text) if c["id"] not in seen]
                if not cards:
                    break   # no more pages (or the page repeats)
                for c in cards:
                    seen.add(c["id"])
                    self.all_cards.append({**c, "label": label})
                    l = self._listing(c, label)
                    if l:
                        self.stats["listings"] += 1
                        yield l
            log.info("public_surplus: %s: %d lots read", label, len(seen))

    def _listing(self, c: dict, label: str) -> Optional[Listing]:
        brand = self.cfg.matcher.find(c["title"])
        if not brand or not c["price"]:
            return None
        return Listing(
            source=self.name, source_id=c["id"], url=f"{BASE}/sms/auction/view?auc={c['id']}", title=c["title"],
            price=c["price"], description=f"Government surplus auction lot ({label}), located in {c['state'] or 'US'}.",
            condition_raw="used (surplus) unless the description says otherwise", brand_hint=brand.name,
            is_auction=True, end_time=c["end"], image_url=c["image"],
            site=f"Public Surplus ({c['state'] or 'US'})", needs_detail=True,
        )

    def enrich(self, l: Listing) -> Listing:
        """Read the lot page once for its description (only for lots that name a brand)."""
        if not allowed_by_robots(l.url):
            return l
        r = SESSION.get(l.url, timeout=30)
        time.sleep(5)
        if r.status_code == 200:
            text = html_to_text(re.sub(r"(?is)<(header|nav|footer|script|style)\b.*?</\1>", " ", r.text))
            i = text.find(l.title[:30])
            l.description = (l.description + "\n\nLot page: " + text[max(0, i): i + 3000]).strip()
        l.needs_detail = False
        return l
