"""Collectibles: old coins, old watches, handwritten Hebrew books and manuscripts, and Judaica.

Separate from the clothing deals and not tied to sizes (see config/collectibles.yaml). Each listing is looked
at once: a quick photo check by Gemini says what it is and roughly what it is worth (so under-described items
are caught), and only the most promising few get an in-depth look (all photos, full description, a Google
Search for sold prices, eBay asking prices for the same item). Everything runs on Gemini's free tier."""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import requests
import yaml

from .http import SESSION

log = logging.getLogger(__name__)

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
CONFIG = Path(__file__).resolve().parent.parent / "config" / "collectibles.yaml"

SCHEMA = """
CREATE TABLE IF NOT EXISTS collectibles (
    key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    category TEXT,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    price_usd REAL NOT NULL,
    end_time TEXT,
    first_seen TEXT NOT NULL,
    payload TEXT NOT NULL,
    triage TEXT,
    research TEXT,
    researched_at TEXT,
    verdict TEXT,
    alerted_at TEXT
);
"""


def load_conf() -> dict:
    with open(CONFIG, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Item:
    source: str
    source_id: str
    title: str
    url: str
    price: float
    category: str
    site: str
    images: list[str] = field(default_factory=list)
    description: str = ""
    is_auction: bool = False
    end_time: Optional[str] = None

    @property
    def key(self) -> str:
        return f"{self.source}:{self.source_id}"


# ------------------------------------------------------------------ finding listings
def excluded(text: str, terms: list[str]) -> Optional[str]:
    t = " " + re.sub(r"[^a-z0-9]+", " ", (text or "").lower()) + " "
    for term in terms:
        w = " " + re.sub(r"[^a-z0-9]+", " ", term.lower()).strip() + " "
        if w.strip() and w in t:
            return term
    return None


def guess_category(title: str, conf: dict) -> Optional[str]:
    t = " " + re.sub(r"[^a-z0-9]+", " ", title.lower()) + " "
    for name, c in conf["categories"].items():
        if any(" " + k.lower() + " " in t for k in c.get("keywords") or []):
            return name
    return None


def _ebay_image(url: Optional[str], size: int = 500) -> Optional[str]:
    return re.sub(r"s-l\d+", f"s-l{size}", url) if url else None


def ebay_items(eb, conf: dict, budget: "Budget") -> list[Item]:
    out: dict[str, Item] = {}
    for cat, c in conf["categories"].items():
        lo, hi = c.get("price_usd", [10, 5000])
        for q in c.get("queries") or []:
            if not budget.ebay():
                return list(out.values())
            params = {"q": q, "limit": 50, "sort": "newlyListed",
                      "filter": f"price:[{lo}..{hi}],priceCurrency:USD"}
            if c.get("ebay_category_ids"):
                params["category_ids"] = str(c["ebay_category_ids"])
            try:
                data = eb._get("/buy/browse/v1/item_summary/search", params)
            except Exception as e:
                log.warning("collectibles: eBay search %r failed: %s", q, e)
                continue
            if data is None:
                return list(out.values())
            for it in data.get("itemSummaries") or []:
                p = it.get("price") or it.get("currentBidPrice") or {}
                try:
                    price = float(p.get("value"))
                except (TypeError, ValueError):
                    continue
                if (p.get("currency") or "USD") != "USD":
                    continue
                imgs = [(it.get("image") or {}).get("imageUrl")] + [i.get("imageUrl") for i in it.get("additionalImages") or []]
                item = Item(source="ebay", source_id=it["itemId"], title=it.get("title", ""),
                            url=it.get("itemWebUrl") or "", price=price, category=cat, site="eBay",
                            images=[u for u in imgs if u], description=it.get("shortDescription") or "",
                            is_auction="AUCTION" in (it.get("buyingOptions") or []), end_time=it.get("itemEndDate"))
                out.setdefault(item.key, item)
    return list(out.values())


def public_surplus_items(ps, conf: dict) -> list[Item]:
    """Lots the daily Public Surplus reader already saw on its Jewelry and Collectibles pages (no extra visits)."""
    out = []
    for c in getattr(ps, "all_cards", []) or []:
        if c.get("label") not in ("Jewelry", "Collectibles") or not c.get("price"):
            continue
        cat = guess_category(c["title"], conf)
        if not cat:
            continue
        out.append(Item(source="public_surplus", source_id=c["id"], title=c["title"],
                        url=f"https://www.publicsurplus.com/sms/auction/view?auc={c['id']}", price=c["price"],
                        category=cat, site=f"Public Surplus ({c.get('state') or 'US'})",
                        images=[c["image"]] if c.get("image") else [], is_auction=True, end_time=c.get("end")))
    return out


# ------------------------------------------------------------------ limits
class Budget:
    def __init__(self, conf: dict, clock=time.time):
        caps = conf.get("caps") or {}
        self.clock = clock
        self.deadline = clock() + float(caps.get("max_minutes", 25)) * 60
        self.ebay_left = int(caps.get("max_ebay_calls", 80))

    def time_left(self) -> bool:
        return self.clock() < self.deadline

    def ebay(self) -> bool:
        if self.ebay_left <= 0 or not self.time_left():
            return False
        self.ebay_left -= 1
        return True


# ------------------------------------------------------------------ Gemini
class OutOfQuota(Exception):
    pass


TRIAGE_PROMPT = """You are an expert appraiser of old coins, old watches, handwritten Hebrew books and manuscripts, and Judaica.
For each listing below you get its title, asking price, a short description and its main photo. Sellers often do not
know what they have, so judge from the PHOTO as much as from the words.
For each listing say what it most likely really is, a realistic resale value range in USD for this exact item in the
condition shown (what it would sell for, not what dealers ask), and whether it deserves an in-depth look because it
may be worth clearly more than the asking price.
Mark replica_suspect true if it looks like a copy, replica, reprint, plated fake or modern souvenir.
Set legal_concern to a short reason if it looks stolen, institution-marked (library or museum stamps), or like an
archaeological or cultural item that needs an export permit; otherwise null.
Answer with only JSON: {"results": [{"id": "1", "category": "coins|watches|hebrew_books|judaica|other",
"identified_as": "...", "value_low_usd": 0, "value_high_usd": 0, "research": true, "why": "one sentence",
"replica_suspect": false, "legal_concern": null}]}. One entry per listing, ids copied exactly."""

RESEARCH_PROMPT = """You are an expert appraiser of old coins, old watches, handwritten Hebrew books and manuscripts, and Judaica.
Research this one listing for a buyer who wants to know if it is a real bargain. The seller may not know what it is.
1. Identify it as exactly as the photos and text allow (coins: country, ruler, denomination, year, mint mark, metal,
   likely grade; watches: maker, model, reference, movement, case metal, era; Hebrew books and manuscripts: what the
   text is, script style, region, era, scribe or author if visible; Judaica: object, maker or hallmarks, metal, region, era).
2. Search for SOLD prices of the same or closest items (auction results, sold listings, dealer price guides).
   List up to 4 comparables with venue, date, price and how close each is.
3. Give a realistic value range in USD for this item as shown, and say what could make it worth more or less.
4. Verdict: "good_deal" if the asking price is clearly below value, "fair_price", "overpriced", or "unsure".
5. Confidence "low", "medium" or "high", and an authenticity caveat (what to check before buying: hallmarks,
   weight, movement photos, paper, etc.). Set authenticity to "looks_right", "uncertain" or "likely_fake".
6. legal_concern: a short reason if it may be stolen, institution-owned, or need an export permit; otherwise null.
7. search_query: 3 to 8 words that would find the same item on eBay.
Answer with only one JSON object: {"identified_as": "...", "details": "...", "comparables": [{"venue": "...",
"date": "...", "price_usd": 0, "note": "..."}], "value_low_usd": 0, "value_high_usd": 0, "value_notes": "...",
"verdict": "...", "confidence": "...", "authenticity": "...", "caveat": "...", "legal_concern": null,
"search_query": "..."}"""


class CollectiblesAI:
    def __init__(self, conf: dict, api_key: Optional[str] = None, session=None, sleep=time.sleep,
                 models: Optional[list[str]] = None):
        ai = conf.get("ai") or {}
        self.models = list(models or ai.get("research_models") or ai.get("models") or ["gemini-2.5-flash"])
        self.dead: set[str] = set()
        self.gap = float(ai.get("min_seconds_between_requests", 12))
        self.gemma_gap = float(ai.get("gemma_seconds_between_requests", 25))
        self.search = bool(ai.get("google_search", True))
        self.api_key = api_key or os.environ["GEMINI_API_KEY"]
        self.session = session or requests.Session()
        self.sleep = sleep
        self.max_image = int((conf.get("caps") or {}).get("max_image_bytes", 1500000))
        self._last = 0.0
        self.requests = 0
        self.searches = 0
        self._images: dict[str, Optional[dict]] = {}
        self.no_search: set[str] = set()   # models whose free allowance has no Google Search lookups

    def image_part(self, url: str) -> Optional[dict]:
        if url in self._images:
            return self._images[url]
        part = None
        try:
            r = SESSION.get(url, timeout=20)
            ctype = (r.headers.get("content-type") or "").split(";")[0].strip()
            if r.status_code == 200 and ctype.startswith("image/") and len(r.content) <= self.max_image:
                part = {"inline_data": {"mime_type": ctype, "data": base64.b64encode(r.content).decode()}}
        except Exception as e:
            log.info("collectibles: photo not read (%s)", type(e).__name__)
        self._images[url] = part
        return part

    def ask(self, parts: list[dict], grounded: bool = False, max_tokens: int = 4000) -> tuple[Optional[Any], dict]:
        """Returns (parsed JSON or None, grounding metadata). Raises OutOfQuota when every model is used up."""
        for _ in range(8):
            live = [m for m in self.models if m not in self.dead]
            if not live:
                raise OutOfQuota()
            searchable = [m for m in live if m not in self.no_search]
            if grounded and self.search and not searchable:
                self.search = False
            model = searchable[0] if grounded and self.search else live[0]
            wait = self._last + (self.gemma_gap if model.startswith("gemma") else self.gap) - time.monotonic()
            if wait > 0:
                self.sleep(wait)
            self._last = time.monotonic()
            body: dict[str, Any] = {"contents": [{"role": "user", "parts": parts}],
                                    "generationConfig": {"maxOutputTokens": max_tokens, "temperature": 0.2}}
            use_search = grounded and self.search
            if use_search:
                body["tools"] = [{"google_search": {}}]
            elif not model.startswith("gemma"):   # Gemma models take no JSON mode; they are asked for JSON in words
                body["generationConfig"]["responseMimeType"] = "application/json"
            self.requests += 1
            try:
                r = self.session.post(API.format(model=model), json=body, timeout=240,
                                      headers={"x-goog-api-key": self.api_key})
            except requests.RequestException as e:
                log.warning("collectibles: Gemini network error: %s", e)
                self.sleep(10)
                continue
            if r.status_code == 200:
                self._strikes = 0
                data = r.json()
                cand = (data.get("candidates") or [{}])[0]
                text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", [])
                               if not p.get("thought"))
                meta = cand.get("groundingMetadata") or {}
                if use_search and meta.get("webSearchQueries"):
                    self.searches += 1
                obj = parse_json(text)
                if obj is None:
                    log.warning("collectibles: unreadable answer from %s (finish: %s, %d chars)", model,
                                cand.get("finishReason"), len(text))
                return obj, meta
            try:
                msg = ((r.json() or {}).get("error") or {}).get("message", "")
            except ValueError:
                msg = r.text[:300]
            low = msg.lower()
            if r.status_code == 429 and ("per day" in low or "perday" in low.replace(" ", "")):
                log.info("collectibles: %s daily free quota used up", model)
                self.dead.add(model)
                continue
            if r.status_code == 429:
                strikes = getattr(self, "_strikes", 0) + 1
                self._strikes = strikes
                log.info("collectibles: %s busy (%s)", model, msg[:300])
                if use_search and ("limit: 0" in low or "ground" in low or "search" in low or strikes >= 2):
                    # Google Search lookups are not in this model's free allowance (or keep being refused): try them
                    # on the next model; when none has them, go on with the AI's own knowledge (the email says so).
                    log.warning("collectibles: Google Search lookups refused on %s; trying another model", model)
                    self.no_search.add(model)
                    self._strikes = 0
                    continue
                if strikes >= 4:
                    self._strikes = 0
                    return None, {}
                self.sleep(min(_retry_delay(msg) or 30.0, 60.0))
                continue
            if r.status_code == 404 or (r.status_code == 400 and "not found" in low):
                log.info("collectibles: model %s not available; trying the next", model)
                self.dead.add(model)
                continue
            if r.status_code == 400 and use_search and ("tool" in low or "search" in low or "grounding" in low):
                log.warning("collectibles: Google Search lookups refused (%s); going on without them", msg[:150])
                self.search = False
                continue
            if r.status_code == 403 and "api key" in low:
                raise OutOfQuota()
            if r.status_code >= 500:
                self.sleep(15)
                continue
            log.warning("collectibles: Gemini HTTP %s: %s", r.status_code, msg[:200])
            return None, {}
        return None, {}


def _retry_delay(msg: str) -> Optional[float]:
    m = re.search(r"retry in ([\d.]+)s", msg or "")
    return float(m.group(1)) + 1 if m else None


def parse_json(text: str) -> Optional[Any]:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    if "{" in text and not text.startswith("{"):
        text = text[text.index("{"):]
    if "}" in text:
        text = text[:text.rindex("}") + 1]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _num(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


# ------------------------------------------------------------------ the step
class Collectibles:
    def __init__(self, db, conf: Optional[dict] = None, ai: Optional[CollectiblesAI] = None, clock=time.time,
                 research_ai: Optional[CollectiblesAI] = None):
        self.db = db
        self.conf = conf or load_conf()
        self.ai = ai                              # photo check (many listings, cheaper models)
        self.rai = research_ai or ai              # in-depth look (few listings, best free model, Google Search)
        self.clock = clock
        db.conn.executescript(SCHEMA)
        self.stats = {"found": 0, "new": 0, "skipped_words": 0, "photo_checked": 0, "researched": 0,
                      "bargains": 0, "worth_a_look": 0, "ai_requests": 0, "google_searches": 0, "status": "ok"}

    def run(self, eb=None, ps=None) -> dict:
        budget = Budget(self.conf, self.clock)
        items: list[Item] = []
        if eb is not None and not getattr(eb, "blocked", False):
            # The clothing search stops at its own daily cap, which sits below eBay's limit; this step gets its few
            # calls from that margin (eb.blocked means eBay itself said stop, and then nothing is asked).
            eb.max_calls = getattr(eb, "max_calls", 0) + budget.ebay_left
            items += ebay_items(eb, self.conf, budget)
        if ps is not None:
            items += public_surplus_items(ps, self.conf)
        self.stats["found"] = len(items)
        self.stats["new"] = len(self._store_new(items))
        notes = []
        try:
            self._triage(self._waiting(), budget)
        except OutOfQuota:
            notes.append("photo check stopped: free AI quota used up")
        try:
            self._research(eb, budget)
        except OutOfQuota:
            notes.append("in-depth looks stopped: free AI quota used up")
        if self.rai and not self.rai.search and self.stats["researched"]:
            notes.append("values from the AI's knowledge and eBay asking prices, no sold-price lookups")
        self.stats["status"] = "; ".join(notes) or "ok"
        self.db.commit()
        ais = {id(a): a for a in (self.ai, self.rai) if a}.values()
        self.stats["ai_requests"] = sum(a.requests for a in ais)
        self.stats["google_searches"] = sum(a.searches for a in ais)
        return self.stats

    def _store_new(self, items: list[Item]) -> list[Item]:
        terms = self.conf.get("exclude_terms") or []
        new = []
        for it in items:
            if self.db.conn.execute("SELECT 1 FROM collectibles WHERE key=?", (it.key,)).fetchone():
                continue
            why = excluded(f"{it.title} {it.description}", terms)
            if why:
                self.stats["skipped_words"] += 1
            self.db.conn.execute(
                "INSERT INTO collectibles(key, source, category, title, url, price_usd, end_time, first_seen, payload, verdict)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (it.key, it.source, it.category, it.title, it.url, it.price, it.end_time, _now(),
                 json.dumps(it.__dict__), f"skipped: {why}" if why else None))
            if not why:
                new.append(it)
        return new

    def _waiting(self) -> list[Item]:
        """Listings not yet photo-checked and still for sale, newest first, taking turns across categories so a
        busy category cannot crowd out the others (left-overs are checked on later runs)."""
        rows = self.db.conn.execute(
            "SELECT category, payload FROM collectibles WHERE triage IS NULL AND verdict IS NULL"
            " AND (end_time IS NULL OR end_time > ?) ORDER BY first_seen DESC", (_now(),)).fetchall()
        by_cat: dict[str, list[Item]] = {}
        for cat, payload in rows:
            by_cat.setdefault(cat or "", []).append(Item(**json.loads(payload)))
        out, queues = [], list(by_cat.values())
        while any(queues):
            for q in queues:
                if q:
                    out.append(q.pop(0))
        return out

    # -------------------------------------------------- step 3: photo check
    def _triage(self, todo: list[Item], budget: Budget) -> None:
        if not self.ai:
            return
        cap = int((self.conf.get("caps") or {}).get("max_new_per_run", 150))
        todo = todo[:cap]
        for i in range(0, len(todo), 6):
            if not budget.time_left():
                return
            batch = todo[i:i + 6]
            parts: list[dict] = [{"text": TRIAGE_PROMPT}]
            for n, it in enumerate(batch, 1):
                parts.append({"text": f"=== Listing id={n} ===\nTitle: {it.title}\nAsking price: ${it.price:,.2f}"
                                      f"{' (current auction bid)' if it.is_auction else ''}\nSite: {it.site}\n"
                                      f"Searched as: {self.conf['categories'][it.category]['label']}\n"
                                      f"Description: {it.description[:400]}"})
                img = self.ai.image_part(_ebay_image(it.images[0]) or it.images[0]) if it.images else None
                if img:
                    parts.append(img)
            obj, _ = self.ai.ask(parts, max_tokens=12000)
            results = obj.get("results") if isinstance(obj, dict) else None
            by_id = {str(r.get("id")): r for r in results or [] if isinstance(r, dict)}
            for n, it in enumerate(batch, 1):
                r = by_id.get(str(n))
                if r is None:
                    continue
                self.stats["photo_checked"] += 1
                self.db.conn.execute("UPDATE collectibles SET triage=? WHERE key=?", (json.dumps(r), it.key))

    def _premium(self, source: str) -> float:
        return float((self.conf.get("buyer_premium") or {}).get(source, 0.0))

    def promising(self, t: dict, price: float, source: str) -> bool:
        if t.get("replica_suspect") or t.get("legal_concern") or t.get("category") == "other":
            return False
        cost = price * (1 + self._premium(source))
        return bool(t.get("research")) or _num(t.get("value_low_usd")) >= cost * float(self.conf.get("min_value_to_cost", 1.6))

    # -------------------------------------------------- step 4: in-depth look
    def _research(self, eb, budget: Budget) -> None:
        if not self.rai:
            return
        now = _now()
        rows = self.db.conn.execute(
            "SELECT key, source, price_usd, payload, triage FROM collectibles WHERE triage IS NOT NULL AND research IS NULL"
            " AND verdict IS NULL AND (end_time IS NULL OR end_time > ?)", (now,)).fetchall()
        picks = []
        for key, source, price, payload, triage in rows:
            t = json.loads(triage)
            if self.promising(t, price, source):
                picks.append((_num(t.get("value_low_usd")) / max(price, 1.0), key, source, price, payload, t))
            else:
                self.db.conn.execute("UPDATE collectibles SET verdict='not promising' WHERE key=?", (key,))
        picks.sort(reverse=True)
        cap = int((self.conf.get("caps") or {}).get("max_research_per_run", 20))
        for _, key, source, price, payload, t in picks[:cap]:
            if not budget.time_left():
                return
            it = Item(**json.loads(payload))
            if it.source == "ebay" and eb is not None:
                self._ebay_detail(eb, it, budget)
            res = self._look_up(it, t)
            if res is None:
                continue
            if it.source == "ebay" and eb is not None and res.get("search_query"):
                res["ebay_asking"] = self._ebay_asking(eb, it, res["search_query"], budget)
            verdict = self.judge(res, it.price, it.source)
            self.stats["researched"] += 1
            if verdict == "bargain":
                self.stats["bargains"] += 1
            elif verdict == "worth a look":
                self.stats["worth_a_look"] += 1
            self.db.conn.execute("UPDATE collectibles SET research=?, researched_at=?, verdict=?, payload=? WHERE key=?",
                                 (json.dumps(res), _now(), verdict, json.dumps(it.__dict__), key))
            self.db.commit()

    def _ebay_detail(self, eb, it: Item, budget: Budget) -> None:
        if not budget.ebay():
            return
        try:
            d = eb._get(f"/buy/browse/v1/item/{it.source_id}") or {}
        except Exception as e:
            log.info("collectibles: eBay item page failed: %s", e)
            return
        from .sources.ebay import html_to_text
        aspects = "; ".join(f"{a.get('name')}: {a.get('value')}" for a in d.get("localizedAspects") or [] if a.get("name"))
        desc = "\n".join(x for x in [f"Item specifics: {aspects}" if aspects else "",
                                     d.get("conditionDescription") or "", html_to_text(d.get("description"))] if x)
        if desc:
            it.description = desc[:6000]
        imgs = [(d.get("image") or {}).get("imageUrl")] + [i.get("imageUrl") for i in d.get("additionalImages") or []]
        imgs = [u for u in imgs if u]
        if imgs:
            it.images = imgs

    def _look_up(self, it: Item, t: dict) -> Optional[dict]:
        parts: list[dict] = [{"text": RESEARCH_PROMPT}, {"text": (
            f"Title: {it.title}\nAsking price: ${it.price:,.2f}"
            f"{' (current auction bid; it may go higher)' if it.is_auction else ''}"
            f"{f' plus about {self._premium(it.source):.0%} buyer premium' if self._premium(it.source) else ''}\n"
            f"Site: {it.site}\nFirst look said: {t.get('identified_as')} (${_num(t.get('value_low_usd')):,.0f}"
            f"-${_num(t.get('value_high_usd')):,.0f})\nDescription: {it.description[:4000]}")}]
        for u in it.images[:4]:
            img = self.rai.image_part(_ebay_image(u, 1000) if it.source == "ebay" else u)
            if img:
                parts.append(img)
        obj, meta = self.rai.ask(parts, grounded=True, max_tokens=16000)
        if not isinstance(obj, dict):
            return None
        obj["sources"] = [{"title": (c.get("web") or {}).get("title"), "uri": (c.get("web") or {}).get("uri")}
                          for c in meta.get("groundingChunks") or [] if (c.get("web") or {}).get("uri")][:5]
        obj["google_queries"] = list(meta.get("webSearchQueries") or [])[:4]
        obj["search_widget"] = (meta.get("searchEntryPoint") or {}).get("renderedContent")
        obj["looked_up_online"] = bool(obj["google_queries"])
        return obj

    def _ebay_asking(self, eb, it: Item, query: str, budget: Budget) -> Optional[dict]:
        if not budget.ebay():
            return None
        try:
            d = eb._get("/buy/browse/v1/item_summary/search",
                        {"q": query[:100], "limit": 30, "filter": "priceCurrency:USD"}) or {}
        except Exception:
            return None
        prices = []
        for x in d.get("itemSummaries") or []:
            if x.get("itemId") == it.source_id:
                continue
            p = _num((x.get("price") or {}).get("value"))
            if p > 0:
                prices.append(p)
        if len(prices) < 3:
            return None
        return {"median_usd": round(statistics.median(prices), 2), "count": len(prices)}

    def judge(self, res: dict, price: float, source: str) -> str:
        if res.get("legal_concern"):
            return "skipped: legal concern"
        if res.get("authenticity") == "likely_fake":
            return "likely fake"
        cost = price * (1 + self._premium(source))
        low, high = _num(res.get("value_low_usd")), _num(res.get("value_high_usd"))
        ratio = float(self.conf.get("min_value_to_cost", 1.6))
        if res.get("verdict") == "good_deal" and res.get("confidence") in ("medium", "high") and low >= cost * ratio:
            # Without an online price lookup the value rests on the AI's memory, so it is never called a bargain.
            return "bargain" if res.get("looked_up_online") else "worth a look"
        if res.get("verdict") in ("good_deal", "unsure") and (low + high) / 2 >= cost * ratio:
            return "worth a look"
        return res.get("verdict") or "unsure"

    # -------------------------------------------------- step 5: for the email
    def for_report(self) -> list[dict]:
        now = _now()
        rows = self.db.conn.execute(
            "SELECT key, category, title, url, price_usd, end_time, payload, research, verdict, alerted_at FROM collectibles"
            " WHERE verdict IN ('bargain', 'worth a look') AND (end_time IS NULL OR end_time > ?)", (now,)).fetchall()
        out = []
        for key, cat, title, url, price, end, payload, research, verdict, alerted in rows:
            r = json.loads(research)
            p = json.loads(payload)
            out.append({"key": key, "category": cat,
                        "category_label": (self.conf["categories"].get(cat) or {}).get("label", cat),
                        "title": title, "url": url, "price": price, "end_time": end, "site": p.get("site"),
                        "is_auction": p.get("is_auction"), "verdict": verdict, "alerted_at": alerted,
                        "premium": self._premium(p.get("source", "")), **{k: r.get(k) for k in (
                            "identified_as", "details", "comparables", "value_low_usd", "value_high_usd", "value_notes",
                            "confidence", "authenticity", "caveat", "sources", "google_queries", "search_widget",
                            "ebay_asking", "looked_up_online")}})
        out.sort(key=lambda d: (d["verdict"] != "bargain", -_num(d.get("value_low_usd")) / max(d["price"], 1.0)))
        return out

    def mark_alerted(self, keys: list[str]) -> None:
        now = _now()
        self.db.conn.executemany("UPDATE collectibles SET alerted_at=? WHERE key=?", [(now, k) for k in keys])
        self.db.commit()
