"""SQLite storage: every listing ever seen, its AI reading, and its price history.

The comparables engine depends on this history, so the database is kept between runs
(the GitHub Actions workflow commits it back to the repo)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from .models import Listing

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    site TEXT,
    price_usd REAL NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    sold INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new',       -- new | extracted | rejected
    reject_reason TEXT,
    extraction TEXT,
    extracted_at TEXT,
    category TEXT,
    brand TEXT,
    tier INTEGER,
    condition_grade TEXT,
    model_line TEXT,
    color TEXT,
    size_status TEXT,                         -- match | close | no | unknown | n/a
    size_notes TEXT,
    alerted_at TEXT,
    item_type TEXT
);
CREATE INDEX IF NOT EXISTS ix_comp ON listings(category, brand, condition_grade, last_seen);
CREATE INDEX IF NOT EXISTS ix_status ON listings(status);

CREATE TABLE IF NOT EXISTS price_history (
    key TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    price_usd REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ph ON price_history(key);

CREATE TABLE IF NOT EXISTS rotation (
    name TEXT PRIMARY KEY,
    offset INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    stats TEXT
);
"""


def slim_payload(payload_json: str, keep_chars: int = 300) -> str:
    """After the AI has read a listing, the full description is no longer needed."""
    try:
        d = json.loads(payload_json)
    except (TypeError, json.JSONDecodeError):
        return "{}"
    d["description"] = (d.get("description") or "")[:keep_chars]
    d.pop("extra", None)
    return json.dumps(d)


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class DB:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(listings)")}
        if "item_type" not in cols:  # databases made by the first version
            self.conn.execute("ALTER TABLE listings ADD COLUMN item_type TEXT")

    # ---------- listings ----------
    def upsert_listing(self, l: Listing, price_usd: float) -> str:
        """Insert or refresh a listing. Returns 'new', 'price_changed' or 'seen'."""
        ts = now_iso()
        row = self.conn.execute("SELECT price_usd, status FROM listings WHERE key=?", (l.key,)).fetchone()
        if row is None:
            self.conn.execute(
                "INSERT INTO listings(key, source, url, title, site, price_usd, first_seen, last_seen, sold, payload)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (l.key, l.source, l.url, l.title, l.site, price_usd, ts, ts, int(l.sold), l.to_json()),
            )
            self.conn.execute("INSERT INTO price_history VALUES (?,?,?)", (l.key, ts, price_usd))
            return "new"
        changed = abs(row["price_usd"] - price_usd) > 0.5
        if row["status"] == "rejected":
            payload = "{}"
        elif row["status"] == "new":
            payload = l.to_json()
        else:
            payload = slim_payload(l.to_json())
        self.conn.execute(
            "UPDATE listings SET last_seen=?, price_usd=?, sold=MAX(sold, ?), title=?, payload=? WHERE key=?",
            (ts, price_usd, int(l.sold), l.title, payload, l.key),
        )
        if changed:
            self.conn.execute("INSERT INTO price_history VALUES (?,?,?)", (l.key, ts, price_usd))
            return "price_changed"
        return "seen"

    def get(self, key: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM listings WHERE key=?", (key,)).fetchone()

    def pending_extraction(self, limit: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM listings WHERE status='new' ORDER BY first_seen DESC LIMIT ?", (limit,)
        ).fetchall()

    def mark_rejected(self, key: str, reason: str) -> None:
        # Keep only the key, so the listing is never read (or paid for) twice.
        self.conn.execute(
            "UPDATE listings SET status='rejected', reject_reason=?, payload='{}' WHERE key=?", (reason[:120], key)
        )

    def save_extraction(self, key: str, ex: dict[str, Any], fields: dict[str, Any]) -> None:
        self.conn.execute(
            "UPDATE listings SET status='extracted', payload=?, extraction=?, extracted_at=?, category=?, brand=?,"
            " tier=?, condition_grade=?, model_line=?, color=?, size_status=?, size_notes=?, item_type=? WHERE key=?",
            (
                slim_payload(fields.get("payload") or "{}"), json.dumps(ex), now_iso(), fields.get("category"), fields.get("brand"), fields.get("tier"),
                fields.get("condition_grade"), fields.get("model_line"), fields.get("color"),
                fields.get("size_status"), fields.get("size_notes"), fields.get("item_type"), key,
            ),
        )

    def comps(self, category: str, condition_grades: Iterable[str], window_days: int,
              brand: str | None = None, tier: int | None = None, model_line: str | None = None,
              exclude_key: str | None = None, item_type: str | None = None) -> list[sqlite3.Row]:
        since = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
        grades = list(condition_grades)
        q = (
            "SELECT key, price_usd, sold, brand, model_line, title, color, first_seen, last_seen"
            " FROM listings WHERE status='extracted'"
            f" AND category=? AND condition_grade IN ({','.join('?' * len(grades))}) AND last_seen>=?"
        )
        args: list[Any] = [category, *grades, since]
        if brand:
            q += " AND brand=?"
            args.append(brand)
        if tier is not None:
            q += " AND tier=?"
            args.append(tier)
        if model_line:
            q += " AND lower(model_line)=lower(?)"
            args.append(model_line)
        if item_type:
            q += " AND item_type=?"
            args.append(item_type)
        if exclude_key:
            q += " AND key<>?"
            args.append(exclude_key)
        return self.conn.execute(q, args).fetchall()

    def candidates(self, seen_since: str) -> list[sqlite3.Row]:
        """Extracted, unsold listings seen in this run whose size fits."""
        return self.conn.execute(
            "SELECT * FROM listings WHERE status='extracted' AND sold=0 AND last_seen>=?", (seen_since,)
        ).fetchall()

    def mark_alerted(self, keys: list[str]) -> None:
        ts = now_iso()
        self.conn.executemany("UPDATE listings SET alerted_at=? WHERE key=?", [(ts, k) for k in keys])

    def price_history(self, key: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT observed_at, price_usd FROM price_history WHERE key=? ORDER BY observed_at", (key,)
        ).fetchall()

    # ---------- rotation (for sources with a daily search budget) ----------
    def rotation_offset(self, name: str) -> int:
        row = self.conn.execute("SELECT offset FROM rotation WHERE name=?", (name,)).fetchone()
        return row["offset"] if row else 0

    def set_rotation_offset(self, name: str, offset: int) -> None:
        self.conn.execute(
            "INSERT INTO rotation(name, offset) VALUES(?, ?) ON CONFLICT(name) DO UPDATE SET offset=excluded.offset",
            (name, offset),
        )

    # ---------- runs ----------
    def start_run(self) -> int:
        cur = self.conn.execute("INSERT INTO runs(started_at) VALUES (?)", (now_iso(),))
        self.conn.commit()
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, stats: dict[str, Any]) -> None:
        self.conn.execute("UPDATE runs SET finished_at=?, stats=? WHERE id=?", (now_iso(), json.dumps(stats), run_id))
        self.conn.commit()

    def prune(self, rejected_days: int = 45, stale_days: int = 150) -> int:
        """Drop listings not seen for a long time, so the database stays small."""
        now = datetime.now(timezone.utc)
        r_cut = (now - timedelta(days=rejected_days)).isoformat()
        s_cut = (now - timedelta(days=stale_days)).isoformat()
        cur = self.conn.execute(
            "DELETE FROM listings WHERE (status='rejected' AND last_seen<?) OR last_seen<?", (r_cut, s_cut)
        )
        self.conn.execute("DELETE FROM price_history WHERE key NOT IN (SELECT key FROM listings)")
        self.conn.commit()
        return cur.rowcount

    def vacuum(self) -> None:
        self.conn.commit()
        self.conn.execute("VACUUM")

    def history_days(self) -> int:
        row = self.conn.execute("SELECT MIN(first_seen) AS m FROM listings").fetchone()
        if not row or not row["m"]:
            return 0
        first = datetime.fromisoformat(row["m"])
        return (datetime.now(timezone.utc) - first).days

    def commit(self) -> None:
        self.conn.commit()

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()
