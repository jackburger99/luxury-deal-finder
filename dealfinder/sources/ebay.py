"""eBay via the official Browse API (free developer account; 5,000 calls/day by default).

Two passes per brand/category: newest listings, and auctions ending soonest
(auctions that close with few bidders are a classic source of deep discounts)."""
from __future__ import annotations

import base64
import html
import logging
import os
import re
import threading
import time
from typing import Iterator

from datetime import datetime
from zoneinfo import ZoneInfo

from ..http import make_session
from ..models import Listing
from .base import Source

log = logging.getLogger(__name__)

API = "https://api.ebay.com"
SCOPE = "https://api.ebay.com/oauth/api_scope"
# No automatic retry on 429: an eBay "too many requests" is a limit to respect, not to hammer (every
# retry counts against the day's allowance too). 429s are handled in EbaySource._get.
SESSION = make_session(retry_statuses=(500, 502, 503, 504))
_TAGS = re.compile(r"<[^>]+>")


def html_to_text(s: str | None) -> str:
    if not s:
        return ""
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = _TAGS.sub(" ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


class EbaySource(Source):
    name = "ebay"

    def __init__(self, cfg, db):
        super().__init__(cfg, db)
        self.client_id = os.environ.get("EBAY_CLIENT_ID")
        self.client_secret = os.environ.get("EBAY_CLIENT_SECRET")
        self._token: str | None = None
        self._token_exp = 0.0
        self.calls = 0
        self._lock = threading.Lock()
        self._auth_lock = threading.Lock()
        self.max_calls = int(self.settings.get("max_calls_per_day", 4500))
        self.max_details = int(self.settings.get("max_detail_fetches", 2500))
        self.details = 0
        self.blocked = False            # eBay said "limit reached" (or kept refusing): stop calling for today
        self._strikes = 0               # consecutive 429s
        self._day = datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")  # eBay's day ends midnight Pacific
        self._usage_key = f"ebay_calls_{self._day}"
        # Calls already made today by earlier runs count too, so test runs cannot use up the daily run's allowance.
        try:
            self.calls = db.rotation_offset(self._usage_key)
        except Exception:
            self.calls = 0
        self.calls_at_start = self.calls
        if self.calls >= self.max_calls:
            self.blocked = True

    def save_usage(self) -> None:
        """Remember today's call count in the database (call from the main thread)."""
        try:
            self.db.set_rotation_offset(self._usage_key, self.max_calls if self.blocked else self.calls)
            self.db.commit()
        except Exception as e:
            log.warning("could not save eBay usage: %s", e)

    def available(self):
        if not self.settings.get("enabled", True):
            return False, "disabled in settings"
        if not (self.client_id and self.client_secret):
            return False, "EBAY_CLIENT_ID / EBAY_CLIENT_SECRET not set"
        return True, ""

    # ---------- auth ----------
    def _auth_header(self) -> dict[str, str]:
        with self._auth_lock:
            self._refresh_token()
        return {
            "Authorization": f"Bearer {self._token}",
            "X-EBAY-C-MARKETPLACE-ID": self.settings.get("marketplace", "EBAY_US"),
        }

    def _refresh_token(self) -> None:
        if not self._token or time.time() > self._token_exp - 60:
            basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
            r = SESSION.post(
                f"{API}/identity/v1/oauth2/token",
                headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
                data={"grant_type": "client_credentials", "scope": SCOPE},
                timeout=30,
            )
            r.raise_for_status()
            j = r.json()
            self._token = j["access_token"]
            self._token_exp = time.time() + int(j.get("expires_in", 7200))

    def _get(self, path: str, params: dict | None = None) -> dict | None:
        """GET one eBay API path. Returns None when eBay's limit is reached (callers then stop for today)."""
        for attempt in range(3):
            with self._lock:
                if self.blocked or self.calls >= self.max_calls:
                    return None
                self.calls += 1
            r = SESSION.get(f"{API}{path}", params=params, headers=self._auth_header(), timeout=30)
            if r.status_code == 404:
                return {}
            if r.status_code == 429:
                if self._rate_limited(r, attempt):
                    return None
                continue
            r.raise_for_status()
            self._strikes = 0
            return r.json()
        return None

    def _rate_limited(self, r, attempt: int) -> bool:
        """Handle a 429. True = give up for today; False = waited a little, try again."""
        text = (r.text or "")[:400].lower()
        daily = any(w in text for w in ("call limit", "daily", "quota", "exceeded the number of times"))
        with self._lock:
            self._strikes += 1
            if daily or self._strikes >= 6:
                if not self.blocked:
                    log.warning("eBay refused with 429 (%s); no more eBay calls today", "daily limit" if daily else "repeatedly")
                self.blocked = True
                return True
        try:
            wait = min(float(r.headers.get("Retry-After", "")), 30.0)
        except ValueError:
            wait = 5.0 * (attempt + 1)
        time.sleep(wait)
        return False

    # ---------- search ----------
    def search(self) -> Iterator[Listing]:
        limit = min(int(self.settings.get("results_per_query", 100)), 200)
        for brand, cat, query in self.cfg.search_pairs():
            lo, hi = self.cfg.category(cat)["price_usd"]
            base_filter = f"price:[{lo}..{hi}],priceCurrency:USD,conditions:{{NEW|USED}}"
            passes = [
                {"sort": "newlyListed", "filter": base_filter},
                {"sort": "endingSoonest", "filter": base_filter + ",buyingOptions:{AUCTION}"},
            ]
            # eBay's search takes only one category ID per request ("Currently, you can pass in only one
            # category ID per request"; two IDs give HTTP 400), so a category with several IDs is searched once per ID.
            cat_ids = [c.strip() for c in str(self.cfg.category(cat).get("ebay_category_ids") or "").split(",")
                       if c.strip()] or [None]
            for p, cat_id in ((p, c) for p in passes for c in cat_ids):
                params = {"q": f"{brand.name} {query}", "limit": limit, **p}
                if cat_id:
                    params["category_ids"] = cat_id
                try:
                    data = self._get("/buy/browse/v1/item_summary/search", params)
                except Exception as e:  # keep going on one bad query
                    self.stats["errors"] += 1
                    log.warning("eBay search failed for %r: %s", params["q"], e)
                    continue
                if data is None:
                    log.info("eBay daily call budget or rate limit reached")
                    self.save_usage()
                    return
                self.stats["queries"] += 1
                for it in data.get("itemSummaries", []) or []:
                    l = self._to_listing(it, cat, brand.name)
                    if l:
                        self.stats["listings"] += 1
                        yield l
            self.save_usage()

    def _to_listing(self, it: dict, cat: str, brand: str) -> Listing | None:
        price_obj = it.get("price") or it.get("currentBidPrice") or {}
        try:
            price = float(price_obj.get("value"))
        except (TypeError, ValueError):
            return None
        opts = it.get("buyingOptions") or []
        return Listing(
            source=self.name,
            source_id=it["itemId"],
            url=it.get("itemWebUrl") or "",
            title=it.get("title", ""),
            price=price,
            currency=price_obj.get("currency", "USD"),
            description=it.get("shortDescription", "") or "",
            condition_raw=it.get("condition"),
            category_hint=cat,
            brand_hint=brand,
            is_auction="AUCTION" in opts,
            end_time=it.get("itemEndDate"),
            image_url=(it.get("image") or {}).get("imageUrl"),
            seller=(it.get("seller") or {}).get("username"),
            site="eBay",
            needs_detail=True,
        )

    # ---------- full description ----------
    def enrich(self, l: Listing) -> Listing:
        with self._lock:
            if self.details >= self.max_details:
                return l
            self.details += 1
        try:
            data = self._get(f"/buy/browse/v1/item/{l.source_id}")
        except Exception as e:
            log.warning("eBay item fetch failed %s: %s", l.source_id, e)
            return l
        if not data:
            return l
        aspects = "; ".join(
            f"{a.get('name')}: {a.get('value')}" for a in (data.get("localizedAspects") or []) if a.get("name")
        )
        parts = [
            f"Item specifics: {aspects}" if aspects else "",
            f"Condition notes: {data.get('conditionDescription')}" if data.get("conditionDescription") else "",
            html_to_text(data.get("description")),
        ]
        l.description = "\n".join(p for p in parts if p)
        l.brand_raw = data.get("brand") or l.brand_raw
        l.size_raw = data.get("size") or l.size_raw
        l.needs_detail = False
        return l
