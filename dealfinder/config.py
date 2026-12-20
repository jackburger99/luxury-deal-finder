from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml

from .textnorm import contains_phrase, norm_phrase, normalize

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.environ.get("DEALFINDER_CONFIG_DIR", ROOT / "config"))


@dataclass
class Brand:
    name: str
    tier: int
    categories: list[str]
    aliases: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)

    @property
    def match_phrases(self) -> list[str]:
        phrases = {norm_phrase(self.name)}
        phrases.update(norm_phrase(a) for a in self.aliases)
        return sorted((p for p in phrases if p), key=len, reverse=True)


class BrandMatcher:
    def __init__(self, brands: list[Brand]):
        self.brands = brands
        self.by_name = {b.name: b for b in brands}

    def find(self, *texts: str | None) -> Optional[Brand]:
        """Return the brand mentioned in the text (longest phrase wins), honoring excludes."""
        hay = normalize(" ".join(t for t in texts if t))
        best: tuple[int, Optional[Brand]] = (0, None)
        for b in self.brands:
            if any(contains_phrase(hay, x) for x in b.exclude):
                # An excluded diffusion line is mentioned; only accept if the full name also is.
                if not contains_phrase(hay, b.name):
                    continue
            for p in b.match_phrases:
                if f" {p} " in hay and len(p) > best[0]:
                    best = (len(p), b)
        return best[1]

    def named_in(self, brand: Brand, text: str | None) -> bool:
        hay = f" {normalize(text or '')} "
        return any(f" {p} " in hay for p in brand.match_phrases)

    def first_in(self, text: str | None) -> Optional[Brand]:
        """The listed brand named earliest in the text (longest phrase on a tie), honoring excludes."""
        hay = f" {normalize(text or '')} "
        best: tuple[int, int, Optional[Brand]] = (10 ** 9, 0, None)
        for b in self.brands:
            if any(contains_phrase(hay, x) for x in b.exclude) and not contains_phrase(hay, b.name):
                continue
            for p in b.match_phrases:
                i = hay.find(f" {p} ")
                if i >= 0 and (i < best[0] or (i == best[0] and len(p) > best[1])):
                    best = (i, len(p), b)
        return best[2]

    def brand_for(self, ai_brand: Optional[Brand], title: str | None) -> Optional[Brand]:
        """The listing's own title wins: when it names a listed brand and not the one the AI picked (Dec 20: a
        Bally derby found by an "Edward Green" search was read as Edward Green), the title's first brand counts."""
        t = self.first_in(title)
        if ai_brand is None or t is None or self.named_in(ai_brand, title):
            return ai_brand or t
        return t

    def canonical(self, name: str | None) -> Optional[Brand]:
        if not name:
            return None
        if name in self.by_name:
            return self.by_name[name]
        return self.find(name)


@dataclass
class Config:
    settings: dict[str, Any]
    sizes: dict[str, Any]
    sites: dict[str, Any]
    brands: list[Brand]
    marketplaces: dict[str, Any] = field(default_factory=dict)

    @property
    def matcher(self) -> BrandMatcher:
        if not hasattr(self, "_matcher"):
            self._matcher = BrandMatcher(self.brands)
        return self._matcher

    def category(self, cat: str) -> dict[str, Any]:
        return self.settings["categories"][cat]

    def source(self, name: str) -> dict[str, Any]:
        return self.settings.get("sources", {}).get(name, {})

    def paused(self, cat: str | None) -> bool:
        """A category with `paused: true` is not searched, read or emailed; its settings stay for later."""
        return bool(cat) and bool((self.settings.get("categories", {}).get(cat) or {}).get("paused"))

    def search_pairs(self) -> list[tuple[Brand, str, str]]:
        """Every (brand, category, query) combination to search, tier 1 first."""
        pairs = []
        for b in sorted(self.brands, key=lambda x: (x.tier, x.name)):
            for cat in b.categories:
                if self.paused(cat):
                    continue
                for q in self.category(cat)["queries"]:
                    pairs.append((b, cat, q))
        return pairs


def _load(name: str) -> Any:
    if not (CONFIG_DIR / name).exists() and name == "marketplaces.yaml":
        return {}
    with open(CONFIG_DIR / name, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _load_sizes() -> Any:
    """Real sizes are private: the SIZES_YAML environment variable (a GitHub secret) wins, then
    config/sizes.local.yaml (ignored by git), then the sample file that ships with the code."""
    text = os.environ.get("SIZES_YAML", "").strip()
    if text:
        return yaml.safe_load(text) or {}
    return _load("sizes.local.yaml" if (CONFIG_DIR / "sizes.local.yaml").exists() else "sizes.example.yaml")


def load_config() -> Config:
    brands_raw = _load("brands.yaml")["brands"]
    brands = [
        Brand(
            name=b["name"],
            tier=int(b["tier"]),
            categories=list(b["categories"]),
            aliases=list(b.get("aliases", []) or []),
            exclude=list(b.get("exclude", []) or []),
        )
        for b in brands_raw
    ]
    return Config(
        settings=_load("settings.yaml"),
        sizes=_load_sizes(),
        sites=_load("sites.yaml"),
        brands=brands,
        marketplaces=_load("marketplaces.yaml"),
    )
