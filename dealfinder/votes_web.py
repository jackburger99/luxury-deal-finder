"""One-tap voting through a small free Cloudflare Worker (vote-worker/worker.js).

Needs one GitHub secret, CLOUDFLARE_WORKERS_TOKEN (a Cloudflare API token made from the "Edit Cloudflare
Workers" template), plus the CLOUDFLARE_ACCOUNT_ID secret that is already there. Each run:
  1. makes sure the Worker, its KV store and its workers.dev address exist, and uploads the latest script;
  2. checks the vote page answers, and only then puts one-tap links in the email (otherwise the email keeps
     the old "press Send" links, so voting never breaks);
  3. reads the saved votes from the KV store with the Cloudflare API.
The signing key is derived from the token, so no second secret is needed. Nothing here logs the token, the
key, the address or any vote; logs show counts only (the Actions logs are public)."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
from pathlib import Path
from typing import Optional

import requests

log = logging.getLogger(__name__)

API = "https://api.cloudflare.com/client/v4"
SCRIPT = "deal-votes"
KV_TITLE = "deal-votes"
WORKER_JS = Path(__file__).resolve().parent.parent / "vote-worker" / "worker.js"
TOKEN_ENV = "CLOUDFLARE_WORKERS_TOKEN"


def key_from_token(token: str) -> str:
    return hashlib.sha256(f"dealvote|{token}".encode()).hexdigest()


def sign(key: str, ref: str, vote: str) -> str:
    return hmac.new(key.encode(), f"{ref}:{vote}".encode(), hashlib.sha256).hexdigest()[:20]


def vote_url(base: str, key: str, ref: str, vote: str) -> str:
    return f"{base}/v?r={ref}&v={vote}&t={sign(key, ref, vote)}"


class VoteSite:
    """Set up by setup(); `ready` is True only when the vote page answered, so links are safe to send."""

    def __init__(self, token: str, account: str, session: Optional[requests.Session] = None):
        self.token, self.account = token, account
        self.key = key_from_token(token)
        self.s = session or requests.Session()
        self.s.headers["Authorization"] = f"Bearer {token}"
        self.base: Optional[str] = None
        self.ns: Optional[str] = None
        self.ready = False
        self.status = "not set up"

    # ------------------------------------------------------------ Cloudflare API
    def _api(self, method: str, path: str, **kw) -> dict:
        r = self.s.request(method, f"{API}/accounts/{self.account}{path}", timeout=30, **kw)
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code >= 400 or not body.get("success", False):
            codes = [e.get("code") for e in body.get("errors", [])] if isinstance(body, dict) else []
            raise RuntimeError(f"Cloudflare {method} {path.split('?')[0]} -> {r.status_code} {codes}")
        return body

    def _subdomain(self) -> str:
        try:
            sub = (self._api("GET", "/workers/subdomain").get("result") or {}).get("subdomain")
        except RuntimeError:
            sub = None
        if not sub:     # a new account has no workers.dev name yet: pick a hard-to-guess one
            sub = "deals-" + hashlib.sha256(self.account.encode()).hexdigest()[:10]
            self._api("PUT", "/workers/subdomain", json={"subdomain": sub})
        return sub

    def _namespace(self) -> str:
        page = 1
        while True:
            res = self._api("GET", f"/storage/kv/namespaces?per_page=100&page={page}").get("result") or []
            for n in res:
                if n.get("title") == KV_TITLE:
                    return n["id"]
            if len(res) < 100:
                break
            page += 1
        return self._api("POST", "/storage/kv/namespaces", json={"title": KV_TITLE})["result"]["id"]

    def _upload(self) -> None:
        meta = {"main_module": "worker.js", "compatibility_date": "2024-09-23",
                "bindings": [{"type": "kv_namespace", "name": "VOTES", "namespace_id": self.ns},
                             {"type": "secret_text", "name": "VOTE_KEY", "text": self.key}]}
        files = {"metadata": (None, json.dumps(meta), "application/json"),
                 "worker.js": ("worker.js", WORKER_JS.read_bytes(), "application/javascript+module")}
        self._api("PUT", f"/workers/scripts/{SCRIPT}", files=files)
        self._api("POST", f"/workers/scripts/{SCRIPT}/subdomain", json={"enabled": True, "previews_enabled": False})

    def setup(self, wait_seconds: int = 90) -> bool:
        try:
            sub = self._subdomain()
            self.ns = self._namespace()
            self._upload()
            self.base = f"https://{SCRIPT}.{sub}.workers.dev"
        except Exception as e:      # never stops the deal search
            self.status = f"setup failed: {str(e)[:120]}"
            return False
        end = time.time() + wait_seconds    # a brand-new workers.dev address can take a minute to answer
        while True:
            try:
                r = requests.get(f"{self.base}/health", timeout=15)
                if r.status_code == 200 and r.text.strip() == "ok":
                    self.ready, self.status = True, "ok"
                    return True
                self.status = f"vote page answered {r.status_code}"
            except requests.RequestException as e:
                self.status = f"vote page not reachable yet ({type(e).__name__})"
            if time.time() >= end:
                return False
            time.sleep(10)

    # ------------------------------------------------------------ votes
    def votes(self) -> list[dict]:
        """Every saved tap: {id, ref, vote (+1/-1), at, why}."""
        out, cursor = [], ""
        while True:
            q = "?limit=1000&prefix=v:" + (f"&cursor={cursor}" if cursor else "")
            body = self._api("GET", f"/storage/kv/namespaces/{self.ns}/keys{q}")
            for k in body.get("result") or []:
                m = k.get("metadata") or {}
                if m.get("v") in ("like", "pass") and isinstance(m.get("r"), str):
                    out.append({"id": "cf:" + k["name"], "ref": m["r"], "vote": 1 if m["v"] == "like" else -1,
                                "at": m.get("at") or "", "why": m.get("why") or ""})
            cursor = ((body.get("result_info") or {}).get("cursor")) or ""
            if not cursor:
                return out

    def links(self, ref: str) -> tuple[str, str]:
        return vote_url(self.base, self.key, ref, "like"), vote_url(self.base, self.key, ref, "pass")


def from_env(settings: Optional[dict] = None) -> Optional[VoteSite]:
    if (settings or {}).get("one_tap") is False:
        return None
    token, account = os.environ.get(TOKEN_ENV), os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    if not (token and account):
        return None
    site = VoteSite(token, account)
    site.setup()
    log.info("one-tap voting: %s", site.status)
    return site


if __name__ == "__main__":      # python -m dealfinder.votes_web: set up the vote page and print counts only
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if not (os.environ.get(TOKEN_ENV) and os.environ.get("CLOUDFLARE_ACCOUNT_ID")):
        print(f"{TOKEN_ENV} or CLOUDFLARE_ACCOUNT_ID is not set")
        raise SystemExit(1)
    site = from_env()
    print("vote page:", site.status)
    if site.ns:
        v = site.votes()
        print(f"saved taps: {len(v)} ({sum(x['vote'] > 0 for x in v)} likes, {sum(x['vote'] < 0 for x in v)} passes, "
              f"{sum(bool(x['why']) for x in v)} with a reason)")
    raise SystemExit(0 if site.ready else 1)
