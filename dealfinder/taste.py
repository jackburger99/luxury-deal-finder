"""Learning what Jack likes from 👍 / 👎 taps in the daily email.

How it works, with no server and no new accounts:
  * Each deal in the email has two links. A link opens a short email to his own address whose subject is
    "Dealvote like <ref>" or "Dealvote pass <ref>". He presses Send.
  * At the start of the next run the program reads only those emails (Gmail search "subject:Dealvote", sent
    from his own address), over IMAP with the same Gmail app password that already sends the report, records
    each vote once and moves the vote email out of the inbox (it stays in All Mail).
  * Every emailed deal is saved with a few plain features (brand, item type, color, condition, site, price
    band and title words). Once there are enough votes, each new deal gets a score from how often those
    features came up in liked versus passed deals. The email then lists the best matches first and leaves out
    deals that look like ones he passed on. A deal he passed on is never emailed again.
Logs show counts only, never addresses or titles (the Actions logs are public)."""
from __future__ import annotations

import email
import hashlib
import imaplib
import json
import logging
import math
import os
import re
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from typing import Any, Optional
from urllib.parse import quote

from .textnorm import normalize

log = logging.getLogger(__name__)

SUBJECT_WORD = "Dealvote"
VOTES = {"like": 1, "pass": -1}

SCHEMA = """
CREATE TABLE IF NOT EXISTS deal_refs (
    ref TEXT PRIMARY KEY,
    key TEXT NOT NULL,
    title TEXT,
    features TEXT NOT NULL,
    shown_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS taste_votes (
    msg_id TEXT PRIMARY KEY,
    ref TEXT NOT NULL,
    vote INTEGER NOT NULL,
    voted_at TEXT NOT NULL
);
"""

STOP = set("""a an and the for with of in on to by from new used mens men man s size sz us eu uk it
vintage authentic genuine made italy rare nwt nwot nib euc vguc great good excellent condition""".split())


def ref_for(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]


def features(d: dict) -> list[str]:
    """Plain features of a deal; the same deal always gives the same list."""
    out = []
    for name in ("brand", "category", "item_type", "color", "condition", "site"):
        v = (d.get(name) or "").strip().lower()
        if v and v not in ("unknown", "n/a"):
            out.append(f"{name}:{v}")
    price = d.get("price")
    if price:
        band = next((b for b in (100, 250, 500, 1000, 2500) if price < b), 5000)
        out.append(f"price:<{band}")
    words, seen = [], set()
    for w in normalize(d.get("title") or "").split():
        if len(w) < 3 or w.isdigit() or w in STOP or any(ch.isdigit() for ch in w) or w in seen:
            continue
        seen.add(w)
        words.append(f"word:{w}")
    brand = normalize(d.get("brand") or "").split()
    out.extend(f for f in words if f[5:] not in brand)    # the brand is already a feature
    return out[:40]


class Taste:
    def __init__(self, db, settings: Optional[dict] = None):
        self.db = db
        self.conf = {"enabled": True, "min_votes": 20, "min_each": 5, "hide_below": -1.5, "lookback_days": 120,
                     **(settings or {})}
        db.conn.executescript(SCHEMA)
        self._model: Optional[dict] = None

    # ------------------------------------------------------------ votes
    def counts(self) -> tuple[int, int]:
        v = list(self._latest_votes().values())
        return v.count(1), v.count(-1)

    def add_vote(self, msg_id: str, ref: str, vote: int, voted_at: str) -> bool:
        if not self.db.conn.execute("SELECT 1 FROM deal_refs WHERE ref=?", (ref,)).fetchone():
            return False
        cur = self.db.conn.execute("INSERT OR IGNORE INTO taste_votes VALUES (?,?,?,?)", (msg_id, ref, vote, voted_at))
        self._model = None
        return cur.rowcount > 0

    def read_votes_from_gmail(self, user: Optional[str] = None, password: Optional[str] = None,
                              imap_factory=None) -> dict:
        """Reads new vote emails from the user's own Gmail. Never raises: a failure only skips today's votes."""
        user = user or os.environ.get("SMTP_USER")
        password = password or os.environ.get("SMTP_PASSWORD")
        if not (user and password):
            return {"status": "skipped: no Gmail login"}
        own = {a.strip().lower() for a in [user, *(os.environ.get("ALERT_TO") or "").split(",")] if a.strip()}
        stats = {"status": "ok", "found": 0, "new": 0, "ignored": 0}
        try:
            m = (imap_factory or (lambda: imaplib.IMAP4_SSL("imap.gmail.com", 993)))()
            m.login(user, password)
            m.select('"[Gmail]/All Mail"')
            days = int(self.conf.get("lookback_days", 120))
            typ, data = m.uid("SEARCH", "X-GM-RAW", f'"subject:{SUBJECT_WORD} newer_than:{days}d"')
            uids = (data[0] or b"").split() if typ == "OK" else []
            for uid in uids:
                typ, msg = m.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM MESSAGE-ID DATE)])")
                if typ != "OK" or not msg or not isinstance(msg[0], tuple):
                    continue
                stats["found"] += 1
                h = email.message_from_bytes(msg[0][1])
                sender = parseaddr(h.get("From", ""))[1].lower()
                hit = re.match(rf"\s*{SUBJECT_WORD}\s+(like|pass)\s+([0-9a-f]{{10}})\b", str(h.get("Subject", "")), re.I)
                if sender not in own or not hit:
                    stats["ignored"] += 1
                    continue
                msg_id = (h.get("Message-ID") or f"uid-{uid.decode()}").strip()
                try:
                    when = email.utils.parsedate_to_datetime(h.get("Date")).astimezone(timezone.utc).isoformat()
                except (TypeError, ValueError):
                    when = datetime.now(timezone.utc).isoformat()
                if self.add_vote(msg_id, hit.group(2).lower(), VOTES[hit.group(1).lower()], when):
                    stats["new"] += 1
                m.uid("STORE", uid, "-X-GM-LABELS", "(\\Inbox)")     # out of the inbox; still in All Mail
            m.logout()
        except Exception as e:      # the deal search must never fail because of this
            stats["status"] = f"error: {type(e).__name__}"
        self.db.commit()
        stats["likes"], stats["passes"] = self.counts()
        return stats

    # ------------------------------------------------------------ learning
    def remember(self, deals: list[dict]) -> None:
        """Saves what each emailed deal looked like, so a vote still counts after the listing is pruned."""
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        for d in deals:
            self.db.conn.execute("INSERT OR IGNORE INTO deal_refs VALUES (?,?,?,?,?)",
                                 (ref_for(d["key"]), d["key"], (d.get("title") or "")[:200],
                                  json.dumps(features(d)), now))
        self.db.commit()

    def _latest_votes(self) -> dict[str, int]:
        rows = self.db.conn.execute("SELECT ref, vote, voted_at FROM taste_votes ORDER BY voted_at").fetchall()
        return {r["ref"]: r["vote"] for r in rows}      # the latest tap on a deal wins

    def model(self) -> dict:
        if self._model is not None:
            return self._model
        votes = self._latest_votes()
        likes, passes, n_like, n_pass = {}, {}, 0, 0
        for ref, vote in votes.items():
            row = self.db.conn.execute("SELECT features FROM deal_refs WHERE ref=?", (ref,)).fetchone()
            if not row:
                continue
            bucket = likes if vote > 0 else passes
            if vote > 0:
                n_like += 1
            else:
                n_pass += 1
            for f in set(json.loads(row["features"])):
                bucket[f] = bucket.get(f, 0) + 1
        ready = (n_like + n_pass >= int(self.conf["min_votes"]) and n_like >= int(self.conf["min_each"])
                 and n_pass >= int(self.conf["min_each"]))
        self._model = {"likes": likes, "passes": passes, "n_like": n_like, "n_pass": n_pass, "ready": ready,
                       "votes": votes}
        return self._model

    def score(self, d: dict) -> Optional[float]:
        """Above 0: looks like deals he liked. Below 0: like ones he passed on. None: not enough votes yet."""
        m = self.model()
        if not m["ready"]:
            return None
        total, n = 0.0, 0
        for f in features(d):
            a, b = m["likes"].get(f, 0), m["passes"].get(f, 0)
            if a + b == 0:
                continue
            total += math.log((a + 1) / (m["n_like"] + 2)) - math.log((b + 1) / (m["n_pass"] + 2))
            n += 1
        return round(total / math.sqrt(n), 2) if n else 0.0

    def apply(self, deals: list[dict]) -> tuple[list[dict], dict]:
        """Drops deals he passed on, and once the model is ready, ranks by taste and hides poor matches."""
        m = self.model()
        votes = m["votes"]
        info = {"likes": m["n_like"], "passes": m["n_pass"], "ready": m["ready"], "hidden": 0, "passed_before": 0}
        keep = []
        for d in deals:
            if votes.get(ref_for(d["key"])) == -1:
                info["passed_before"] += 1
                continue
            s = self.score(d)
            d["taste"] = s
            if s is not None and s <= float(self.conf["hide_below"]):
                info["hidden"] += 1
                continue
            keep.append(d)
        if m["ready"]:
            keep.sort(key=lambda d: (-(d.get("taste") or 0.0), -d.get("discount_pct", 0)))
        return keep, info


def vote_links(d: dict, to: Optional[str]) -> str:
    """The two tap targets under a deal in the email (empty when there is no address to send to)."""
    if not to:
        return ""
    ref = ref_for(d["key"])
    body = quote(f"Just press Send. ({(d.get('brand') or '')}: {(d.get('title') or '')[:80]})")
    link = lambda kind: f"mailto:{quote(to, safe='@')}?subject={quote(f'{SUBJECT_WORD} {kind} {ref}')}&body={body}"
    style = ("display:inline-block;margin:6px 8px 0 0;padding:5px 12px;border:1px solid #ccc;border-radius:14px;"
             "text-decoration:none;color:#1d1d1f;font-size:14px")
    return (f"<br><a href='{link('like')}' style='{style}'>👍 Like</a>"
            f"<a href='{link('pass')}' style='{style}'>👎 Not for me</a>")
