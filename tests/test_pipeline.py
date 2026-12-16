import time
"""End-to-end dry run with sample listings and a stand-in for the AI (no network, no API key)."""
import json
import random

from dealfinder.config import load_config
from dealfinder.db import DB
from dealfinder.extract import ExtractionResult
from dealfinder.main import run
from dealfinder.models import Listing
from dealfinder.sources.base import Source

CFG = load_config()


def shoe(i, price, cond="excellent", size=9, sold=False, color="black", title=None):
    return Listing(
        source="fixture", source_id=str(i), url=f"https://example.com/{i}",
        title=title or f"Edward Green Chelsea black calf oxford UK {size}E",
        price=price, category_hint="dress_shoes", sold=sold,
        description="Worn twice, no flaws.",
        extra={"ex": {
            "is_relevant": True, "category": "dress_shoes", "item_type": "oxford", "main_material": "leather", "brand": "Edward Green",
            "condition_grade": cond, "primary_color": color, "handmade_or_bespoke": False,
            "model_line": "Chelsea", "sizes": {"shoe_uk": size}, "flaws": [], "red_flags": [],
            "summary": "Edward Green Chelsea oxford",
        }},
    )


class FixtureSource(Source):
    name = "fixture"

    def __init__(self, cfg, db, listings):
        super().__init__(cfg, db)
        self.listings = listings

    def available(self):
        return True, ""

    def search(self):
        yield from self.listings


class StubExtractor:
    def __init__(self):
        self.calls = 0

    def extract(self, key, l):
        self.calls += 1
        return ExtractionResult(key, l.extra["ex"], None, 500, 150)

    def extract_batch(self, items):
        return [self.extract(k, l) for k, l in items]

    def cost_usd(self):
        return self.calls * 0.000125


def test_full_run(tmp_path, monkeypatch):
    for k in ("SMTP_USER", "SMTP_PASSWORD", "ALERT_TO"):
        monkeypatch.delenv(k, raising=False)
    db = DB(tmp_path / "t.db")
    rnd = random.Random(1)
    # 30 comparable listings (all sizes, some sold) around $650
    comps = [shoe(i, rnd.uniform(560, 760), size=rnd.choice([8, 9, 10, 11]), sold=i % 3 == 0) for i in range(30)]
    deal = shoe(100, 275)                         # ~58% below -> deal
    close = shoe(101, 450, title="Edward Green Chelsea oxford in black calf, UK 9E")   # ~31% below -> close call
    wrong_size = shoe(102, 200, size=8)           # cheap but not his size
    brown = shoe(103, 200, color="brown")         # wrong color
    worn = shoe(104, 200, cond="fair")            # below minimum condition
    listings = comps + [deal, close, wrong_size, brown, worn]

    ex = StubExtractor()
    out = tmp_path / "docs"
    stats = run(CFG, db, [FixtureSource(CFG, db, listings)], ex, out, send=True)

    assert ex.calls == len(listings)
    data = json.loads((out / "deals.json").read_text())
    deal_keys = [d["key"] for d in data["deals"]]
    close_keys = [d["key"] for d in data["close_calls"]]
    assert deal_keys == ["fixture:100"], deal_keys
    assert "fixture:101" in close_keys
    d = data["deals"][0]
    assert d["deal_basis"] == "comps" and d["discount_pct"] >= 35
    assert "Edward Green Chelsea" in d["basis"]
    html = (out / "index.html").read_text()
    assert "Edward Green" in html and "Learning period" in html
    assert stats["deals"] == 1

    # Second run: nothing is re-read by the AI; a price drop on the close call makes it a deal.
    close.price = 250
    ex2 = StubExtractor()
    run(CFG, db, [FixtureSource(CFG, db, listings)], ex2, out, send=False)
    assert ex2.calls == 0
    data = json.loads((out / "deals.json").read_text())
    assert {"fixture:100", "fixture:101"} <= {d["key"] for d in data["deals"]}
    # the same listing twice (same brand and title) shows once, at its lower price
    twin = shoe(105, 240, title=deal.title)
    run(CFG, db, [FixtureSource(CFG, db, listings + [twin])], StubExtractor(), out, send=False)
    keys = {d["key"] for d in json.loads((out / "deals.json").read_text())["deals"]}
    assert "fixture:105" in keys and "fixture:100" not in keys
    db.close()


def test_retail_fallback_for_new_items(tmp_path):
    db = DB(tmp_path / "t.db")
    l = shoe(1, 500, cond="new_with_tags")
    l.original_price = 1400
    run(CFG, db, [FixtureSource(CFG, db, [l])], StubExtractor(), tmp_path / "docs", send=False)
    data = json.loads((tmp_path / "docs" / "deals.json").read_text())
    assert data["deals"] and data["deals"][0]["deal_basis"] == "retail"
    db.close()


def bag(i, price, item_type="briefcase", material="leather", brand="Bennett Winch", source="fixture",
        original=None, title=None):
    l = Listing(source=source, source_id=str(i), url=f"https://example.com/b{i}", title=title or f"{brand} bag {i}",
                price=price, category_hint="bag", original_price=original,
                extra={"ex": {"is_relevant": True, "category": "bag", "item_type": item_type,
                              "main_material": material, "brand": brand, "condition_grade": "new_with_tags",
                              "primary_color": "brown", "handmade_or_bespoke": True, "sizes": {},
                              "flaws": [], "red_flags": [], "summary": "bag"}})
    return l


class ShopSource(FixtureSource):
    name = "store_feeds"


def test_bad_matches_from_first_real_run_are_gone(tmp_path, monkeypatch):
    """The first live run flagged wash bags, canvas totes and a shop's full-price catalogue as deals."""
    monkeypatch.setitem(CFG.settings["categories"]["bag"], "paused", False)   # bags are paused in settings
    db = DB(tmp_path / "t.db")
    briefcases = [bag(i, 1500 + i * 20, source="store_feeds") for i in range(12)]
    wash_bag = bag(50, 375, item_type="toiletry_bag", source="store_feeds")
    canvas_tote = bag(51, 375, item_type="tote", material="canvas", source="store_feeds")
    leather_tote = bag(52, 600, item_type="tote", source="store_feeds")           # full price: not a deal
    marked_down = bag(53, 700, source="store_feeds", original=1600)               # 56% markdown: a deal
    other_maker = bag(54, 165, brand="Epperson Mountaineering", source="store_feeds",
                      title="Epperson Mountaineering Climb Tote")                 # sold by Drake's, not on the list
    other_maker.brand_raw = "Drake's"                                             # the shop's vendor field
    used_briefcase = bag(55, 600)                                                 # resale, ~61% below briefcases
    shop = ShopSource(CFG, db, briefcases + [wash_bag, canvas_tote, leather_tote, marked_down, other_maker])
    shop.listings = briefcases + [wash_bag, canvas_tote, leather_tote, marked_down, other_maker]
    run(CFG, db, [shop, FixtureSource(CFG, db, [used_briefcase])], StubExtractor(), tmp_path / "docs", send=False)
    data = json.loads((tmp_path / "docs" / "deals.json").read_text())
    keys = {d["key"] for d in data["deals"]} | {d["key"] for d in data["close_calls"]}
    assert "store_feeds:53" in {d["key"] for d in data["deals"]}
    assert "fixture:55" in {d["key"] for d in data["deals"]}
    for bad in ("store_feeds:50", "store_feeds:51", "store_feeds:52", "store_feeds:54"):
        assert bad not in keys, bad
    reasons = dict(db.conn.execute("SELECT key, reject_reason FROM listings WHERE status='rejected'").fetchall())
    assert "toiletry_bag" in reasons["store_feeds:50"] and "canvas" in reasons["store_feeds:51"]
    assert "Epperson" in reasons["store_feeds:54"]
    d = next(d for d in data["deals"] if d["key"] == "fixture:55")
    assert "briefcase" in d["basis"]
    db.close()


def test_ebay_429_stops_calls_and_remembers(tmp_path, monkeypatch):
    import os
    from dealfinder.config import load_config
    from dealfinder.db import DB
    from dealfinder.sources import ebay as eb
    monkeypatch.setenv("EBAY_CLIENT_ID", "x"); monkeypatch.setenv("EBAY_CLIENT_SECRET", "y")
    db = DB(str(tmp_path / "d.db"))
    src = eb.EbaySource(load_config(), db)
    src._token, src._token_exp = "t", 9e12

    class R:
        status_code, headers, text = 429, {"Retry-After": "0"}, "{}"
    n = []
    monkeypatch.setattr(eb.SESSION, "get", lambda *a, **k: n.append(1) or R())
    monkeypatch.setattr(eb.time, "sleep", lambda s: None)
    for _ in range(4):
        assert src._get("/x") is None
    assert src.blocked and len(n) <= 6          # gave up quickly instead of ~700 retried calls
    src.save_usage()
    assert eb.EbaySource(load_config(), db).blocked   # a later run the same day does not start calling again


class LimitedStub(StubExtractor):
    """Reads one batch, then reports its free limit as used up."""
    batch_size = 3

    def __init__(self):
        super().__init__()
        self.exhausted = False

    def extract_batch(self, items):
        if self.calls:
            self.exhausted = True
            return [ExtractionResult(k, None, "daily quota used up", 0, 0) for k, _ in items]
        time.sleep(0.05)
        return super().extract_batch(items)


def test_parallel_lanes_read_everything(tmp_path, monkeypatch):
    from dealfinder.main import Lanes
    for k in ("SMTP_USER", "SMTP_PASSWORD", "ALERT_TO"):
        monkeypatch.delenv(k, raising=False)
    db = DB(tmp_path / "t.db")
    rnd = random.Random(2)
    listings = [shoe(i, rnd.uniform(560, 760), size=rnd.choice([8, 9, 10, 11]), sold=i % 3 == 0)
                for i in range(30)] + [shoe(100, 275)]
    fast, limited = StubExtractor(), LimitedStub()
    fast.label, limited.label = "gemini", "gemma"
    ex = Lanes([fast, limited])
    stats = run(CFG, db, [FixtureSource(CFG, db, listings)], ex, tmp_path / "docs", send=False)
    # anything the limited lane couldn't read went back to the queue; nothing is read twice
    assert fast.calls + limited.calls == len(listings)
    assert sum(ex.counts.values()) == len(listings)
    assert stats["deals"] == 1
    db.close()
