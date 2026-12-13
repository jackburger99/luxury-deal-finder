"""Live progress file, so a run can be followed while it works.

A background thread rewrites a small JSON file (PROGRESS_FILE, default data/progress.json) every minute and
whenever the run moves to a new step. On GitHub the workflow pushes that file to the `status` branch every
10 minutes, so it can be read mid-run without the job log (which GitHub only shows once the job ends).

Nothing here may break a run: every write is best-effort.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

log = logging.getLogger("dealfinder.progress")

_current: Optional["Progress"] = None


def _copy(d) -> dict:
    """Copy a dict another thread may be changing; retry instead of failing."""
    for _ in range(5):
        try:
            return dict(d or {})
        except RuntimeError:
            time.sleep(0.01)
    return {}


class Progress:
    def __init__(self, stats: dict, extractor=None, path: Optional[str] = None, every: float = 60):
        self.stats = stats
        self.extractor = extractor
        self.path = Path(path or os.environ.get("PROGRESS_FILE") or "data/progress.json")
        self.every = every
        self.t0 = time.time()
        self.step = "starting"
        self.detail = ""
        self.ai_total = 0
        self.deals: Optional[int] = None
        self.close_calls: Optional[int] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------ state
    def set(self, step: str, detail: str = "") -> None:
        self.step, self.detail = step, detail
        self.write()

    def snapshot(self) -> dict:
        s = self.stats
        sources = {}
        source_errors = 0
        for name, e in _copy(s.get("sources")).items():
            e = _copy(e)
            errs = int(e.get("errors") or 0)
            source_errors += errs
            sources[name] = {k: e.get(k) for k in ("status", "listings", "new", "errors") if k in e}
        reads, ai_errors = int(s.get("ai_reads", 0)), int(s.get("ai_errors", 0))
        by_reader = _copy(getattr(self.extractor, "counts", None))
        ai_pct = round(100 * reads / self.ai_total) if self.ai_total else None
        now = datetime.now(timezone.utc)
        return {
            "updated_utc": now.isoformat(timespec="seconds"),
            "minutes_running": round((time.time() - self.t0) / 60),
            "step": self.step,
            "detail": self.detail,
            "listings_found": int(s.get("listings_seen", 0)),
            "sources_done": sources,
            "ai_to_read": self.ai_total,
            "ai_read_so_far": reads,
            "ai_percent_done": ai_pct,
            "ai_by_reader": by_reader,
            "ai_errors": ai_errors,
            "source_errors": source_errors,
            "ai_stopped": s.get("ai_stopped"),
            "deals": self.deals,
            "close_calls": self.close_calls,
        }

    def write(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.snapshot(), indent=2, default=str), encoding="utf-8")
            tmp.replace(self.path)
        except Exception as e:  # never let progress reporting sink a run
            log.debug("progress write failed: %s", e)

    # ------------------------------------------------------------ thread
    def start(self) -> "Progress":
        global _current
        _current = self
        self.write()

        def loop():
            while not self._stop.wait(self.every):
                self.write()
        self._thread = threading.Thread(target=loop, name="progress", daemon=True)
        self._thread.start()
        return self

    def finish(self, step: str = "finished", detail: str = "") -> None:
        global _current
        self._stop.set()
        self.set(step, detail)
        if _current is self:
            _current = None


# Module-level helpers, so the run's steps can report without passing the object around.
def note(step: str, detail: str = "") -> None:
    if _current is not None:
        _current.set(step, detail)


def ai_total(n: int) -> None:
    if _current is not None:
        _current.ai_total = n
        _current.write()


def deals(n_deals: int, n_close: int) -> None:
    if _current is not None:
        _current.deals, _current.close_calls = n_deals, n_close
        _current.write()
