"""Learning what Jack likes from 👍 / 👎 taps in the daily email.

How it works (one tap): with the CLOUDFLARE_WORKERS_TOKEN secret set, each 👍 / 👎 opens a small vote page
(dealfinder/votes_web.py) that saves the vote and offers a "why?" box; the next run reads those votes.
Without it, or if the page isn't answering, the email falls back to the older way below:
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
    voted_at TEXT NOT NULL,
    reason TEXT
);
"""

REASON_LABEL = "Why? (optional, type it here):"
ABOUT_LABEL = "About:"
REASON_WEIGHT = 3          # a feature named in the reason counts this many times for that vote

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
        self.conf = {"enabled": True, "min_votes": 20, "min_each": 5, "hide_below": None, "lookback_days": 120,
                     **(settings or {})}
        db.conn.executescript(SCHEMA)
        cols = {r[1] for r in db.conn.execute("PRAGMA table_info(taste_votes)")}
        if "reason" not in cols:          # tables made before reasons were added
            db.conn.execute("ALTER TABLE taste_votes ADD COLUMN reason TEXT")
        self._model: Optional[dict] = None

    # ------------------------------------------------------------ votes
    def counts(self) -> tuple[int, int]:
        v = list(self._latest_votes().values())
        return v.count(1), v.count(-1)

    def add_vote(self, msg_id: str, ref: str, vote: int, voted_at: str, reason: str = "") -> bool:
        if not self.db.conn.execute("SELECT 1 FROM deal_refs WHERE ref=?", (ref,)).fetchone():
            return False
        cur = self.db.conn.execute("INSERT OR IGNORE INTO taste_votes (msg_id, ref, vote, voted_at, reason) "
                                   "VALUES (?,?,?,?,?)", (msg_id, ref, vote, voted_at, (reason or "")[:500]))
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
                typ, msg = m.uid("FETCH", uid, "(BODY.PEEK[])")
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
                if self.add_vote(msg_id, hit.group(2).lower(), VOTES[hit.group(1).lower()], when, reason_of(h)):
                    stats["new"] += 1
                m.uid("STORE", uid, "-X-GM-LABELS", "(\\Inbox)")     # out of the inbox; still in All Mail
            m.logout()
        except Exception as e:      # the deal search must never fail because of this
            stats["status"] = f"error: {type(e).__name__}"
        self.db.commit()
        stats["likes"], stats["passes"] = self.counts()
        return stats

    def read_votes_from_web(self, site) -> dict:
        """Reads one-tap votes saved by the vote page (dealfinder/votes_web.py). Never raises."""
        stats = {"status": "ok", "found": 0, "new": 0, "reasons": 0, "ignored": 0}
        try:
            for v in site.votes():
                stats["found"] += 1
                if self.add_vote(v["id"], v["ref"], v["vote"], v["at"] or datetime.now(timezone.utc).isoformat(),
                                 v["why"]):
                    stats["new"] += 1
                    stats["reasons"] += bool(v["why"])
                elif v["why"]:      # a reason typed after the vote was already read
                    cur = self.db.conn.execute("UPDATE taste_votes SET reason=? WHERE msg_id=? AND "
                                               "COALESCE(reason,'') != ?", (v["why"][:500], v["id"], v["why"][:500]))
                    if cur.rowcount:
                        stats["reasons"] += 1
                        self._model = None
                    elif not self.db.conn.execute("SELECT 1 FROM taste_votes WHERE msg_id=?", (v["id"],)).fetchone():
                        stats["ignored"] += 1
                elif not self.db.conn.execute("SELECT 1 FROM taste_votes WHERE msg_id=?", (v["id"],)).fetchone():
                    stats["ignored"] += 1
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

    def _latest_rows(self) -> dict[str, Any]:
        rows = self.db.conn.execute("SELECT ref, vote, voted_at, reason FROM taste_votes ORDER BY voted_at").fetchall()
        return {r["ref"]: r for r in rows}      # the latest tap on a deal wins

    def _latest_votes(self) -> dict[str, int]:
        return {ref: r["vote"] for ref, r in self._latest_rows().items()}

    def reasons(self, limit: int = 5) -> list[tuple[int, str]]:
        rows = self.db.conn.execute("SELECT vote, reason FROM taste_votes WHERE reason IS NOT NULL AND reason != '' "
                                    "ORDER BY voted_at DESC LIMIT ?", (limit,)).fetchall()
        return [(r["vote"], r["reason"]) for r in rows]

    def model(self) -> dict:
        if self._model is not None:
            return self._model
        latest = self._latest_rows()
        votes = {ref: r["vote"] for ref, r in latest.items()}
        likes, passes, n_like, n_pass = {}, {}, 0, 0
        for ref, vr in latest.items():
            vote = vr["vote"]
            row = self.db.conn.execute("SELECT features FROM deal_refs WHERE ref=?", (ref,)).fetchone()
            if not row:
                continue
            bucket = likes if vote > 0 else passes
            if vote > 0:
                n_like += 1
            else:
                n_pass += 1
            for f, w in weighted_features(json.loads(row["features"]), vr["reason"] or "").items():
                bucket[f] = bucket.get(f, 0) + w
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
        """Drops the exact deals he passed on. Once the model is ready, deals that look like ones he liked go
        first and ones that look like his passes go last; none are hidden unless hide_below is set (Dec 16:
        Jack wants to keep seeing items he might not like, just lower on the list)."""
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
            hide = self.conf.get("hide_below")
            if s is not None and hide is not None and s <= float(hide):
                info["hidden"] += 1
                continue
            keep.append(d)
        if m["ready"]:
            keep.sort(key=lambda d: (-(d.get("taste") or 0.0), -d.get("discount_pct", 0)))
        return keep, info


def reason_words(text: str) -> list[str]:
    return [w for w in normalize(text or "").split() if len(w) >= 3 and w not in STOP and not w.isdigit()]


def weighted_features(feats: list[str], reason: str) -> dict[str, int]:
    """A deal's features for one vote. Features the reason names (\"too brown\", \"love the monk strap\")
    count REASON_WEIGHT times, and the reason's own words are learned too, so later titles with them match."""
    words = set(reason_words(reason))
    out: dict[str, int] = {}
    for f in set(feats):
        value = f.split(":", 1)[1].replace("_", " ")
        named = bool(words) and all(t in words for t in normalize(value).split() if t)
        out[f] = REASON_WEIGHT if named else 1
    for w in words:
        out.setdefault(f"word:{w}", 1)
    return out


def reason_of(msg) -> str:
    """The reason typed in a vote email: the text after the 'Why?' line, without the template and signature."""
    part = msg
    if msg.is_multipart():
        part = next((p for p in msg.walk() if p.get_content_type() == "text/plain"), None)
        if part is None:
            return ""
    try:
        text = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
    except Exception:
        return ""
    keep = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(ABOUT_LABEL) or s.startswith("--") or s.lower().startswith("sent from my") or s.startswith(">"):
            break
        if s.startswith("Why?"):
            s = s.split(":", 1)[1].strip() if ":" in s else ""
        if s:
            keep.append(s)
    return " ".join(keep)[:500]


def vote_links(d: dict, to: Optional[str], site=None) -> str:
    """The two tap targets under a deal in the email. With the vote page working (site.ready) one tap saves
    the vote; otherwise each opens a short email to send. Empty when there is nowhere to vote."""
    ref = ref_for(d["key"])
    if site is not None and getattr(site, "ready", False):
        like, passed = site.links(ref)
        link = lambda kind: like if kind == "like" else passed
    elif to:
        body = quote(f"{REASON_LABEL} \n\n\n{ABOUT_LABEL} {(d.get('brand') or '')}: {(d.get('title') or '')[:80]}")
        link = lambda kind: f"mailto:{quote(to, safe='@')}?subject={quote(f'{SUBJECT_WORD} {kind} {ref}')}&body={body}"
    else:
        return ""
    style = ("display:inline-block;margin:6px 8px 0 0;padding:5px 12px;border:1px solid #ccc;border-radius:14px;"
             "text-decoration:none;color:#1d1d1f;font-size:14px")
    return (f"<br><a href='{link('like')}' style='{style}'>👍 Like</a>"
            f"<a href='{link('pass')}' style='{style}'>👎 Not for me</a>")
