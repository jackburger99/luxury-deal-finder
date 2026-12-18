"""Compare a local Ollama model with Gemini's stored readings.

Usage (from the repo folder, with the project's .venv active):
    python tools/compare_local_model.py --model qwen2.5:7b-instruct --n 300

Reads listings that Gemini already read from data/deals.db (status='extracted'), asks the local model to read
the same listings with the project's own prompt and schema (one listing per request), then prints how often
the two agree on brand, item type, size, condition and "is it a deal", where they differ, and the time per listing.
Nothing in the database is changed; results go to data/compare_<model>.jsonl.

Caveat: after reading, the program keeps only the first 300 characters of each description, so the local model sees
less text than Gemini did. That biases the test against the local model, mostly on sizes and condition.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from dealfinder.extract import SYSTEM, TOOL, listing_prompt  # noqa: E402
from dealfinder.models import Listing, condition_bucket  # noqa: E402

SIZE_FIELDS = list(TOOL["input_schema"]["properties"]["sizes"]["properties"])


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def listing_from_row(row) -> Listing:
    d = json.loads(row["payload"] or "{}")
    names = Listing.__dataclass_fields__
    return Listing(**{k: v for k, v in d.items() if k in names})


def ask_ollama(host: str, model: str, listing: Listing, timeout: int) -> tuple[dict | None, float, str | None]:
    schema = TOOL["input_schema"]
    body = {
        "model": model, "stream": False, "format": schema,
        "options": {"temperature": 0, "num_ctx": 4096},
        "messages": [
            {"role": "system", "content": SYSTEM + "\n\nAnswer with only JSON matching the given schema."},
            {"role": "user", "content": listing_prompt(listing, 2500)},
        ],
    }
    t0 = time.monotonic()
    try:
        r = requests.post(f"{host}/api/chat", json=body, timeout=timeout)
        r.raise_for_status()
        text = r.json()["message"]["content"]
        return json.loads(text), time.monotonic() - t0, None
    except Exception as e:  # noqa: BLE001 - any failure counts as an unreadable answer
        return None, time.monotonic() - t0, f"{type(e).__name__}: {e}"[:120]


def deal_flag(conn, row, brand, grade, category, item_type, price, min_disc, min_comps):
    """Deal = at least min_disc below the median of same-brand, same-condition-bucket comparables."""
    if not brand or brand == "unknown":
        return None
    bucket = condition_bucket(grade)
    rows = conn.execute(
        "SELECT price_usd, condition_grade FROM listings WHERE status='extracted' AND category=? AND brand=? AND key<>?"
        " AND sold=0", (category, brand, row["key"])).fetchall()
    prices = [r["price_usd"] for r in rows if condition_bucket(r["condition_grade"]) == bucket]
    if len(prices) < min_comps:
        return None
    return price <= statistics.median(prices) * (1 - min_disc / 100)


def pct(a, b):
    return f"{100 * a / b:5.1f}%" if b else "  n/a"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/deals.db")
    ap.add_argument("--model", required=True, help="Ollama model tag, e.g. qwen2.5:7b-instruct")
    ap.add_argument("--host", default="http://localhost:11434")
    ap.add_argument("--n", type=int, default=300)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--timeout", type=int, default=180)
    ap.add_argument("--min-discount", type=float, default=35, help="deal threshold, as in config/settings.yaml")
    ap.add_argument("--min-comps", type=int, default=8)
    a = ap.parse_args()

    conn = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM listings WHERE status='extracted' AND extraction IS NOT NULL AND sold=0"
                        " AND payload<>'{}'").fetchall()
    random.Random(a.seed).shuffle(rows)
    rows = rows[: a.n]
    print(f"{len(rows)} listings, model {a.model}", flush=True)

    out_path = Path(a.db).parent / f"compare_{re.sub(r'[^A-Za-z0-9]+', '_', a.model)}.jsonl"
    recs, times, failed = [], [], 0
    with out_path.open("w") as fh:
        for i, row in enumerate(rows, 1):
            g = json.loads(row["extraction"])
            lst = listing_from_row(row)
            m, secs, err = ask_ollama(a.host, a.model, lst, a.timeout)
            times.append(secs)
            if m is None or "is_relevant" not in m:
                failed += 1
                rec = {"key": row["key"], "error": err or "missing fields", "secs": secs}
            else:
                gs, ms = g.get("sizes") or {}, m.get("sizes") or {}
                price = row["price_usd"]
                rec = {
                    "key": row["key"], "title": row["title"], "secs": secs, "price": price,
                    "relevant": [g.get("is_relevant"), m.get("is_relevant")],
                    "brand": [g.get("brand"), m.get("brand")],
                    "item_type": [g.get("item_type"), m.get("item_type")],
                    "condition": [g.get("condition_grade"), m.get("condition_grade")],
                    "sizes": [{k: gs.get(k) for k in SIZE_FIELDS if gs.get(k) is not None},
                              {k: ms.get(k) for k in SIZE_FIELDS if ms.get(k) is not None}],
                    "deal": [deal_flag(conn, row, g.get("brand"), g.get("condition_grade"), g.get("category"),
                                       g.get("item_type"), price, a.min_discount, a.min_comps),
                             deal_flag(conn, row, m.get("brand"), m.get("condition_grade"), m.get("category"),
                                       m.get("item_type"), price, a.min_discount, a.min_comps)],
                }
            recs.append(rec)
            fh.write(json.dumps(rec) + "\n")
            if i % 25 == 0:
                print(f"  {i}/{len(rows)}  avg {statistics.mean(times):.1f}s/listing", flush=True)

    ok = [r for r in recs if "error" not in r]
    print(f"\n=== {a.model}: {len(ok)} readable of {len(recs)} ({failed} failed to give valid JSON) ===")
    if not ok:
        return
    diffs = defaultdict(list)

    def agree(field, f=lambda x: x, label=None):
        n = hit = 0
        for r in ok:
            g, m = r[field]
            if g is None:
                continue
            n += 1
            if f(g) == f(m):
                hit += 1
            else:
                diffs[field].append((r["title"][:60], g, m))
        print(f"{label or field:<10} agree {pct(hit, n)}  ({hit}/{n})")

    agree("relevant")
    agree("brand", norm)
    agree("item_type")
    agree("condition")
    agree("condition", condition_bucket, "cond.loose")  # new_with_tags == new_without_tags etc.
    agree("sizes")
    both = [r for r in ok if r["deal"][0] is not None and r["deal"][1] is not None]
    hit = sum(r["deal"][0] == r["deal"][1] for r in both)
    gdeals = [r for r in both if r["deal"][0]]
    print(f"deal       agree {pct(hit, len(both))}  ({hit}/{len(both)} with enough comparables)")
    print(f"           Gemini deals {len(gdeals)}; local model also flagged {sum(bool(r['deal'][1]) for r in gdeals)};"
          f" local-only deals {sum(bool(r['deal'][1]) and not r['deal'][0] for r in both)}")

    print("\nCondition confusion (Gemini -> local, top 8):")
    for (g, m), c in Counter((r["condition"][0], r["condition"][1]) for r in ok if r["condition"][0] != r["condition"][1]).most_common(8):
        print(f"  {g} -> {m}: {c}")
    for field in ("brand", "item_type", "sizes"):
        print(f"\nExamples where {field} differs (title | Gemini | local):")
        for t, g, m in diffs[field][:6]:
            print(f"  {t} | {g} | {m}")

    ts = sorted(times)
    print(f"\nTime per listing: mean {statistics.mean(ts):.1f}s, median {statistics.median(ts):.1f}s, "
          f"p90 {ts[int(0.9 * (len(ts) - 1))]:.1f}s  -> about {statistics.mean(ts) * 7000 / 3600:.1f} h for 7,000 listings")
    print(f"Per-listing results: {out_path}")


if __name__ == "__main__":
    main()
