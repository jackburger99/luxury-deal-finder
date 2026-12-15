"""Gemini reader, robots.txt matching and the direct marketplace reader (all offline)."""
import json

from dealfinder.config import load_config
from dealfinder.db import DB
from dealfinder.models import Listing
from dealfinder.robots import Robots

CFG = load_config()


# ---------------------------------------------------------------- robots.txt
def test_robots_wildcards_and_longest_match():
    r = Robots("""User-agent: Googlebot
Disallow: /

User-Agent: *
Disallow: /search
Disallow: /listings/*/edit
Disallow: *brands=*
Disallow: /flash_sales/*?*page=
Allow: /flash_sales/*?*page=1
Disallow: /tr$
""")
    ua = "LuxuryDealFinder/1.0"
    ok = lambda p: r.can_fetch(ua, "https://x.com" + p)
    assert not ok("/search?q=gucci")
    assert ok("/designers/edward-green")
    assert ok("/listings/123-edward-green")
    assert not ok("/listings/123/edit")
    assert not ok("/category/mens/?brands=12")
    assert not ok("/flash_sales/x?page=2") and ok("/flash_sales/x?page=1")
    assert not ok("/tr") and ok("/tracks")


def test_real_site_rules():
    grailed = Robots("User-Agent: *\nDisallow: /search\nDisallow: /users/*\nDisallow: /listings/*/similar\n")
    assert not grailed.can_fetch("LuxuryDealFinder/1.0", "https://www.grailed.com/search?query=x")
    assert grailed.can_fetch("LuxuryDealFinder/1.0", "https://www.grailed.com/designers/brioni")
    vinted = Robots("User-agent: *\nDisallow: /member/\nAllow: /member/5\nAllow: /\n")
    assert vinted.can_fetch("LuxuryDealFinder/1.0", "https://www.vinted.com/catalog?search_text=brioni+suit")
    assert not vinted.can_fetch("LuxuryDealFinder/1.0", "https://www.vinted.com/member/7")


# ---------------------------------------------------------------- Gemini
class FakeResp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, json.dumps(body)

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, responses):
        self.responses, self.bodies, self.urls = list(responses), [], []

    def post(self, url, json=None, timeout=None, headers=None):
        self.urls.append(url)
        self.bodies.append(json)
        return self.responses.pop(0)


def answer(results):
    return FakeResp(200, {"candidates": [{"finishReason": "STOP",
                                          "content": {"parts": [{"text": json.dumps({"results": results})}]}}]})


def rec(i, **kw):
    base = {"id": str(i), "is_relevant": True, "category": "belt", "brand": "Hermès", "condition_grade": "excellent",
            "primary_color": "black", "handmade_or_bespoke": False, "sizes": {"belt_cm": 95}, "flaws": [],
            "red_flags": [], "summary": "belt"}
    return {**base, **kw}


def items(n):
    return [(f"t:{i}", Listing(source="t", source_id=str(i), url="u", title=f"Hermes belt {i}", price=300))
            for i in range(n)]


def make(responses, **kw):
    from dealfinder.gemini import GeminiExtractor
    s = FakeSession(responses)
    ex = GeminiExtractor(["m1", "m2"], api_key="k", session=s, sleep=lambda x: None, min_interval=0, **kw)
    return ex, s


def test_gemini_batch_maps_ids_and_schema():
    ex, s = make([answer([rec(1), rec(2, brand="Brioni"), rec(3)])])
    out = ex.extract_batch(items(3))
    assert [r.key for r in out] == ["t:0", "t:1", "t:2"]
    assert out[1].data["brand"] == "Brioni" and all(r.error is None for r in out)
    body = s.bodies[0]
    gen = body["generationConfig"]
    assert gen["responseMimeType"] == "application/json"
    schema = json.dumps(gen["responseJsonSchema"])
    assert '"null"' in schema and '["number", "null"]' not in schema  # nullable fields converted to anyOf
    assert body["contents"][0]["parts"][0]["text"].count("=== Listing id=") == 3


def test_gemini_missing_item_stays_unread():
    ex, _ = make([answer([rec(1)])])
    out = ex.extract_batch(items(2))
    assert out[0].data and out[1].data is None and out[1].error == "missing from AI answer"


def test_gemini_daily_quota_switches_model_then_stops():
    daily = FakeResp(429, {"error": {"code": 429, "message": "quota", "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
         "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]}})
    ex, s = make([daily, answer([rec(1)]), daily])
    assert ex.extract_batch(items(1))[0].data
    assert s.urls[0].endswith("/m1:generateContent") and s.urls[1].endswith("/m2:generateContent")
    out = ex.extract_batch(items(1))
    assert out[0].data is None and ex.exhausted


def test_gemini_model_comes_back_after_the_pacific_midnight_reset():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from dealfinder.gemini import GeminiExtractor, next_quota_reset
    pt = ZoneInfo("America/Los_Angeles")
    before = datetime(2026, 12, 14, 23, 30, tzinfo=pt).timestamp()   # 2:30 AM in New York
    assert next_quota_reset(before) == datetime(2026, 12, 15, 0, 1, tzinfo=pt).timestamp()
    daily = FakeResp(429, {"error": {"code": 429, "message": "quota", "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
         "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]}})
    now = [before]
    s = FakeSession([daily, answer([rec(1)])])
    ex = GeminiExtractor(["m1"], api_key="k", session=s, sleep=lambda x: None, min_interval=0,
                         clock=lambda: now[0])
    assert ex.extract_batch(items(1))[0].data is None and ex.exhausted     # yesterday's quota is gone
    now[0] = before + 40 * 60                                               # 3:10 AM in New York
    assert not ex.exhausted and ex.extract_batch(items(1))[0].data          # the new day's quota is used


def test_gemini_per_minute_limit_waits_and_retries():
    waits = []
    from dealfinder.gemini import GeminiExtractor
    rpm = FakeResp(429, {"error": {"code": 429, "message": "rate", "details": [
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "21s"}]}})
    s = FakeSession([rpm, answer([rec(1)])])
    ex = GeminiExtractor(["m1"], api_key="k", session=s, sleep=waits.append, min_interval=0)
    assert ex.extract_batch(items(1))[0].data and 22.0 in waits


def test_gemini_daily_cap_setting():
    ex, s = make([answer([rec(1)])] * 3, max_requests_per_model=1)
    ex.extract_batch(items(1))
    ex.extract_batch(items(1))
    assert s.urls[1].endswith("/m2:generateContent")
    assert ex.exhausted


def test_gemini_blocked_batch_reads_one_by_one():
    blocked = FakeResp(200, {"promptFeedback": {"blockReason": "OTHER"}})
    ex, _ = make([blocked, answer([rec(1)]), blocked])
    out = ex.extract_batch(items(2))
    assert out[0].data and out[1].error == "model declined"


def test_gemini_schema_rejection_falls_back_to_prompt():
    bad = FakeResp(400, {"error": {"code": 400, "message": "Invalid JSON payload: responseJsonSchema"}})
    ex, s = make([bad, answer([rec(1)])])
    assert ex.extract_batch(items(1))[0].data
    assert "responseJsonSchema" not in s.bodies[1]["generationConfig"]
    assert "JSON Schema" in s.bodies[1]["systemInstruction"]["parts"][0]["text"]


# ---------------------------------------------------------------- marketplaces
SEARCH_PAGE = """<html><a href="/listings/111-edward-green-chelsea">x</a>
<script id="__NEXT_DATA__">{"items":[{"url":"\\/listings\\/222-brioni-suit"},{"url":"/listings/111-x"}]}</script>
<a href="/listings/333-hermes-belt/similar">similar</a></html>"""

LISTING_PAGE = """<html><head><meta property="og:image" content="https://img/1.jpg">
<script type="application/ld+json">{"@context":"https://schema.org","@type":"Product","name":"Edward Green Chelsea",
"brand":{"@type":"Brand","name":"Edward Green"},"description":"UK 10E, worn twice, excellent.",
"offers":{"@type":"Offer","price":"395.00","priceCurrency":"USD","availability":"https://schema.org/InStock",
"itemCondition":"https://schema.org/UsedCondition"}}</script></head><body><nav>menu</nav><p>Pit to pit 22</p></body></html>"""

OG_ONLY = """<html><head><meta property="og:title" content="Brioni navy suit 54R">
<meta property="product:price:amount" content="1,250.00"><meta property="product:price:currency" content="EUR">
<meta property="og:description" content="IT 54, trousers 46"></head><body>Sold out</body></html>"""


def test_listing_link_finder_reads_embedded_json():
    from dealfinder.sources.marketplaces import find_listing_links
    links = find_listing_links(SEARCH_PAGE, "https://www.grailed.com/designers/x", r"/listings/(?P<id>\d+)(?:-[\w-]+)?")
    ids = [i for _, i in links]
    assert ids == ["111", "222", "333"]
    assert links[0][0] == "https://www.grailed.com/listings/111-edward-green-chelsea"


def test_parse_listing_jsonld_and_og():
    from dealfinder.sources.marketplaces import parse_listing
    l = parse_listing(LISTING_PAGE, "https://g/1", "grailed", "1")
    assert (l.title, l.price, l.currency, l.brand_raw, l.condition_raw) == (
        "Edward Green Chelsea", 395.0, "USD", "Edward Green", "UsedCondition")
    assert "Pit to pit 22" in l.description and "menu" not in l.description and l.image_url == "https://img/1.jpg"
    o = parse_listing(OG_ONLY, "https://v/2", "vestiaire", "2")
    assert (o.price, o.currency, o.title) == (1250.0, "EUR", "Brioni navy suit 54R")
    assert parse_listing("<html>nothing</html>", "u", "s", "3") is None


def test_url_templates_and_patterns():
    from dealfinder.sources.marketplaces import brand_slug, brand_us, fill, find_listing_links
    assert brand_slug("Gaziano & Girling") == "gaziano-girling"
    assert brand_slug("Hermès") == "hermes"
    assert brand_us("Edward Green") == "Edward_Green"
    assert fill("https://x/search?q={query}", "Edward Green", "black dress shoes") == \
        "https://x/search?q=Edward+Green+black+dress+shoes"
    sites = CFG.marketplaces["sites"]
    samples = {
        "poshmark": ('<a href="/listing/Edward-Green-Oxford-UK-10-65a1b2c3d4e5f60718293a4b">', "65a1b2c3d4e5f60718293a4b"),
        "mercari": ('<a href="/us/item/m12345678901/">', "m12345678901"),
        "vinted": ('<a href="https://www.vinted.com/items/4567890123-brioni-suit">', "4567890123"),
        "therealreal": ('<a href="/products/men/shoes/oxfords/edward-green-leather-oxfords-ab12c">', "ab12c"),
        "vestiaire": ('<a href="/men-shoes/lace-ups/edward-green/black-leather-edward-green-lace-ups-41234567.shtml">', "41234567"),
        "thredup": ('<a href="/product/men-cotton-charvet-white-dress-shirt/162345678">', "162345678"),
    }
    for site, (page, want) in samples.items():
        got = find_listing_links(page, "https://example.com/", sites[site]["listing_pattern"])
        assert got and got[0][1] == want, site


def test_marketplace_source_end_to_end(tmp_path, monkeypatch):
    from dealfinder.sources import marketplaces as mk
    db = DB(tmp_path / "m.db")
    cfg = load_config()
    cfg.marketplaces = {"defaults": {"delay_seconds": 0, "max_list_pages": 2, "max_listing_pages": 5, "render": "never"},
                        "sites": {"grailed": {"enabled": True, "list_by": "brand",
                                              "list_url": "https://www.grailed.com/designers/{brand_slug}",
                                              "listing_pattern": r"/listings/(?P<id>\d+)(?:-[\w-]+)?"},
                                  "blocked": {"enabled": True, "list_by": "pair",
                                              "list_url": "https://blocked.example/s?q={query}",
                                              "listing_pattern": r"/i/(?P<id>\d+)"}}}
    fetched = []

    def fake_get(self, url, render=False):
        fetched.append(url)
        if "blocked.example" in url:
            return mk.Page(403, "", "HTTP 403")
        if "/designers/" in url:
            return mk.Page(200, SEARCH_PAGE)
        return mk.Page(200, LISTING_PAGE)

    monkeypatch.setattr(mk.Fetcher, "get", fake_get)
    monkeypatch.setattr(mk, "allowed_by_robots", lambda u: "/similar" not in u)
    src = mk.MarketplaceSource(cfg, db)
    got = list(src.search())
    assert {l.source_id for l in got} == {"111", "222", "333"}
    assert src.site_stats["blocked"]["status"].startswith("blocked")
    assert sum("blocked.example" in u for u in fetched) == 1  # stops after the first block
    # second day: already-known listings are not opened again, and the brand rotation moves on
    for l in got:
        db.upsert_listing(l, l.price)
    db.commit()
    fetched.clear()
    list(mk.MarketplaceSource(cfg, db).search())
    assert not any("/listings/111" in u for u in fetched)
    first_day = cfg.search_pairs()[0][0].name
    assert not any(mk.brand_slug(first_day) + "" == u.rsplit("/", 1)[-1] for u in fetched if "/designers/" in u)
    db.close()
