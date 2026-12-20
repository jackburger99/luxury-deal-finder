"""Daily run: collect -> pre-filter -> AI read -> size check -> value against comps -> report + email.

Usage:
  python -m dealfinder.main                 # full daily run
  python -m dealfinder.main --sources ebay  # only some sources
  python -m dealfinder.main --no-email
"""
from __future__ import annotations

import argparse
import json
import queue
import threading
import logging
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

from . import progress
from .comps import best_discount, is_deal, value_listing
from .config import ROOT, Config, load_config
from .db import DB, now_iso
from .extract import Extractor
from .models import CATEGORIES, Listing, condition_rank
from .notify import email_configured, send_email
from .taste import Taste
from . import votes_web
from .prefilter import guess_category, is_shorts, prefilter, to_usd
from .titlesize import clearly_wrong_size
from .textnorm import contains_phrase, normalize
from .report import render_email, render_html
from .sizes import evaluate as evaluate_size
from .sources.gsa_auctions import GsaAuctionsSource
from .sources.public_surplus import PublicSurplusSource
from .sources.base import Source
from .sources.ebay import EbaySource
from .sources.google_shopping import GoogleShoppingSource
from .sources.grailed_apify import GrailedApifySource
from .sources.etsy import EtsySource
from .sources.marketplaces import MarketplaceSource
from .sources.site_sweep import SiteSweepSource
from .sources.store_feeds import StoreFeedSource

log = logging.getLogger("dealfinder")

SOURCE_CLASSES = {
    "ebay": EbaySource,
    "etsy": EtsySource,
    "store_feeds": StoreFeedSource,
    "site_sweep": SiteSweepSource,
    "google_shopping": GoogleShoppingSource,
    "grailed_apify": GrailedApifySource,
    "marketplaces": MarketplaceSource,
    "gsa_auctions": GsaAuctionsSource,
    "public_surplus": PublicSurplusSource,
}


# ---------------------------------------------------------------- collect
def collect(cfg: Config, db: DB, sources: Iterable[Source], stats: dict) -> dict[str, Source]:
    by_name: dict[str, Source] = {}
    for src in sources:
        ok, why = src.available()
        entry = stats["sources"].setdefault(src.name, {})
        if not ok:
            entry["status"] = f"skipped: {why}"
            log.info("source %s skipped: %s", src.name, why)
            continue
        by_name[src.name] = src
        progress.note("searching stores", src.name)
        if src.name == "grailed_apify":
            by_name["grailed"] = src  # listings from it carry source='grailed'
        t0 = time.time()
        new = changed = rejected = 0
        try:
            for l in src.search():
                stats["listings_seen"] += 1
                usd = to_usd(l.price, l.currency, cfg)
                pf = prefilter(l, usd, cfg)
                if not pf.ok:
                    rejected += 1
                    continue
                outcome = db.upsert_listing(l, usd)
                new += outcome == "new"
                changed += outcome == "price_changed"
            db.commit()
            entry["status"] = "ok"
        except Exception as e:  # a broken source must not sink the run
            log.exception("source %s crashed", src.name)
            entry["status"] = f"error: {e}"[:200]
        entry.update(src.stats)
        for site, st in getattr(src, "site_stats", {}).items():
            stats["sources"][f"{src.name} / {site}"] = {
                "status": st.get("status"), "queries": st.get("list_pages", 0),
                "listings": st.get("listings", 0), "errors": st.get("errors", 0)}
        entry.update({"new": new, "price_changed": changed, "prefiltered_out": rejected,
                      "seconds": round(time.time() - t0)})
        log.info("source %s: %s", src.name, entry)
    return by_name


# ---------------------------------------------------------------- AI reading
def _enrich(sources: dict[str, Source], l: Listing) -> Listing:
    src = sources.get(l.source)
    if l.needs_detail and src is not None:
        try:
            return src.enrich(l)
        except Exception as e:  # a failed detail fetch should not lose the listing
            log.warning("enrich failed for %s: %s", l.url, e)
    return l


class Lanes:
    """Several free readers working at the same time, each on its own quota (Gemini Flash, Gemma, backups).
    Each lane takes the next batch from one shared queue, so the most promising listings are still read first."""

    def __init__(self, lanes: list):
        self.lanes = lanes
        self.batch_size = max(int(getattr(l, "batch_size", 8)) for l in lanes)
        self._own: dict[str, int] = {}
        self._lock = threading.Lock()

    @property
    def counts(self) -> dict[str, int]:
        out = dict(self._own)
        for l in self.lanes:
            for k, v in (getattr(l, "counts", None) or {}).items():
                out[k] = out.get(k, 0) + v
        return out

    @property
    def exhausted(self) -> bool:
        return all(getattr(l, "exhausted", False) for l in self.lanes)

    @property
    def requests(self) -> int:
        return sum(getattr(l, "requests", 0) or 0 for l in self.lanes)

    def cost_usd(self) -> float:
        return sum(l.cost_usd() for l in self.lanes if hasattr(l, "cost_usd"))

    def credit(self, lane, n: int) -> None:
        if getattr(lane, "counts", None) is not None:
            return      # a backup lane keeps its own per-reader counts
        with self._lock:
            label = getattr(lane, "label", "gemini")
            self._own[label] = self._own.get(label, 0) + n


def _read_in_lanes(cfg: Config, db: DB, ex: Lanes, sources: dict, rows: list, stats: dict,
                   deadline: Optional[float], sleep=time.sleep) -> None:
    todo: queue.Queue = queue.Queue()
    for r in rows:
        todo.put(r)
    done: queue.Queue = queue.Queue()
    stop = threading.Event()

    def worker(lane):
        size = max(1, int(getattr(lane, "batch_size", 8)))
        errors_back = 3          # real errors (not limits) are handed back to the queue at most 3 times
        while not stop.is_set() and not getattr(lane, "exhausted", False):
            part = []
            while len(part) < size:
                try:
                    part.append(todo.get_nowait())
                except queue.Empty:
                    break
            if not part:
                return
            items = [(r["key"], _enrich(sources, Listing(**json.loads(r["payload"])))) for r in part]
            try:
                results = lane.extract_batch(items)
            except Exception as e:      # one lane failing must not stop the others
                log.warning("%s lane failed: %s", getattr(lane, "label", "reader"), e)
                for r in part:
                    todo.put(r)
                return
            unread = [(r, res) for r, res in zip(part, results) if res.data is None and res.error != "model declined"]
            resting = getattr(lane, "retry_in", lambda: 0.0)() if unread else 0.0
            limited = bool(unread) and (getattr(lane, "exhausted", False) or resting > 0
                                        or all("quota" in (res.error or "") or "rate" in (res.error or "")
                                               for _, res in unread))
            if unread and (limited or errors_back > 0):
                if not limited:
                    errors_back -= 1
                for r, _ in unread:     # another lane (or this one, after a rest) reads them
                    todo.put(r)
                gone = {res.key for _, res in unread}
                results = [res for res in results if res.key not in gone]
            ex.credit(lane, sum(1 for res in results if res.data is not None))
            if results:
                done.put((dict(items), results))
            if unread and len(unread) == len(part) and not getattr(lane, "exhausted", False):
                sleep(min(max(resting, 5.0), 60.0))   # nothing read: let the limit pass before trying again

    threads = [threading.Thread(target=worker, args=(l,), daemon=True) for l in ex.lanes]
    for t in threads:
        t.start()
    while any(t.is_alive() for t in threads) or not done.empty():
        if deadline is not None and time.time() > deadline and not stop.is_set():
            stop.set()
            stats["ai_stopped"] = "time limit reached; the rest are read on the next run"
            log.info(stats["ai_stopped"])
        try:
            lookup, results = done.get(timeout=2)
        except queue.Empty:
            continue
        for res in results:
            stats["ai_reads"] += 1
            if res.data is None:
                stats["ai_errors"] += 1
                if res.error == "model declined":
                    db.mark_rejected(res.key, "AI declined to read")
                continue
            _store_extraction(cfg, db, res.key, lookup[res.key], res.data)
        db.commit()
    if ex.exhausted and "ai_stopped" not in stats:
        stats["ai_stopped"] = "daily free AI limits reached; the rest are read on the next run"
        log.info(stats["ai_stopped"])
    db.commit()


def read_new_listings(cfg: Config, db: DB, extractor: Extractor, sources: dict[str, Source], stats: dict,
                      deadline: Optional[float] = None) -> None:
    ai = cfg.settings.get("ai", {})
    limit = int(ai.get("max_listings_per_run", 4000))
    rows = _recheck_pending(cfg, db, db.pending_extraction(limit * 4), stats)[:limit]
    log.info("AI reading up to %d new listings", len(rows))
    progress.ai_total(len(rows))
    progress.note("AI reading listings")
    if isinstance(extractor, Lanes):
        log.info("reading with %d readers at once: %s", len(extractor.lanes),
                 ", ".join(getattr(l, "label", type(l).__name__) for l in extractor.lanes))
        return _read_in_lanes(cfg, db, extractor, sources, rows, stats, deadline)
    batch = max(1, int(getattr(extractor, "batch_size", 8)))
    chunk = batch * 10
    with ThreadPoolExecutor(max_workers=int(ai.get("enrich_concurrency", 6))) as pool:
        for start in range(0, len(rows), chunk):
            if deadline is not None and time.time() > deadline:
                stats["ai_stopped"] = "time limit reached; the rest are read on the next run"
                log.info(stats["ai_stopped"])
                break
            if getattr(extractor, "exhausted", False):
                stats["ai_stopped"] = "daily free AI limit reached; the rest are read on the next run"
                log.info(stats["ai_stopped"])
                break
            part = rows[start:start + chunk]
            listings = list(pool.map(lambda r: _enrich(sources, Listing(**json.loads(r["payload"]))), part))
            items = [(r["key"], l) for r, l in zip(part, listings)]
            for i in range(0, len(items), batch):
                if getattr(extractor, "exhausted", False) or (deadline is not None and time.time() > deadline):
                    break
                group = items[i:i + batch]
                lookup = dict(group)
                for res in extractor.extract_batch(group):
                    stats["ai_reads"] += 1
                    if res.data is None:
                        stats["ai_errors"] += 1
                        if res.error == "model declined":
                            db.mark_rejected(res.key, "AI declined to read")
                        continue  # errors stay 'new' and are retried next run
                    _store_extraction(cfg, db, res.key, lookup[res.key], res.data)
                db.commit()
    db.commit()


def _recheck_pending(cfg: Config, db: DB, rows: list, stats: dict) -> list:
    """Get the waiting listings ready for the AI, newest first:
    * listings filtered under older rules are checked again under today's rules, and auctions that have already
      ended are dropped, so no free AI read goes to a listing that can't become a deal;
    * the rest are put in order: listings seen in the last day whose title doesn't rule out the size come first,
      then ones whose title states a size that doesn't fit, then older ones. Those later ones are still read
      when there is room, because they are price comparisons for every size."""
    now = datetime.now(timezone.utc)
    recent = (now - timedelta(hours=20)).isoformat()
    ranked, dropped, ended = [], 0, 0
    for n, r in enumerate(rows):
        try:
            l = Listing(**json.loads(r["payload"]))
        except (TypeError, ValueError):
            ranked.append(((2, n), r))
            continue
        if cfg.paused(l.category_hint or guess_category(l.title)):
            continue      # paused category: left waiting (not rejected) so it can be read if turned back on
        res = prefilter(l, r["price_usd"], cfg)
        if not res.ok:
            db.mark_rejected(r["key"], res.reason)
            dropped += 1
            continue
        if l.is_auction and l.end_time:
            try:
                end = datetime.fromisoformat(str(l.end_time).replace("Z", "+00:00"))
                if end.tzinfo is None:
                    end = end.replace(tzinfo=timezone.utc)
            except ValueError:
                end = None
            if end is not None and end < now:
                db.mark_rejected(r["key"], "auction ended before it was read")
                ended += 1
                continue
        cat = l.category_hint or guess_category(l.title)
        if (r["last_seen"] or "") < recent:
            rank = 2
        elif not l.sold and clearly_wrong_size(l.title, cat, cfg.sizes):
            rank = 1
        else:
            rank = 0
        ranked.append(((rank, n), r))
    if dropped or ended:
        db.commit()
        log.info("before AI reading: %d waiting listings fail today's pre-filter, %d auctions already ended; "
                 "both dropped", dropped, ended)
    stats["prefiltered_waiting"] = dropped
    stats["ended_auctions_dropped"] = ended
    ranked.sort(key=lambda x: x[0])
    counts = [sum(1 for (k, _), _ in ranked if k == i) for i in range(3)]
    log.info("waiting to be read: %d may fit, %d title says wrong size, %d not seen in the last day", *counts)
    return [r for _, r in ranked]


def _store_extraction(cfg: Config, db: DB, key: str, l: Listing, ex: dict) -> None:
    if not ex.get("is_relevant") or ex.get("category") not in CATEGORIES:
        db.mark_rejected(key, f"not relevant ({ex.get('category')})")
        return
    if ex["category"] in ("trousers", "suit") and is_shorts(l.title):
        db.mark_rejected(key, "shorts, not trousers")
        return
    rules = cfg.category(ex["category"])
    itype, material = ex.get("item_type") or "other", ex.get("main_material") or "unknown"
    allowed_types = rules.get("allowed_item_types")
    if allowed_types and itype not in allowed_types:
        db.mark_rejected(key, f"wrong item type: {itype}")
        return
    allowed_mat = rules.get("allowed_materials")
    if allowed_mat and material not in allowed_mat and material != "unknown":
        db.mark_rejected(key, f"wrong material: {material}")
        return
    if rules.get("require_handmade") and not ex.get("handmade_or_bespoke"):
        db.mark_rejected(key, "not stated as handmade/bespoke")
        return
    ai_brand = (ex.get("brand") or "").strip()
    if ai_brand and ai_brand.lower() not in ("unknown", "none", "n/a"):
        brand = cfg.matcher.canonical(ai_brand) or cfg.matcher.find(ai_brand)
        if brand is not None:     # a brand that isn't on the list stays rejected, whatever the title names
            brand = cfg.matcher.brand_for(brand, l.title)
    else:  # the AI couldn't tell; fall back to the title only (never the shop's name)
        brand = cfg.matcher.find(l.title)
    if brand is None:
        db.mark_rejected(key, f"brand not on list: {ai_brand or 'unknown'}")
        return
    status, note = evaluate_size(ex["category"], ex.get("sizes"), cfg.sizes)
    db.save_extraction(key, ex, {
        "payload": l.to_json(),
        "category": ex["category"],
        "brand": brand.name,
        "tier": brand.tier,
        "condition_grade": ex.get("condition_grade", "unknown"),
        "model_line": (ex.get("model_line") or None),
        "color": (ex.get("primary_color") or "").lower(),
        "size_status": status,
        "size_notes": note,
        "item_type": itype,
    })


# ---------------------------------------------------------------- deals
def _one_each(ds: list[dict]) -> list[dict]:
    """The same item listed more than once shows once, at its lowest price: same brand and title, or (Dec 17:
    a seller relisting one belt under reworded titles) same brand, type, condition, size and price."""
    def dedupe(items, key):
        best: dict[tuple, dict] = {}
        for d in items:
            k = key(d)
            if k not in best or d["price"] < best[k]["price"]:
                best[k] = d
        keep = {id(d) for d in best.values()}
        return [d for d in items if id(d) in keep]
    brand = lambda d: (d.get("brand") or "").lower()
    ds = dedupe(ds, lambda d: (brand(d), normalize(d.get("title") or "")))
    return dedupe(ds, lambda d: (brand(d), d.get("category"), d.get("item_type"), d.get("condition"),
                                 normalize(d.get("size_note") or ""), round(float(d.get("price") or 0))))


def fix_brands_from_titles(cfg: Config, db: DB) -> int:
    """Listings read before Dec 20 could carry the brand of the search that found them rather than the one in
    their own title. Puts them under the title's brand, so they are priced and compared with the right items."""
    fixed = 0
    by_name = cfg.matcher.by_name
    for r in db.conn.execute("SELECT key, title, brand FROM listings WHERE status='extracted' AND brand IS NOT NULL").fetchall():
        cur = by_name.get(r["brand"])
        new = cfg.matcher.brand_for(cur, r["title"])
        if cur is not None and new is not None and new.name != cur.name:
            db.conn.execute("UPDATE listings SET brand=?, tier=?, model_line=NULL WHERE key=?", (new.name, new.tier, r["key"]))
            fixed += 1
    db.commit()
    return fixed


def find_deals(cfg: Config, db: DB, run_started: str) -> tuple[list[dict], list[dict]]:
    rules = cfg.settings["deal_rules"]
    threshold = float(rules["min_discount_pct"])
    watch = float(rules["watchlist_discount_pct"])
    retail_threshold = float(rules.get("min_retail_discount_pct", threshold))
    retail_watch = float(rules.get("watchlist_retail_pct", watch))
    min_rank = condition_rank(rules.get("min_condition", "good"))
    size_ok = {"match", "close", "n/a"} | ({"unknown"} if rules.get("include_unknown_size") else set())

    retailers = set(rules.get("retailer_sources", ["store_feeds"]))
    deals, close = [], []
    for row in db.candidates(run_started):
        cat = row["category"]
        if cfg.paused(cat):
            continue
        if cat in ("trousers", "suit") and (row["item_type"] == "shorts" or is_shorts(row["title"])):
            continue   # shorts read as trousers on an earlier run
        crules = cfg.category(cat)
        if crules.get("allowed_item_types") and row["item_type"] not in crules["allowed_item_types"]:
            continue   # read on an earlier run under older rules (e.g. a women's crossbody bag)
        title_n = normalize(row["title"] or "")
        if any(contains_phrase(title_n, w) for w in crules.get("exclude_title_words") or []):
            continue
        want_color = cfg.category(cat).get("required_color")
        if want_color and want_color not in (row["color"] or ""):
            continue
        if condition_rank(row["condition_grade"]) > min_rank:
            continue
        if row["size_status"] not in size_ok:
            continue
        ex = json.loads(row["extraction"] or "{}")
        payload = json.loads(row["payload"])
        retail = payload.get("original_price") or ex.get("original_retail_usd")
        if row["source"] in retailers:
            # A shop's own catalogue at its normal price is not a deal, however it compares with other
            # items. Shop listings count only through their own markdown (sale price vs. was-price).
            if not payload.get("original_price"):
                continue
            v = value_listing(db, row, rules, retail_hint=float(payload["original_price"]))
            v.discount_pct, v.baseline = None, None
            v.basis = "shop markdown"
        else:
            v = value_listing(db, row, rules, retail_hint=retail)
        deal, basis = is_deal(v, threshold, retail_threshold)
        pct = best_discount(v)
        if pct is None:
            continue
        d = {
            "key": row["key"], "url": row["url"], "title": row["title"], "site": row["site"],
            "brand": row["brand"], "tier": row["tier"], "category": cat, "color": row["color"],
            "category_label": cfg.category(cat)["label"],
            "price": row["price_usd"], "baseline": v.baseline, "basis": v.basis or "; ".join(v.notes),
            "n_comps": v.n_comps, "retail": v.retail, "discount_pct": pct,
            "deal_basis": basis or ("comps" if v.discount_pct is not None else "retail"),
            "condition": row["condition_grade"],
            "condition_label": (row["condition_grade"] or "").replace("_", " ").capitalize(),
            "size_status": row["size_status"], "size_note": row["size_notes"],
            "flaws": ex.get("flaws") or [], "red_flags": ex.get("red_flags") or [],
            "summary": ex.get("summary"), "handmade": ex.get("handmade_or_bespoke"),
            "item_type": (ex.get("item_type") or "").replace("_", " "),
            "image": payload.get("image_url"), "is_auction": payload.get("is_auction"),
            "end_time": payload.get("end_time"), "alerted_at": row["alerted_at"],
        }
        if (v.discount_pct is not None and v.discount_pct >= float(rules.get("check_genuine_above_pct", 75))
                and row["condition_grade"] in ("new_with_tags", "new_without_tags")):
            d["red_flags"] = list(d["red_flags"]) + ["very cheap for a new one: check it's genuine before buying"]
        if deal:
            deals.append(d)
        elif pct >= (watch if v.discount_pct is not None else retail_watch):
            close.append(d)
    deals, close = _one_each(deals), _one_each(close)
    deals.sort(key=lambda d: -d["discount_pct"])
    close.sort(key=lambda d: -d["discount_pct"])
    return deals, close


# ---------------------------------------------------------------- run
def run(cfg: Config, db: DB, sources: list[Source], extractor: Extractor,
        out_dir: Path, send: bool = True) -> dict:
    run_id = db.start_run()
    started = now_iso()
    limit = cfg.settings.get("ai", {}).get("max_run_minutes")
    deadline = time.time() + float(limit) * 60 if limit else None
    t0 = time.time()
    stats = {"listings_seen": 0, "ai_reads": 0, "ai_errors": 0, "sources": {}}
    prog = progress.Progress(stats, extractor).start()
    try:
        return _run(cfg, db, sources, extractor, out_dir, send, stats, run_id, started, deadline, t0)
    except BaseException as e:
        prog.finish("crashed", f"{type(e).__name__}: {e}"[:300])
        raise
    finally:
        if prog.step != "crashed":
            prog.finish("finished")


def _run(cfg: Config, db: DB, sources: list[Source], extractor: Extractor, out_dir: Path, send: bool,
         stats: dict, run_id, started, deadline, t0) -> dict:
    taste = Taste(db, cfg.settings.get("taste"))
    vote_site = None
    if send and (cfg.settings.get("taste") or {}).get("enabled", True):
        stats["taste"] = taste.read_votes_from_gmail()
        log.info("taste votes: %s", stats["taste"])
        vote_site = votes_web.from_env(cfg.settings.get("taste"))
        if vote_site is not None:
            stats["one_tap"] = vote_site.status
            if vote_site.ns:
                stats["taste_web"] = taste.read_votes_from_web(vote_site)
                log.info("one-tap votes: %s", stats["taste_web"])
    by_name = collect(cfg, db, sources, stats)
    coll = run_collectibles(db, by_name, stats)
    read_new_listings(cfg, db, extractor, by_name, stats, deadline)
    eb = by_name.get("ebay")
    if eb is not None and hasattr(eb, "save_usage"):
        eb.save_usage()
    stats["ai_by_reader"] = dict(getattr(extractor, "counts", None) or
                                 {"gemini": stats["ai_reads"] - stats["ai_errors"]})
    stats["ai_backlog"] = db.conn.execute("SELECT COUNT(*) FROM listings WHERE status='new'").fetchone()[0]
    stats["ai_requests"] = getattr(extractor, "requests", None)
    progress.note("checking prices for deals")
    stats["brands_fixed_from_titles"] = fix_brands_from_titles(cfg, db)
    log.info("brands corrected from listing titles: %d", stats["brands_fixed_from_titles"])
    deals, close = find_deals(cfg, db, started)
    progress.deals(len(deals), len(close))

    stats["deals"] = len(deals)
    stats["min_pct"] = float(cfg.settings["deal_rules"]["min_discount_pct"])
    stats["watch_pct"] = float(cfg.settings["deal_rules"]["watchlist_discount_pct"])
    stats["close_calls"] = len(close)
    stats["history_days"] = db.history_days()
    stats["ai_cost_usd"] = extractor.cost_usd() if hasattr(extractor, "cost_usd") else 0.0
    eb = by_name.get("ebay")
    if eb is not None:
        stats["sources"]["ebay"]["api_calls"] = getattr(eb, "calls", 0)

    out_dir.mkdir(parents=True, exist_ok=True)
    title = cfg.settings.get("report", {}).get("site_title", "Luxury Deal Finder")
    max_close = int(cfg.settings.get("report", {}).get("max_close_calls", 40))
    finds = coll.for_report() if coll else []
    stats["collectibles_shown"] = len(finds)
    (out_dir / "index.html").write_text(render_html(deals, close[:max_close], stats, title, finds), encoding="utf-8")
    (out_dir / "deals.json").write_text(json.dumps({"generated": started, "deals": deals,
                                                    "close_calls": close[:max_close], "stats": stats},
                                                   indent=2, default=str), encoding="utf-8")

    fresh = [d for d in deals if not d.get("alerted_at")]
    fresh_finds = [f for f in finds if not f.get("alerted_at")]
    shown, tinfo = taste.apply(fresh)
    stats["taste_info"] = tinfo
    if send:
        stats["run_minutes"] = round((time.time() - t0) / 60)
        progress.note("sending email")
        subject, body = render_email(shown, os.environ.get("REPORT_URL"), stats, fresh_finds,
                                     vote_to=os.environ.get("SMTP_USER"), taste=tinfo,
                                     vote_site=vote_site)
        sent = send_email(subject, body)
        if sent:
            taste.remember(shown)
            db.mark_alerted([d["key"] for d in fresh])
            if coll:
                coll.mark_alerted([f["key"] for f in fresh_finds])
        stats["email_failed"] = not sent and email_configured()
    stats["emailed"] = len(fresh) if send else 0

    stats["pruned"] = db.prune()
    db.finish_run(run_id, stats)
    log.info("done: %d deals, %d close calls, AI cost $%.2f", len(deals), len(close), stats["ai_cost_usd"])
    return stats


def run_collectibles(db: DB, by_name: dict, stats: dict):
    """Old coins, watches, Hebrew books and manuscripts, and Judaica (config/collectibles.yaml). Never sinks the run."""
    from .collectibles import Collectibles, CollectiblesAI, load_conf
    try:
        conf = load_conf()
        if not conf.get("enabled", True):
            return None
        if not os.environ.get("GEMINI_API_KEY"):
            stats["collectibles"] = {"status": "skipped: no Gemini key in this run"}
            return Collectibles(db, conf)
        progress.note("looking at collectibles")
        coll = Collectibles(db, conf, CollectiblesAI(conf, models=conf["ai"]["triage_models"]),
                            research_ai=CollectiblesAI(conf))
        stats["collectibles"] = coll.run(by_name.get("ebay"), by_name.get("public_surplus"))
        log.info("collectibles: %s", stats["collectibles"])
        return coll
    except Exception as e:
        log.exception("collectibles step failed")
        stats["collectibles"] = {"status": f"error: {e}"[:200]}
        return None


def make_extractor(cfg: Config) -> Extractor:
    ai = cfg.settings.get("ai", {})
    provider = ai.get("provider", "gemini")
    if provider == "anthropic":
        from .extract import ClaudeExtractor
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise KeyError("ANTHROPIC_API_KEY")
        a = ai.get("anthropic", {})
        return ClaudeExtractor(a.get("model", "claude-haiku-5-5"), int(ai.get("description_char_limit", 4000)),
                               int(a.get("max_concurrency", 6)))
    from .gemini import GeminiExtractor
    g = ai.get("gemini", {})
    readers = []   # order of use: Gemini, OpenAI, Cloudflare, Mistral, OpenRouter, Groq; each only if its key is set
    # Without GEMINI_API_KEY Gemini is simply left out (manual test runs are started that way, so they cannot
    # spend the Gemini daily quota the scheduled run needs).
    gemini_lanes = []
    if os.environ.get("GEMINI_API_KEY"):
        from .gemini import _is_gemma
        models = g.get("models", ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"])
        # With parallel reading, the Gemma models (their own free quota) read at the same time as the Flash
        # models instead of waiting for them to run out.
        groups = ([[m for m in models if not _is_gemma(m)], [m for m in models if _is_gemma(m)]]
                  if ai.get("parallel_readers", True) else [models])
        for group in groups:
            if not group:
                continue
            gx = GeminiExtractor(
                group,
                batch_size=int(g.get("batch_size", 8)),
                char_limit=int(ai.get("description_char_limit", 2500)),
                max_requests_per_model=int(g.get("max_requests_per_model_per_day", 450)),
                min_interval=float(g.get("min_seconds_between_requests", 6)),
                gemma_min_interval=float(g.get("gemma_min_seconds_between_requests", 40)),
                gemma_char_limit=int(g.get("gemma_description_char_limit", 1500)),
            )
            gx.label = "gemma" if all(_is_gemma(m) for m in group) else "gemini"
            gemini_lanes.append(gx)
        readers.extend(gemini_lanes)
    else:
        log.info("GEMINI_API_KEY not set: Gemini is not used in this run")
    from .groq import (CloudflareExtractor, FallbackExtractor, GroqExtractor, MistralExtractor, OpenAIExtractor,
                       OpenRouterExtractor)
    # name, class, default models, batch, description chars, requests per model per day, seconds between requests
    for name, cls, models, batch, chars, cap, gap in (
            ("openai", OpenAIExtractor, ["gpt-6-luna"], 8, 2500, 2000, 1),
            ("cloudflare", CloudflareExtractor, ["@cf/openai/gpt-oss-20b"], 4, 1500, 150, 3),
            ("mistral", MistralExtractor, ["mistral-small-latest"], 8, 2500, 400, 3),
            ("openrouter", OpenRouterExtractor, ["nvidia/nemotron-3.5-super-vl:free", "google/gemma-4-31b-it:free"],
             8, 2500, 25, 4),
            ("groq", GroqExtractor, ["openai/gpt-oss-120b", "openai/gpt-oss-20b"], 4, 1200, 50, 30)):
        if not (os.environ.get(cls.key_env) and all(os.environ.get(e) for e in getattr(cls, "also_env", ()))):
            continue
        q = ai.get(name, {})
        if q.get("enabled") is False:
            continue
        kw = {}
        if cls is OpenAIExtractor:
            kw = {"run_cap_usd": float(q.get("max_usd_per_run", 1.0)),
                  "month_cap_usd": float(q.get("max_usd_per_month", 20.0)),
                  "price_in": float(q.get("usd_per_million_input", 0.10)),
                  "price_out": float(q.get("usd_per_million_output", 0.50))}
        r = cls(q.get("models", models), batch_size=int(q.get("batch_size", batch)),
                char_limit=int(q.get("description_char_limit", chars)),
                max_requests_per_model=int(q.get("max_requests_per_model_per_day", cap)),
                min_interval=float(q.get("min_seconds_between_requests", gap)), **kw)
        if name == "openrouter":
            # Its free models think before answering; give them room and ask for little thinking.
            r.tokens_per_listing, r.tokens_base = 1200, 3000
            r.extra_body = {"reasoning": {"effort": "low"}}
        r.label = name
        readers.append(r)
    if not readers:
        raise KeyError("GEMINI_API_KEY (or another AI key)")
    if ai.get("parallel_readers", True) and len(readers) > 1:
        # Each Gemini group is a lane; the backup readers form one more lane (in their usual order).
        backups = [r for r in readers if r not in gemini_lanes]
        lanes = list(gemini_lanes)
        if backups:
            lanes.append(FallbackExtractor(backups) if len(backups) > 1 else backups[0])
        return Lanes(lanes) if len(lanes) > 1 else lanes[0]
    return FallbackExtractor(readers) if len(readers) > 1 else readers[0]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sources", help="comma-separated subset: " + ",".join(SOURCE_CLASSES))
    ap.add_argument("--db", default=str(ROOT / "data" / "deals.db"))
    ap.add_argument("--out", default=str(ROOT / "docs"))
    ap.add_argument("--no-email", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    try:
        extractor = make_extractor(cfg)
    except KeyError as e:
        log.error("%s is not set (see README: AI key)", e)
        return 2
    db = DB(args.db)
    openai = next((r for r in getattr(extractor, "readers", [extractor]) if getattr(r, "label", "") == "openai"), None)
    month_key = "openai_cents_" + datetime.now(timezone.utc).strftime("%Y-%m")
    if openai is not None:
        openai.month_spent_usd = db.rotation_offset(month_key) / 100.0
        log.info("OpenAI credit used this month so far: $%.2f (cap $%.2f a month, $%.2f a run)",
                 openai.month_spent_usd, openai.month_cap_usd, openai.run_cap_usd)
    names = args.sources.split(",") if args.sources else list(SOURCE_CLASSES)
    sources = [SOURCE_CLASSES[n.strip()](cfg, db) for n in names]
    try:
        stats = run(cfg, db, sources, extractor, Path(args.out), send=not args.no_email)
    finally:
        if openai is not None:
            try:
                db.set_rotation_offset(month_key, int(round((openai.month_spent_usd + openai.spent_usd) * 100)))
                db.commit()
            except Exception as e:
                log.warning("could not save OpenAI spend: %s", e)
        db.close()
    return 1 if stats.get("email_failed") else 0


if __name__ == "__main__":
    sys.exit(main())
