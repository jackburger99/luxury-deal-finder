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
