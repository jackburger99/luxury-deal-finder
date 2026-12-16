"""Like / dislike learning (offline: a fake IMAP server stands in for Gmail)."""
from email.message import EmailMessage

from dealfinder.config import load_config
from dealfinder.db import DB
from dealfinder.prefilter import prefilter
from dealfinder.report import render_email
from dealfinder.taste import Taste, features, ref_for


def deal(i, brand="Brioni", title="navy wool suit", **kw):
    return {"key": f"ebay:{i}", "brand": brand, "title": title, "category": "suit", "category_label": "Full suit",
            "item_type": "suit", "color": "navy", "condition": "excellent", "site": "eBay", "price": 400,
            "url": "https://example.com", "discount_pct": 60, **kw}


class FakeImap:
    def __init__(self, mails):
        self.mails, self.stored = mails, []

    def login(self, u, p): pass
    def select(self, box): return "OK", [b"1"]
    def logout(self): pass

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            return "OK", [b" ".join(str(i).encode() for i in range(1, len(self.mails) + 1))]
        if cmd == "FETCH":
            m = self.mails[int(args[0]) - 1]
            return "OK", [(b"hdr", bytes(m))]
        if cmd == "STORE":
            self.stored.append(args[0])
            return "OK", []


def mail(n, subject, sender="me@example.com"):
    m = EmailMessage()
    m["Subject"], m["From"], m["Message-ID"] = subject, sender, f"<m{n}@x>"
    m["Date"] = "Tue, 15 Dec 2026 12:00:00 +0000"
    return m


def test_votes_read_learn_and_rank(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_TO", "me@example.com")
    db = DB(tmp_path / "d.db")
    t = Taste(db, {"min_votes": 4, "min_each": 2})
    liked = [deal(i, brand="Brioni", title="navy wool suit") for i in range(3)]
    passed = [deal(10 + i, brand="Zegna", title="brown tweed suit", color="brown") for i in range(3)]
    t.remember(liked + passed)
    mails = [mail(i, f"Dealvote like {ref_for(d['key'])}") for i, d in enumerate(liked)]
    mails += [mail(10 + i, f"Re: Dealvote pass {ref_for(d['key'])}".replace("Re: ", "")) for i, d in enumerate(passed)]
    mails.append(mail(99, f"Dealvote like {ref_for(liked[0]['key'])}", sender="stranger@example.com"))
    imap = FakeImap(mails)
    st = t.read_votes_from_gmail("me@example.com", "pw", imap_factory=lambda: imap)
    assert st["new"] == 6 and st["ignored"] == 1 and (st["likes"], st["passes"]) == (3, 3)
    again = t.read_votes_from_gmail("me@example.com", "pw", imap_factory=lambda: FakeImap(mails))
    assert again["new"] == 0                     # each vote counts once
    new = [deal(50, brand="Zegna", title="brown tweed suit", color="brown"),
           deal(51, brand="Brioni", title="navy wool suit"), passed[0]]
    shown, info = t.apply(new)
    assert info["ready"] and info["passed_before"] == 1
    assert shown[0]["key"] == "ebay:51"          # looks like a liked deal: first
    assert shown[-1]["key"] == "ebay:50" and info["hidden"] == 0   # looks like a pass: kept, but last


def test_not_ready_keeps_order_and_email_has_buttons(tmp_path):
    db = DB(tmp_path / "d.db")
    t = Taste(db)
    ds = [deal(1), deal(2)]
    shown, info = t.apply(ds)
    assert shown == ds and not info["ready"]
    _, body = render_email(shown, None, {}, vote_to="me@example.com", taste=info)
    assert body.count("Dealvote%20like%20") == 2 and "Dealvote%20pass%20" in body and "20 taps" in body
    _, plain = render_email(shown, None, {})
    assert "Dealvote" not in plain
    assert features(deal(3))[0] == "brand:brioni"


def test_paused_category_is_not_searched_or_read():
    cfg = load_config()
    assert cfg.paused("bag")
    assert all(cat != "bag" for _, cat, _ in cfg.search_pairs())


def test_reason_is_read_and_weighs_named_features(tmp_path, monkeypatch):
    from email.message import EmailMessage
    from dealfinder.taste import reason_of, weighted_features
    m = EmailMessage()
    m.set_content("Why? (optional, type it here): too brown\nand too shiny\n\nAbout: Zegna: brown suit\n\nSent from my iPhone")
    assert reason_of(m) == "too brown and too shiny"
    w = weighted_features(["color:brown", "brand:zegna", "word:suit"], "too brown and too shiny")
    assert w["color:brown"] == 3 and w["brand:zegna"] == 1 and w["word:shiny"] == 1


def test_email_grouped_by_type(tmp_path):
    ds = [deal(1), {**deal(2), "category": "belt", "category_label": "Black leather belt"}, deal(3)]
    _, body = render_email(ds, None, {})
    assert body.index("Full suit (2)") < body.index("Black leather belt (1)") and "By type:" in body
