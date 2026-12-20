from dealfinder.config import load_config
from dealfinder.models import Listing
from dealfinder.prefilter import prefilter, to_usd
from dealfinder.sizes import evaluate
from dealfinder.sources.jsonld import extract_product

CFG = load_config()


def test_brand_count_and_uniqueness():
    names = [b.name for b in CFG.brands]
    assert 150 <= len(names) <= 200, len(names)
    assert len(names) == len(set(names))
    cats = {"suit", "trousers", "dress_shirt", "dress_shoes", "belt", "bag"}
    for b in CFG.brands:
        assert set(b.categories) <= cats, b.name
        assert b.tier in (1, 2, 3)


def test_brand_matching():
    m = CFG.matcher
    assert m.find("HERMES Etriviere black belt 90").name == "Hermès"
    assert m.find("Edward Green Chelsea 10E").name == "Edward Green"
    assert m.find("Dolce&Gabbana Martini suit").name == "Dolce & Gabbana"
    assert m.find("Cesare Attolini 54 navy suit").name == "Cesare Attolini"
    assert m.find("Ralph Lauren Purple Label Gregory suit").name == "Ralph Lauren Purple Label"
    assert m.find("Z Zegna slim suit") is None            # diffusion line excluded
    assert m.find("Emporio Armani blazer") is None
    assert m.find("Saint Crispin's 556 oxford").name == "Saint Crispin's"
    assert m.find("Generic black oxford shoes") is None


def test_prefilter():
    ok = Listing(source="t", source_id="1", url="u", title="John Lobb City II black oxford UK 10E",
                 price=450, category_hint="dress_shoes")
    assert prefilter(ok, to_usd(450, "USD", CFG), CFG).ok
    junk = Listing(source="t", source_id="2", url="u", title="John Lobb shoe trees only", price=90,
                   category_hint="dress_shoes")
    assert not prefilter(junk, 90, CFG).ok
    womens = Listing(source="t", source_id="3", url="u", title="Gucci women's black belt", price=200, category_hint="belt")
    assert not prefilter(womens, 200, CFG).ok
    no_cat = Listing(source="t", source_id="4", url="u", title="Drake's silk tie", price=150)
    assert not prefilter(no_cat, 150, CFG).ok
    shopify = Listing(source="t", source_id="5", url="u", title="Edward Green Galway boot", price=1500)
    assert prefilter(shopify, 1500, CFG).ok


def test_sizes_shoes():
    s = CFG.sizes
    assert evaluate("dress_shoes", {"shoe_uk": 9}, s)[0] == "match"
    assert evaluate("dress_shoes", {"shoe_us": 10.5}, s)[0] == "match"
    assert evaluate("dress_shoes", {"shoe_us": 11}, s)[0] == "close"
    assert evaluate("dress_shoes", {"shoe_eu": 41}, s)[0] == "no"
    assert evaluate("dress_shoes", {}, s)[0] == "unknown"


def test_sizes_suit():
    s = CFG.sizes
    assert evaluate("suit", {"jacket_eu": 50, "trouser_waist_eu": 46}, s)[0] == "match"
    st, note = evaluate("suit", {"jacket_us": 40, "jacket_length": "R", "trouser_waist_in": 34}, s)
    assert st == "close" and "tailoring" in note
    assert evaluate("suit", {"jacket_us": 40, "trouser_waist_in": 38}, s)[0] == "no"
    assert evaluate("suit", {"jacket_us": 36}, s)[0] == "no"
    assert evaluate("suit", {"jacket_us": 40, "jacket_length": "S"}, s)[0] == "no"


def test_sizes_shirt_trousers_belt():
    s = CFG.sizes
    assert evaluate("dress_shirt", {"neck_in": 16, "sleeve_in_min": 34, "sleeve_in_max": 34}, s)[0] == "match"
    assert evaluate("dress_shirt", {"neck_in": 16.5, "sleeve_in_min": 33, "sleeve_in_max": 34}, s)[0] == "match"
    assert evaluate("dress_shirt", {"neck_in": 16.5, "sleeve_in_min": 32, "sleeve_in_max": 32}, s)[0] == "no"
    assert evaluate("dress_shirt", {"neck_cm": 40}, s)[0] == "match"
    assert evaluate("dress_shirt", {"neck_in": 14.5}, s)[0] == "no"
    assert evaluate("trousers", {"trouser_waist_eu": 48}, s)[0] == "match"
    assert evaluate("trousers", {"trouser_waist_in": 26}, s)[0] == "no"
    assert evaluate("belt", {"belt_cm": 85}, s)[0] == "match"
    assert evaluate("belt", {"belt_in": 28}, s)[0] == "no"
    assert evaluate("bag", {}, s)[0] == "n/a"


def test_jsonld():
    page = """<html><script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":"Product",
    "name":"Valextra Avietta briefcase","brand":{"@type":"Brand","name":"Valextra"},"description":"Handmade in Milan.",
    "offers":{"@type":"Offer","price":"1,250.00","priceCurrency":"EUR","itemCondition":"https://schema.org/UsedCondition",
    "availability":"https://schema.org/InStock"}}]}</script></html>"""
    p = extract_product(page)
    assert p["brand"] == "Valextra" and p["price"] == 1250.0 and p["currency"] == "EUR"
    assert p["condition"] == "UsedCondition" and p["availability"] == "InStock"


def test_search_pairs():
    pairs = CFG.search_pairs()
    assert pairs[0][0].tier == 1
    assert len(pairs) > 250


def test_source_mappers(tmp_path):
    from dealfinder.db import DB
    from dealfinder.sources.ebay import EbaySource
    from dealfinder.sources.google_shopping import GoogleShoppingSource
    from dealfinder.sources.store_feeds import StoreFeedSource
    db = DB(tmp_path / "m.db")
    e = EbaySource(CFG, db)._to_listing({
        "itemId": "v1|123|0", "title": "Kiton suit 54", "price": {"value": "899.00", "currency": "USD"},
        "condition": "Pre-owned", "itemWebUrl": "https://ebay.com/itm/123", "buyingOptions": ["AUCTION"],
        "image": {"imageUrl": "https://i.ebayimg.com/x.jpg"}}, "suit", "Kiton")
    assert e.price == 899 and e.is_auction and e.needs_detail
    g = GoogleShoppingSource(CFG, db)._to_listing({
        "title": "Charvet white shirt 16.5", "extracted_price": 295.0, "extracted_old_price": 695.0,
        "product_link": "https://g.co/p/1", "source": "The RealReal", "second_hand_condition": "pre-owned",
        "product_id": "99"}, "dress_shirt", "Charvet")
    assert g.original_price == 695 and g.condition_raw == "pre-owned" and g.site == "The RealReal"
    s = StoreFeedSource(CFG, db)._to_listing({
        "id": 7, "title": "Edward Green Dover", "handle": "eg-dover", "vendor": "Edward Green",
        "body_html": "<p>Made in Northampton</p>", "product_type": "Shoes", "tags": ["sale"],
        "variants": [{"title": "UK 10", "price": "780.00", "compare_at_price": "1550.00", "available": True},
                     {"title": "UK 7", "price": "780.00", "available": False}],
        "images": [{"src": "https://cdn/x.jpg"}]}, "leffot.com")
    assert s.price == 780 and s.original_price == 1550 and s.size_raw == "In-stock sizes: UK 10"
    assert "Northampton" in s.description
    db.close()


def test_claude_extractor_parses_tool_output(monkeypatch):
    from types import SimpleNamespace
    from dealfinder.extract import TOOL, ClaudeExtractor
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    ex = ClaudeExtractor("claude-haiku-5-5")
    seen = {}

    def fake_create(**kw):
        seen.update(kw)
        block = SimpleNamespace(type="tool_use", name="record_listing",
                                input={"is_relevant": True, "category": "belt", "brand": "Hermès"})
        return SimpleNamespace(content=[block], stop_reason="tool_use",
                               usage=SimpleNamespace(input_tokens=1800, output_tokens=220))

    monkeypatch.setattr(ex.client.messages, "create", fake_create)
    l = Listing(source="t", source_id="1", url="u", title="Hermes belt 95", price=400, description="x" * 9000)
    r = ex.extract("t:1", l)
    assert r.data["brand"] == "Hermès" and r.error is None
    assert seen["tool_choice"] == {"type": "tool", "name": "record_listing"}
    assert seen["tools"] == [TOOL] and len(seen["messages"][0]["content"]) < 4500
    assert 0 < ex.cost_usd() < 0.001


def test_free_source_mappers(tmp_path):
    from dealfinder.db import DB
    from dealfinder.sources.etsy import EtsySource
    from dealfinder.sources.site_sweep import SiteSweepSource
    from dealfinder.sources.store_feeds import StoreFeedSource
    db = DB(tmp_path / "f.db")
    e = EtsySource(CFG, db)._to_listing({
        "listing_id": 55, "title": "Vintage Swaine Adeney Brigg leather briefcase", "url": "https://etsy.com/listing/55",
        "price": {"amount": 42500, "divisor": 100, "currency_code": "USD"}, "when_made": "1990s",
        "tags": ["briefcase"], "materials": ["leather"], "description": "Bridle leather, light wear."}, "bag", "Swaine Adeney Brigg")
    assert e.price == 425.0 and e.condition_raw.startswith("vintage") and "Bridle" in e.description
    w = StoreFeedSource(CFG, db)._woo_listing({
        "id": 9, "name": "Ettinger Bridle Hide briefcase", "permalink": "https://shop.example/p/9",
        "description": "<p>Hand made in England</p>", "is_in_stock": True,
        "prices": {"price": "45000", "regular_price": "90000", "currency_code": "GBP", "currency_minor_unit": 2},
        "attributes": [{"name": "Size", "terms": [{"name": "One size"}]}], "images": [{"src": "https://x/y.jpg"}]},
        "shop.example", "GBP")
    assert w.price == 450.0 and w.original_price == 900.0 and w.currency == "GBP"
    sw = SiteSweepSource(CFG, db)
    sw.settings = {**sw.settings, "fetch_product_pages": False}
    l = sw._from_result({"url": "https://www.therealreal.com/products/men/shoes/x", "title": "John Lobb Philip II oxford",
                         "content": "Size 10 UK. $640.00 Excellent condition"}, "dress_shoes", "John Lobb")
    assert l.price == 640.0 and l.site == "therealreal.com"
    db.close()


def test_rotation_covers_everything(tmp_path):
    from dealfinder.db import DB
    from dealfinder.sources.site_sweep import SiteSweepSource
    db = DB(tmp_path / "r.db")
    s = SiteSweepSource(CFG, db)
    seen = set()
    n = len(CFG.search_pairs())
    for _ in range(-(-n // 30)):
        seen.update((b.name, c, q) for b, c, q in s.rotating_pairs(30))
    assert len(seen) == n
    db.close()


def test_shorts_are_not_trousers():
    from dealfinder.prefilter import is_shorts
    assert is_shorts("Alexander McQueen Logo Tape Short Black")
    assert is_shorts("Brioni Bermuda shorts") and is_shorts("Loro Piana swim trunks")
    assert not is_shorts("Charvet short sleeve shirt") and not is_shorts("Kiton black wool trousers")


def test_ebay_one_category_id_per_request(tmp_path, monkeypatch):
    """eBay's search accepts only one category ID per request (two give HTTP 400), so the bags
    category, which lists two, is searched once per ID."""
    from dealfinder.db import DB
    from dealfinder.sources.ebay import EbaySource
    db = DB(tmp_path / "t.db")
    e = EbaySource(CFG, db)
    sent = []
    e._get = lambda path, params=None: sent.append(dict(params)) or {"itemSummaries": []}
    monkeypatch.setattr(e.cfg, "search_pairs", lambda: [(type("B", (), {"name": "Orciani"})(), "bag", "leather bag")])
    list(e.search())
    ids = [p.get("category_ids") for p in sent]
    assert ids and all(i and "," not in i for i in ids)
    assert sorted(set(ids)) == sorted(str(CFG.category("bag")["ebay_category_ids"]).split(","))
    assert len(sent) == 2 * len(set(ids))   # newest and ending-soonest passes for each ID


def test_accuracy_rules_dec16(tmp_path):
    """Vintage lines are priced only against vintage, asking prices use the lower third, wide spreads are skipped."""
    from dealfinder.comps import is_old_line, value_listing
    from dealfinder.db import DB
    import json as _j
    db = DB(tmp_path / "a.db")
    now = "2026-12-16T10:00:00+00:00"

    def add(i, title, price, color="white", first=now, last=now):
        db.conn.execute(
            "INSERT INTO listings (key, source, url, title, price_usd, first_seen, last_seen, payload, status, category,"
            " brand, tier, condition_grade, color, item_type) VALUES (?,?,?,?,?,?,?,?, 'extracted', 'dress_shirt',"
            " 'Dior', 1, 'good', ?, 'dress_shirt')",
            (f"x:{i}", "x", "u", title, price, first, last, _j.dumps({}), color))
    for i in range(10):
        add(i, "Dior Homme white shirt", 300 + i * 10)          # current line, $300-390
    for i in range(10, 20):
        add(i, "Vintage Christian Dior Monsieur shirt", 30 + i)   # old licensed line, $40-49
    add(99, "Vintage Christian Dior Monsieur white shirt", 40)
    db.commit()
    assert is_old_line("VTG Christian Dior Monsieur") and not is_old_line("Dior Homme poplin shirt")
    row = db.conn.execute("SELECT * FROM listings WHERE key='x:99'").fetchone()
    v = value_listing(db, row, {"min_comps": 8})
    assert v.baseline < 50 and v.discount_pct < 20      # not "87% below" any more
    assert "lower third of" in v.basis and "vintage" in v.basis
    # a group whose prices are all over the place is not used
    for i in range(30, 40):
        add(i, "Dior Homme white shirt", 20 if i % 2 else 900, color="blue")
    add(98, "Dior Homme blue shirt", 100, color="blue")
    db.commit()
    row = db.conn.execute("SELECT * FROM listings WHERE key='x:98'").fetchone()
    v = value_listing(db, row, {"min_comps": 8})
    assert "blue" not in v.basis       # the same-colour group was too spread out; fell back to all colours


def test_asking_prices_scaled_to_sold_prices(tmp_path):
    """Dec 16 sold-price check: asking prices are scaled down to what things actually sell for."""
    from dealfinder.comps import is_deal, sold_factor, value_listing, Valuation
    from dealfinder.db import DB
    import json as _j
    rules = CFG.settings["deal_rules"]
    assert sold_factor(rules, "trousers", "excellent", False) == 0.15
    assert sold_factor(rules, "dress_shoes", "good", False) == 0.35
    assert sold_factor(rules, "belt", "new_with_tags", False) == 0.6
    assert sold_factor(rules, "dress_shirt", "new_with_tags", True) == 0.15
    db = DB(tmp_path / "s.db")
    now = "2026-12-16T10:00:00+00:00"
    for i in range(12):   # Zegna trousers asking $350-460
        db.conn.execute(
            "INSERT INTO listings (key, source, url, title, price_usd, first_seen, last_seen, payload, status, category,"
            " brand, tier, condition_grade, color, item_type) VALUES (?,?,?,?,?,?,?,?, 'extracted', 'trousers',"
            " 'Zegna', 1, 'excellent', 'black', 'trousers')",
            (f"z:{i}", "x", "u", "Zegna wool trousers", 350 + i * 10, now, now, _j.dumps({})))
    db.conn.execute(
        "INSERT INTO listings (key, source, url, title, price_usd, first_seen, last_seen, payload, status, category,"
        " brand, tier, condition_grade, color, item_type) VALUES ('z:99','x','u','Zegna trousers',125,?,?,'{}',"
        " 'extracted','trousers','Zegna',1,'excellent','black','trousers')", (now, now))
    db.commit()
    v = value_listing(db, db.conn.execute("SELECT * FROM listings WHERE key='z:99'").fetchone(), rules)
    assert 50 < v.baseline < 75             # about $61, not ~$400
    assert v.discount_pct < 0               # $125 is above what these sell for: not a deal
    assert "estimated sold price" in v.basis
    # shop markdowns keep their own, higher bar
    r = Valuation(retail=1000, retail_discount_pct=40)
    assert is_deal(r, 35, 50) == (False, "") and is_deal(r, 35)[0]


def test_gone_listings_are_scaled_like_asking_prices(tmp_path):
    """Dec 17: listings that vanished from search kept their asking price and made a $1,322 'sold price' for
    used Hermes loafers that really sell for about $350. They now count as asking prices and get scaled."""
    from dealfinder.comps import value_listing
    from dealfinder.db import DB
    rules = CFG.settings["deal_rules"]
    db = DB(tmp_path / "g.db")
    first, gone, now = "2026-12-01T10:00:00+00:00", "2026-12-05T10:00:00+00:00", "2026-12-17T10:00:00+00:00"
    ins = ("INSERT INTO listings (key, source, url, title, price_usd, first_seen, last_seen, payload, status, category,"
           " brand, tier, condition_grade, color, item_type) VALUES (?,?,?,?,?,?,?,'{}', 'extracted', 'dress_shoes',"
           " 'Hermes', 1, 'good', 'black', 'loafer')")
    for i in range(12):   # gone within days, asking $1,250-1,360
        db.conn.execute(ins, (f"h:{i}", "x", "u", "Hermes loafers", 1250 + i * 10, first, gone))
    db.conn.execute(ins, ("h:99", "x", "u", "Hermes H loafers", 357, now, now))
    db.commit()
    v = value_listing(db, db.conn.execute("SELECT * FROM listings WHERE key='h:99'").fetchone(), rules)
    assert 400 < v.baseline < 500 and v.discount_pct < 35     # about $460 at 35% of asking: not a deal
    assert "estimated sold price" in v.basis


def test_relisted_item_shows_once():
    from dealfinder.main import _one_each
    base = dict(brand="Bottega Veneta", category="belt", item_type="belt", condition="new_with_tags", size_note="90")
    ds = [dict(base, title="BOTTEGA VENETA Point Lock black belt", price=439.0),
          dict(base, title="Authentic BOTTEGA VENETA Point Lock black triangle belt", price=439.0),
          dict(base, title="BOTTEGA VENETA Point Lock black belt size 95", price=439.0, size_note="95")]
    out = _one_each(ds)
    assert len(out) == 2 and {d["size_note"] for d in out} == {"90", "95"}


def test_title_brand_wins_over_search_brand(tmp_path):
    """Dec 20: a Bally Scribe derby found by an 'Edward Green' search was read and priced as Edward Green."""
    from dealfinder.db import DB
    from dealfinder.main import fix_brands_from_titles
    m = CFG.matcher
    eg, bally = m.by_name["Edward Green"], m.by_name["Bally"]
    t = "rrp1100$ BALLY Scribe shoes derby mens UK10/US11 lace up lobb Authentic"
    assert m.brand_for(eg, t).name == "Bally"
    assert m.brand_for(bally, t).name == "Bally"
    assert m.brand_for(eg, "Edward Green Dover derby, like Alden").name == "Edward Green"   # AI's brand is in the title
    assert m.brand_for(eg, "Black derby shoes UK 10").name == "Edward Green"                # title names no brand
    db = DB(tmp_path / "b.db")
    db.conn.execute("INSERT INTO listings (key, source, url, title, price_usd, first_seen, last_seen, payload, status,"
                    " category, brand, tier, model_line) VALUES ('k','x','u',?,323,'t','t','{}','extracted','dress_shoes',"
                    " 'Edward Green', 1, 'Dover')", (t,))
    db.commit()
    assert fix_brands_from_titles(CFG, db) == 1
    row = db.conn.execute("SELECT brand, tier, model_line FROM listings").fetchone()
    assert row["brand"] == "Bally" and row["tier"] == bally.tier and row["model_line"] is None
    assert fix_brands_from_titles(CFG, db) == 0
