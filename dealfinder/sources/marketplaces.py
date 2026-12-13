"""Read second-hand marketplaces directly from their public web pages.

For each site (config/marketplaces.yaml):
  1. open a few results pages a day (brand pages or searches), rotating through brands
  2. collect links to listings not seen before
  3. open each new listing and read the product data the page publishes for search
     engines (schema.org JSON-LD, Open Graph tags), plus page text as a fallback

Every page is checked against robots.txt first. No logins, no CAPTCHA solving, no
proxies; a site that blocks the reader is left alone for the rest of the run."""
from __future__ import annotations

import html as htmlmod
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Iterator, Optional
from urllib.parse import quote, quote_plus, urljoin

import requests

from ..http import USER_AGENT, Throttle, allowed_by_robots
from ..models import Listing
from ..textnorm import normalize
from .base import Source
from .ebay import html_to_text
from .jsonld import extract_product

log = logging.getLogger(__name__)

BLOCK_MARKERS = ("captcha", "verify you are human", "are you a robot", "unusual traffic", "access denied",
                 "pardon our interruption", "cf-challenge", "challenge-platform", "px-captcha", "datadome",
                 "request unsuccessful", "attention required")
SOLD_STATES = {"soldout", "outofstock", "discontinued"}
_render_slots = threading.Semaphore(2)  # at most two headless browsers at once


# ------------------------------------------------------------------ page helpers
def brand_slug(name: str) -> str:
    return re.sub(r"\s+", "-", normalize(name.replace("&", " ")).strip())


def brand_us(name: str) -> str:
    return quote(re.sub(r"\s+", "_", name.strip()), safe="_&'")


def fill(template: str, brand: str, query: str = "", cat: str = "", slugs: dict | None = None) -> str:
    slug = (slugs or {}).get(brand) or brand_slug(brand)
    return (template.replace("{query}", quote_plus(f"{brand} {query}".strip()))
            .replace("{brand_slug}", slug).replace("{brand_us}", brand_us(brand)).replace("{cat}", cat)
            .replace("{brand_q}", quote(brand.strip().lower(), safe="")))


def find_listing_links(page: str, base_url: str, pattern: str) -> list[tuple[str, str]]:
    """(absolute url, id) for every listing link in a page, including links inside embedded JSON."""
    text = htmlmod.unescape((page or "").replace("\\/", "/").replace("\\u002F", "/"))
    seen, out = set(), []
    for m in re.finditer(pattern, text):
        lid = m.group("id")
        if lid in seen:
            continue
        seen.add(lid)
        out.append((urljoin(base_url, m.group(0)), lid))
    return out


_META = re.compile(r'<meta\s+[^>]*?(?:property|name|itemprop)=["\']([^"\']+)["\'][^>]*?content=["\']([^"\']*)["\']', re.I)
_META_REV = re.compile(r'<meta\s+[^>]*?content=["\']([^"\']*)["\'][^>]*?(?:property|name|itemprop)=["\']([^"\']+)["\']', re.I)


def meta_tags(page: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in _META.findall(page or ""):
        out.setdefault(k.lower(), htmlmod.unescape(v))
    for v, k in _META_REV.findall(page or ""):
        out.setdefault(k.lower(), htmlmod.unescape(v))
    return out


def _num(x: Any) -> Optional[float]:
    if x is None:
        return None
    m = re.search(r"\d[\d,]*(?:\.\d+)?", str(x))
    return float(m.group(0).replace(",", "")) if m else None


def looks_blocked(status: int, page: str) -> Optional[str]:
    if status in (401, 403, 429, 503):
        return f"HTTP {status}"
    low = (page or "")[:20000].lower()
    for mk in BLOCK_MARKERS:
        if mk in low:
            return f"bot check ('{mk}')"
    return None


def _closes_in(text: str) -> Optional[str]:
    """'closes in 04 Days : 03 Hrs : 45 Mins' -> ISO end time (UTC)."""
    m = re.search(r"closes in\s*(\d+)\s*Days?\s*:\s*(\d+)\s*Hrs?\s*:\s*(\d+)\s*Mins?", text or "", re.I)
    if not m:
        return None
    from datetime import datetime, timedelta, timezone
    d, h, mi = (int(x) for x in m.groups())
    return (datetime.now(timezone.utc) + timedelta(days=d, hours=h, minutes=mi)).replace(microsecond=0).isoformat()


def parse_listing(page: str, url: str, site: str, lid: str, default_currency: str = "USD",
                  category_hint: Optional[str] = None, brand_hint: Optional[str] = None,
                  price_text: Optional[str] = None) -> Optional[Listing]:
    """price_text: a regex with one group, tried on the page text when the page has no price in its data
    (auction sites show 'Current Bid $22.00'). Such listings are marked as auctions."""
    prod = extract_product(page) or {}
    meta = meta_tags(page)
    title = prod.get("name") or meta.get("og:title") or meta.get("twitter:title")
    price = prod.get("price")
    if price is None:
        price = _num(meta.get("product:price:amount") or meta.get("og:price:amount") or meta.get("price"))
    auction_end = None
    if price is None and price_text:
        text = html_to_text(re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", page or ""))
        m = re.search(price_text, text, re.I)
        price = _num(m.group(1)) if m else None
        auction_end = _closes_in(text) or ""
    currency = (prod.get("currency") or meta.get("product:price:currency") or meta.get("og:price:currency")
                or meta.get("pricecurrency") or default_currency)
    if not title or not price:
        return None
    desc = prod.get("description") or meta.get("og:description") or meta.get("description") or ""
    desc = html_to_text(desc)
    if len(desc) < 300:  # descriptions are often short in the data; the page text has the details
        body = html_to_text(re.sub(r"(?is)<(header|nav|footer)\b.*?</\1>", " ", page))
        desc = (desc + "\n\nPage text: " + body[:2500]).strip()
    avail = (prod.get("availability") or meta.get("product:availability") or "").replace(" ", "").lower()
    return Listing(
        source=site, source_id=lid, url=url, title=htmlmod.unescape(title).strip()[:300], price=float(price),
        currency=str(currency).upper()[:3], description=desc, condition_raw=prod.get("condition"),
        brand_raw=prod.get("brand"), size_raw=prod.get("size"), category_hint=category_hint,
        brand_hint=brand_hint, image_url=meta.get("og:image"), site=site, sold=avail in SOLD_STATES,
        is_auction=auction_end is not None, end_time=auction_end or None,
    )


# ------------------------------------------------------------------ fetching
@dataclass
class Page:
    status: int
    html: str
    blocked: Optional[str] = None


class Fetcher:
    """Plain HTTP first; a headless browser only when a site needs JavaScript and settings allow."""

    def __init__(self, delay: float, render: str = "auto"):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.8"})
        self.throttle = Throttle(delay)
        self.render_mode = render
        self._pw = self._browser = None

    def get(self, url: str, render: bool = False) -> Page:
        self.throttle.wait(url)
        if render:
            return self._render(url)
        try:
            r = self.session.get(url, timeout=30)
        except requests.RequestException as e:
            return Page(0, "", None if "timed out" in str(e).lower() else None)
        return Page(r.status_code, r.text if r.status_code < 400 else "",
                    looks_blocked(r.status_code, "") if r.status_code >= 400 else None)

    @property
    def can_render(self) -> bool:
        if self.render_mode == "never":
            return False
        try:
            import playwright  # noqa: F401
            return True
        except ImportError:
            return False

    def _render(self, url: str) -> Page:
        with _render_slots:
            try:
                if self._browser is None:
                    from playwright.sync_api import sync_playwright
                    self._pw = sync_playwright().start()
                    self._browser = self._pw.chromium.launch(headless=True)
                ctx = self._browser.new_context(user_agent=USER_AGENT, locale="en-US")
                try:
                    page = ctx.new_page()
                    resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(3000)
                    status = resp.status if resp else 0
                    content = page.content()
                finally:
                    ctx.close()
            except Exception as e:
                log.warning("render failed for %s: %s", url, e)
                return Page(0, "")
        return Page(status, content if status < 400 else "", looks_blocked(status, "") if status >= 400 else None)

    def close(self) -> None:
        try:
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass


# ------------------------------------------------------------------ the source
class MarketplaceSource(Source):
    name = "marketplaces"

    def __init__(self, cfg, db):
        super().__init__(cfg, db)
        mk = cfg.marketplaces or {}
        self.defaults = mk.get("defaults", {})
        self.sites = {k: v for k, v in (mk.get("sites") or {}).items() if v.get("enabled", True)}
        self.site_stats: dict[str, dict[str, Any]] = {}

    def available(self) -> tuple[bool, str]:
        if not self.settings.get("enabled", True):
            return False, "disabled in settings"
        if not self.sites:
            return False, "no marketplaces enabled in config/marketplaces.yaml"
        return True, ""

    def opt(self, site: dict, key: str, default=None):
        return site.get(key, self.defaults.get(key, default))

    def list_jobs(self, name: str, site: dict) -> list[tuple[str, Optional[str], str]]:
        """Today's results pages for one site: (brand, category or None, url), rotating daily."""
        cats = site.get("categories") or {}
        only = set(site.get("only_categories") or [])
        slugs = site.get("brand_slugs") or {}
        jobs, seen = [], set()
        if site.get("list_by", "pair") == "brand":
            brands = sorted({b.name: b for b, _, _ in self.cfg.search_pairs()}.values(), key=lambda b: (b.tier, b.name))
            for b in brands:
                if only and not (only & set(b.categories)):
                    continue
                url = fill(site["list_url"], b.name, slugs=slugs)
                if url not in seen:
                    seen.add(url)
                    jobs.append((b.name, None, url))
        else:
            for b, cat, q in self.cfg.search_pairs():
                if only and cat not in only:
                    continue
                if "{cat}" in site["list_url"] and cat not in cats:
                    continue
                url = fill(site["list_url"], b.name, q, str(cats.get(cat, "")), slugs)
                if url not in seen:
                    seen.add(url)
                    jobs.append((b.name, cat, url))
        if not jobs:
            return []
        budget = int(self.opt(site, "max_list_pages", 25))
        key = f"mkt:{name}"
        start = self.db.rotation_offset(key) % len(jobs)
        n = min(budget, len(jobs))
        self.db.set_rotation_offset(key, (start + n) % len(jobs))
        return [jobs[(start + i) % len(jobs)] for i in range(n)]

    def search(self) -> Iterator[Listing]:
        plans = {}
        for name, site in self.sites.items():
            known = {r[0] for r in self.db.conn.execute("SELECT key FROM listings WHERE source=?", (name,))}
            plans[name] = (site, self.list_jobs(name, site), known)
        results: dict[str, list[Listing]] = {}
        with ThreadPoolExecutor(max_workers=max(1, len(plans))) as pool:
            futs = {name: pool.submit(self._run_site, name, *plan) for name, plan in plans.items()}
            for name, fut in futs.items():
                try:
                    results[name] = fut.result()
                except Exception as e:  # one broken site must not stop the others
                    log.exception("marketplace %s crashed", name)
                    self.site_stats.setdefault(name, {})["status"] = f"error: {e}"[:150]
                    results[name] = []
        for name, items in results.items():
            st = self.site_stats.get(name, {})
            self.stats["queries"] += st.get("list_pages", 0)
            self.stats["listings"] += len(items)
            self.stats["errors"] += st.get("errors", 0)
            yield from items

    def _run_site(self, name: str, site: dict, jobs: list, known: set[str]) -> list[Listing]:
        st = {"status": "ok", "list_pages": 0, "links_new": 0, "listing_pages": 0, "listings": 0,
              "robots_skipped": 0, "no_data": 0, "errors": 0}
        self.site_stats[name] = st
        f = Fetcher(float(self.opt(site, "delay_seconds", 6)), self.opt(site, "render", "auto"))
        pattern = site["listing_pattern"]
        max_items = int(self.opt(site, "max_listing_pages", 150))
        found: dict[str, tuple[str, Optional[str], Optional[str]]] = {}
        out: list[Listing] = []
        use_render = self.opt(site, "render", "auto") == "always" and f.can_render
        try:
            for brand, cat, url in jobs:
                if len(found) >= max_items:
                    break
                if not allowed_by_robots(url):
                    st["robots_skipped"] += 1
                    continue
                page = f.get(url, render=use_render)
                st["list_pages"] += 1
                if page.blocked:
                    st["status"] = f"blocked: {page.blocked}"
                    break
                links = find_listing_links(page.html, url, pattern)
                if not links and not use_render and self.opt(site, "render", "auto") == "auto" and f.can_render:
                    page = f.get(url, render=True)  # results are built by JavaScript on this site
                    links = find_listing_links(page.html, url, pattern)
                    if links:
                        use_render = True
                if not links:
                    why = looks_blocked(page.status, page.html)
                    if why and page.status:
                        st["status"] = f"blocked: {why}"
                        break
                    if page.status >= 400 or page.status == 0:
                        st["errors"] += 1
                    continue
                need = brand_slug(brand) if site.get("link_must_name_brand") else None
                for link, lid in links:
                    if f"{name}:{lid}" in known or link in found:
                        continue
                    if need and need not in re.sub(r"[^a-z0-9]+", "-", link.lower()):
                        continue   # the site's search also returns loosely related items
                    found[link] = (lid, cat, brand)
            st["links_new"] = len(found)

            for link, (lid, cat, brand) in list(found.items())[:max_items]:
                if st["status"] != "ok":
                    break
                if not allowed_by_robots(link):
                    st["robots_skipped"] += 1
                    continue
                page = f.get(link)
                st["listing_pages"] += 1
                if page.blocked:
                    st["status"] = f"blocked: {page.blocked}"
                    break
                l = parse_listing(page.html, link, name, lid, self.opt(site, "currency", "USD"), cat, brand,
                                  site.get("price_text"))
                if l is None and f.can_render and self.opt(site, "render", "auto") != "never":
                    page = f.get(link, render=True)
                    l = parse_listing(page.html, link, name, lid, self.opt(site, "currency", "USD"), cat, brand,
                                  site.get("price_text"))
                if l is None:
                    st["no_data"] += 1
                    if page.status and looks_blocked(page.status, page.html) and st["no_data"] >= 3 and not out:
                        st["status"] = "blocked: bot check on listing pages"
                        break
                    continue
                out.append(l)
            if jobs and st["robots_skipped"] == len(jobs):
                st["status"] = "skipped: robots.txt disallows these pages"
        finally:
            f.close()
        st["listings"] = len(out)
        log.info("marketplace %s: %s", name, st)
        return out
