from __future__ import annotations

import logging
from typing import Iterator

from ..config import Brand, Config
from ..db import DB
from ..models import Listing

log = logging.getLogger(__name__)


class Source:
    """A place listings come from. Subclasses implement search(); enrich() is optional."""

    name = "base"

    def __init__(self, cfg: Config, db: DB):
        self.cfg = cfg
        self.db = db
        self.settings = cfg.source(self.name)
        self.stats: dict[str, int] = {"queries": 0, "listings": 0, "errors": 0}

    def available(self) -> tuple[bool, str]:
        """(True, '') if this source can run (enabled + credentials present)."""
        return bool(self.settings.get("enabled", True)), "disabled in settings"

    def search(self) -> Iterator[Listing]:
        raise NotImplementedError

    def enrich(self, listing: Listing) -> Listing:
        """Fetch the full description for a listing that needs it. Default: nothing to do."""
        return listing

    # Helper for budgeted sources: walk through (brand, category, query) combos in a
    # rotating window so every combo gets covered over several days.
    def rotating_pairs(self, budget: int, pairs: list | None = None) -> list[tuple[Brand, str, str]]:
        pairs = pairs if pairs is not None else self.cfg.search_pairs()
        if not pairs or budget <= 0:
            return []
        start = self.db.rotation_offset(self.name) % len(pairs)
        n = min(budget, len(pairs))
        chosen = [pairs[(start + i) % len(pairs)] for i in range(n)]
        self.db.set_rotation_offset(self.name, (start + n) % len(pairs))
        return chosen
