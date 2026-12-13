"""Shared HTTP session: retries, timeouts, a polite user agent, and robots.txt checks."""
from __future__ import annotations

import logging
import threading
import time
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)

USER_AGENT = "LuxuryDealFinder/1.0 (personal price tracker; low volume)"


def make_session(retry_statuses: tuple[int, ...] = (429, 500, 502, 503, 504)) -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=1.5,
        status_forcelist=retry_statuses,
        allowed_methods=("GET", "POST"),
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_maxsize=16)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers["User-Agent"] = USER_AGENT
    return s


SESSION = make_session()


_robots_cache: dict[str, "Robots | None"] = {}
_robots_lock = threading.Lock()


def _robots_for(origin: str):
    from .robots import Robots
    with _robots_lock:
        if origin in _robots_cache:
            return _robots_cache[origin]
    try:
        r = requests.get(f"{origin}/robots.txt", timeout=10, headers={"User-Agent": USER_AGENT})
        rp = None if r.status_code >= 400 else Robots(r.text)  # no robots.txt -> allowed
    except requests.RequestException:
        rp = None
    with _robots_lock:
        _robots_cache[origin] = rp
    return rp


def allowed_by_robots(url: str) -> bool:
    p = urlparse(url)
    rp = _robots_for(f"{p.scheme}://{p.netloc}")
    return True if rp is None else rp.can_fetch(USER_AGENT, url)


class Throttle:
    """Simple per-host delay so no site gets hammered."""

    def __init__(self, seconds: float = 1.0):
        self.seconds = seconds
        self._next: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, url: str) -> None:
        host = urlparse(url).netloc
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next.get(host, 0.0))
            self._next[host] = start + self.seconds
        if start > now:
            time.sleep(start - now)
