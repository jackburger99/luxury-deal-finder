"""robots.txt matching with the wildcard rules sites actually use (`*` and `$`).

Python's built-in robotparser treats `*` inside a path literally, so a rule like
`Disallow: /listings/*/edit` or `Disallow: *brands=*` would be silently ignored.
This follows the standard (RFC 9309): the longest matching rule wins, and Allow
wins a tie."""
from __future__ import annotations

import re
from functools import lru_cache
from urllib.parse import urlparse


def _rule_regex(pattern: str) -> re.Pattern:
    anchored = pattern.endswith("$")
    if anchored:
        pattern = pattern[:-1]
    rx = "".join(".*" if ch == "*" else re.escape(ch) for ch in pattern)
    return re.compile(rx + ("$" if anchored else ""))


class Robots:
    def __init__(self, text: str):
        self.groups: list[tuple[list[str], list[tuple[bool, str, re.Pattern]]]] = []
        agents: list[str] = []
        rules: list[tuple[bool, str, re.Pattern]] = []
        in_rules = False
        for raw in (text or "").splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            field, value = (x.strip() for x in line.split(":", 1))
            field = field.lower()
            if field == "user-agent":
                if in_rules:  # a new group starts
                    self.groups.append((agents, rules))
                    agents, rules, in_rules = [], [], False
                agents.append(value.lower())
            elif field in ("allow", "disallow"):
                in_rules = True
                if value:  # "Disallow:" with nothing means allow everything
                    rules.append((field == "allow", value, _rule_regex(value)))
        if agents:
            self.groups.append((agents, rules))

    def _rules_for(self, user_agent: str) -> list[tuple[bool, str, re.Pattern]]:
        token = user_agent.split("/", 1)[0].strip().lower()
        specific = [r for ags, r in self.groups if any(a != "*" and a in token for a in ags)]
        if specific:
            return [x for r in specific for x in r]
        return [x for ags, r in self.groups if "*" in ags for x in r]

    def can_fetch(self, user_agent: str, url: str) -> bool:
        p = urlparse(url)
        path = (p.path or "/") + (f"?{p.query}" if p.query else "")
        best_len, allowed = -1, True
        for allow, pattern, rx in self._rules_for(user_agent):
            if rx.match(path):
                n = len(pattern)
                if n > best_len or (n == best_len and allow):
                    best_len, allowed = n, allow
        return allowed


@lru_cache(maxsize=256)
def parse(text: str) -> Robots:
    return Robots(text)
