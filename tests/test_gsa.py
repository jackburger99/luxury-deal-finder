from dealfinder.config import load_config
from dealfinder.sources.gsa_auctions import GsaAuctionsSource


class _DB:
    def rotation_offset(self, name): return 0


def test_gsa_lot_becomes_auction_listing_with_pickup():
    src = GsaAuctionsSource(load_config(), _DB())
    lot = {"ItemName": "Hermes leather belt", "LotDescript": "Brown leather belt, size 90", "HighBidAmount": "",
           "Reserve": "25.00", "AucIncrement": "5", "AucEndDt": "12/20/2026 14:00:00", "LocationCity": "DENVER",
           "LocationST": "CO", "ItemDescURL": "https://gsaauctions.gov/auctions/preview/1", "SaleNo": "9", "LotNo": "1",
           "Instruction1": "Buyer must pick up. No shipping."}
    l = src._listing(lot)
    assert l.is_auction and l.price == 25.0 and l.end_time.startswith("2026-12-20T14")
    assert "pickup only" in l.site and "Denver, CO" in l.site
    assert src._listing({**lot, "ItemName": "Office chairs", "LotDescript": "12 chairs"}) is None


def test_gsa_reads_lower_camel_fields_from_the_live_api():
    src = GsaAuctionsSource(load_config(), _DB())
    lot = {"itemName": "Hermes leather belt", "lotInfo": "Black leather belt, size 95", "highBidAmount": 410,
           "reserve": 0, "aucIncrement": 10, "aucEndDt": "2026-12-15", "locationCity": "FORT WORTH", "locationST": "TX",
           "itemDescURL": "https://www.gsaauctions.gov/auctions/preview/2", "saleNo": "71", "lotNo": "3",
           "instruction": "Shipping available.", "imageURL": "https://www.gsaauctions.gov/img/2.jpg"}
    l = src._listing(lot)
    assert l and l.price == 410.0 and l.end_time.startswith("2026-12-15")
    assert "Fort Worth, TX" in l.site and l.source_id == "71-3" and l.image_url
