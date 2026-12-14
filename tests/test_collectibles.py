import json

from dealfinder.collectibles import Collectibles, CollectiblesAI, excluded, guess_category, load_conf, parse_json
from dealfinder.db import DB
from dealfinder.report import render_email, render_html


class Resp:
    def __init__(self, status, data):
        self.status_code, self._d, self.text = status, data, json.dumps(data)

    def json(self):
        return self._d


def gemini(obj, meta=None):
    cand = {"content": {"parts": [{"text": json.dumps(obj)}]}}
    if meta:
        cand["groundingMetadata"] = meta
    return Resp(200, {"candidates": [cand]})


class FakeSession:
    def __init__(self, answers):
        self.answers, self.bodies, self.urls = list(answers), [], []

    def post(self, url, json=None, timeout=None, headers=None):
        self.urls.append(url)
        self.bodies.append(json)
        return self.answers.pop(0)


class FakeEbay:
    blocked = False
    max_calls = 4500

    def __init__(self):
        self.calls = []

    def _get(self, path, params=None):
        self.calls.append((path, params))
        if path.endswith("/item_summary/search") and params.get("q") == "unknown old coin":
            return {"itemSummaries": [
                {"itemId": "v1|111|0", "title": "old coin found in grandpa's drawer", "price": {"value": "40", "currency": "USD"},
                 "itemWebUrl": "https://www.ebay.com/itm/111", "image": {"imageUrl": "https://i.ebayimg.com/x/s-l1600.jpg"},
                 "buyingOptions": ["FIXED_PRICE"]},
                {"itemId": "v1|222|0", "title": "Replica Roman gold aureus", "price": {"value": "20", "currency": "USD"},
                 "itemWebUrl": "https://www.ebay.com/itm/222", "buyingOptions": ["FIXED_PRICE"]}]}
        if path.endswith("/item_summary/search") and params.get("q") == "1799 draped bust dollar":
            return {"itemSummaries": [{"itemId": f"v1|9{i}|0", "price": {"value": str(900 + i * 50)}} for i in range(5)]}
        if path.startswith("/buy/browse/v1/item/"):
            return {"description": "<p>Found it in a drawer, no idea what it is.</p>",
                    "image": {"imageUrl": "https://i.ebayimg.com/a/s-l1600.jpg"}}
        return {"itemSummaries": []}


def conf():
    c = load_conf()
    c["ai"]["min_seconds_between_requests"] = 0
    c["ai"]["gemma_seconds_between_requests"] = 0
    c["ai"]["google_search"] = True
    return c


def test_excluded_and_category():
    c = load_conf()
    assert excluded("Replica Roman gold aureus", c["exclude_terms"]) == "replica"
    assert excluded("Hebrew manuscript, museum deaccession", c["exclude_terms"]) == "museum deaccession"
    assert excluded("Old silver kiddush cup", c["exclude_terms"]) is None
    assert guess_category("ANTIQUE SILVER KIDDUSH CUP", c) == "judaica"
    assert guess_category("Box of 40 old coins", c) == "coins"
    assert guess_category("Office chair", c) is None


def test_parse_json_with_text_around_it():
    assert parse_json('Here you go:\n```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json("nothing") is None


def test_photo_check_then_research_finds_an_underpriced_coin(tmp_path, monkeypatch):
    monkeypatch.setattr("dealfinder.collectibles.SESSION.get",
                        lambda url, timeout=None: type("R", (), {"status_code": 200, "content": b"jpg",
                                                                 "headers": {"content-type": "image/jpeg"}})())
    triage = {"results": [{"id": "1", "category": "coins", "identified_as": "1799 Draped Bust silver dollar",
                           "value_low_usd": 800, "value_high_usd": 1400, "research": True, "why": "seller unaware",
                           "replica_suspect": False, "legal_concern": None}]}
    research = {"identified_as": "1799 Draped Bust dollar, VF", "comparables": [
        {"venue": "Heritage", "date": "2026-10", "price_usd": 1100, "note": "VF20"}], "value_low_usd": 850,
        "value_high_usd": 1300, "verdict": "good_deal", "confidence": "medium", "authenticity": "uncertain",
        "caveat": "Weigh it (26.96 g) and check the edge lettering.", "legal_concern": None,
        "search_query": "1799 draped bust dollar"}
    meta = {"webSearchQueries": ["1799 draped bust dollar sold"],
            "groundingChunks": [{"web": {"uri": "https://example.org/r", "title": "ha.com"}}],
            "searchEntryPoint": {"renderedContent": "<div>chip</div>"}}
    sess = FakeSession([gemini(triage), gemini(research, meta)])
    db = DB(str(tmp_path / "d.db"))
    c = conf()
    c["categories"] = {"coins": {**c["categories"]["coins"], "queries": ["unknown old coin"]}}
    ai = CollectiblesAI(c, api_key="k", session=sess, sleep=lambda s: None)
    coll = Collectibles(db, c, ai)
    stats = coll.run(FakeEbay(), None)
    assert stats["found"] == 2 and stats["skipped_words"] == 1 and stats["photo_checked"] == 1
    assert stats["researched"] == 1 and stats["bargains"] == 1 and stats["google_searches"] == 1
    assert any("inline_data" in p for p in sess.bodies[0]["contents"][0]["parts"])     # the photo was shown
    assert sess.bodies[1]["tools"] == [{"google_search": {}}]                          # sold prices searched
    finds = coll.for_report()
    assert len(finds) == 1 and finds[0]["verdict"] == "bargain" and finds[0]["ebay_asking"]["count"] == 5
    subject, body = render_email([], None, {"collectibles": stats}, finds)
    assert "1 collectible find" in subject and "1799 Draped Bust" in body and "Heritage" in body
    assert "chip" in render_html([], [], {}, "t", finds)
    coll.mark_alerted([f["key"] for f in finds])
    # next run: nothing is looked at twice
    sess2 = FakeSession([])
    coll2 = Collectibles(db, c, CollectiblesAI(c, api_key="k", session=sess2, sleep=lambda s: None))
    s2 = coll2.run(FakeEbay(), None)
    assert s2["new"] == 0 and sess2.bodies == [] and coll2.for_report()[0]["alerted_at"]


def test_judge_rules(tmp_path):
    coll = Collectibles(DB(str(tmp_path / "d.db")), conf())
    good = {"verdict": "good_deal", "confidence": "medium", "value_low_usd": 500, "value_high_usd": 900,
            "looked_up_online": True}
    assert coll.judge(good, 100, "ebay") == "bargain"
    assert coll.judge({**good, "confidence": "low"}, 100, "ebay") == "worth a look"
    assert coll.judge({**good, "legal_concern": "library stamp"}, 100, "ebay").startswith("skipped")
    assert coll.judge({**good, "authenticity": "likely_fake"}, 100, "ebay") == "likely fake"
    assert coll.judge(good, 500, "ebay") == "good_deal"
    assert coll.judge({**good, "looked_up_online": False}, 100, "ebay") == "worth a look"   # not enough margin for our own rule


def test_missing_model_moves_to_next_and_quota_stops(tmp_path):
    c = conf()
    sess = FakeSession([Resp(404, {"error": {"message": "model not found"}}), gemini({"results": []}),
                        Resp(429, {"error": {"message": "Quota exceeded per day"}})])
    ai = CollectiblesAI(c, api_key="k", session=sess, sleep=lambda s: None)
    ai.models = ["a", "b"]
    assert ai.ask([{"text": "x"}])[0] == {"results": []}
    assert "/a:" in sess.urls[0] and "/b:" in sess.urls[1]
    import pytest
    from dealfinder.collectibles import OutOfQuota
    with pytest.raises(OutOfQuota):
        ai.ask([{"text": "x"}])


def test_search_refused_goes_on_without_it():
    c = conf()
    refused = Resp(429, {"error": {"message": "Quota exceeded for metric search_grounding, limit: 0"}})
    sess = FakeSession([refused, gemini({"identified_as": "y"}), refused, gemini({"identified_as": "x"})])
    ai = CollectiblesAI(c, api_key="k", session=sess, sleep=lambda s: None)
    ai.models = ["a", "b"]
    assert ai.ask([{"text": "x"}], grounded=True)[0] == {"identified_as": "y"}     # search on model b instead
    assert "/b:" in sess.urls[1] and sess.bodies[1]["tools"]
    obj, meta = ai.ask([{"text": "x"}], grounded=True)
    assert obj == {"identified_as": "x"} and ai.search is False and "tools" not in sess.bodies[3]
