from dealfinder.config import load_config
from dealfinder.sources.public_surplus import PublicSurplusSource, parse_cards

CARD = ('<div class="auction-item" id="4141340catGrid"> <div class="auction-item-img"> <a href="/sms/auction/view?auc=4141340" >'
        ' <img class="lazy-img-loading" loading="lazy" src="https://d37qv0n5b4mbzm.cloudfront.net/x/4141340/1" alt="Picture" />'
        ' </a> <span class="auction-item-state"> NE </span> </div> <div class="auction-item-body px-0"> <h6> <a href="/sms/auction/view?auc=4141340"'
        ' title="#4141340 - HERMES LEATHER BELT" > #4141340 - HERMES LEATHER BELT </a> </h6> Price: <b id="val_4141340catGrid"> $1,201.75 </b>'
        ' <script> updateTimeLeftSpan(timeLeftInfoMap, 4141340, "4141340catGrid", 1797201346661, 1797296400000, 1796771982835, 0); </script></div>')


def test_cards_parse_and_brand_filter():
    cards = parse_cards(CARD + CARD.replace("4141340", "4141361").replace("HERMES LEATHER BELT", "ADIDAS CLEATS"))
    assert [c["id"] for c in cards] == ["4141340", "4141361"]
    c = cards[0]
    assert c["price"] == 1201.75 and c["state"] == "NE" and c["end"].startswith("2026-12-15T01") and c["image"]
    src = PublicSurplusSource(load_config(), None)
    l = src._listing(c, "Clothing")
    assert l and l.is_auction and l.needs_detail and "auc=4141340" in l.url
    assert src._listing(cards[1], "Clothing") is None
