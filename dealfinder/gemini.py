"""Free AI reading with Google's Gemini API (free tier, no credit card).

The free tier limits each model to a few hundred requests a day and a few requests a
minute, so this reader:
  * puts several listings in one request (batch_size), multiplying daily capacity,
  * waits between requests (min_seconds_between_requests),
  * moves to the next model in the list when one model's daily quota is used up,
  * brings that model back once Google's daily quota resets (midnight Pacific time), so a run
    that starts before the reset still gets the new day's allowance,
  * stops cleanly when every model is used up; unread listings are read tomorrow.

Note: on the free tier Google may use the text sent (public listing text here) to
improve its products."""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

import requests

from .extract import SYSTEM, TOOL, ExtractionResult, listing_prompt
from .models import Listing

log = logging.getLogger(__name__)

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

PACIFIC = ZoneInfo("America/Los_Angeles")


def next_quota_reset(now: float) -> float:
    """Unix time of the next midnight Pacific, when Gemini's per-day free quotas reset."""
    local = datetime.fromtimestamp(now, PACIFIC)
    nxt = datetime(local.year, local.month, local.day, tzinfo=PACIFIC) + timedelta(days=1)
    return nxt.timestamp() + 60      # a minute's margin


def _to_json_schema(node: Any) -> Any:
    """Turn ["number", "null"] style types into anyOf, which Gemini's JSON-schema mode accepts."""
    if isinstance(node, list):
        return [_to_json_schema(x) for x in node]
    if not isinstance(node, dict):
        return node
    out = {k: _to_json_schema(v) for k, v in node.items()}
    t = out.get("type")
    if isinstance(t, list):
        others = [x for x in t if x != "null"]
        base = {k: v for k, v in out.items() if k not in ("type", "description")}
        variants = [{**base, "type": x} for x in others] + ([{"type": "null"}] if "null" in t else [])
        out = {"anyOf": variants}
        if "description" in node:
            out["description"] = node["description"]
    return out


def batch_schema() -> dict:
    record = copy.deepcopy(TOOL["input_schema"])
    record["properties"] = {"id": {"type": "string"}, **record["properties"]}
    record["required"] = ["id", *record["required"]]
    return _to_json_schema({
        "type": "object",
        "properties": {"results": {"type": "array", "items": record}},
        "required": ["results"],
    })


BATCH_RULES = ("You will get several listings, each starting with '=== Listing id=N ==='. "
               "Return exactly one entry in `results` for each listing, with its id copied exactly. "
               "Judge every listing on its own.")


class QuotaExhausted(Exception):
    pass


class RateLimited(Exception):
    """Every model that still has daily quota is resting after per-minute 429s."""


class GeminiExtractor:
    def __init__(self, models: list[str], *, batch_size: int = 8, char_limit: int = 2500,
                 max_requests_per_model: int = 450, min_interval: float = 6.0,
                 gemma_min_interval: float = 40.0, gemma_char_limit: int = 1500,
                 api_key: Optional[str] = None, session: Optional[requests.Session] = None,
                 sleep=time.sleep, clock=time.time):
        self.api_key = api_key or os.environ["GEMINI_API_KEY"]
        self.clock = clock
        self.dead_until: dict[str, float] = {}   # models whose daily quota is used up, until the reset
        self.models = list(models)
        self.batch_size = max(1, int(batch_size))
        self.char_limit = char_limit
        self.max_requests_per_model = max_requests_per_model
        self.min_interval = min_interval
        # Gemma models on the Gemini API have their own free quota (separate from the Flash models) but only
        # ~16,000 tokens a minute each, and take no system instruction or JSON mode, so they are paced per model
        # and asked for JSON in the prompt.
        self.gemma_min_interval = gemma_min_interval
        self.gemma_char_limit = gemma_char_limit
        self._ready: dict[str, float] = {}
        self.session = session or requests.Session()  # no automatic retries: 429s are handled here
        self.sleep = sleep
        self.used: dict[str, int] = {m: 0 for m in self.models}
        self.dead: set[str] = set()
        self.cool: dict[str, float] = {}
        self.strikes: dict[str, int] = {}
        self.cooldown_seconds = 150.0
        self.schema_mode = "json_schema"   # falls back to "prompt" if the API rejects the schema
        self._schema = batch_schema()
        self._last = 0.0
        self.requests = 0
        self.failed_batches = 0

    # ---------------------------------------------------------- public
    @property
    def exhausted(self) -> bool:
        return not self._alive() or self.failed_batches >= 5

    def retry_in(self) -> float:
        if self._model() is not None:
            return 0.0
        now = time.monotonic()
        waits = [self.cool[m] - now for m in self._alive() if m in self.cool]
        return max(0.0, min(waits)) if waits else 0.0

    def cost_usd(self) -> float:
        return 0.0

    def extract_batch(self, items: list[tuple[str, Listing]]) -> list[ExtractionResult]:
        if not items:
            return []
        ids = {str(i + 1): key for i, (key, _) in enumerate(items)}

        def prompt(limit: int) -> str:
            return "\n\n".join(f"=== Listing id={i + 1} ===\n{listing_prompt(l, limit)}"
                                 for i, (_, l) in enumerate(items))
        try:
            status, results = self._call(prompt, len(items))
        except QuotaExhausted:
            return [ExtractionResult(k, None, "ai quota used up for today") for k, _ in items]
        except RateLimited:
            return [ExtractionResult(k, None, "ai rate limited") for k, _ in items]
        if status == "blocked":
            if len(items) == 1:
                return [ExtractionResult(items[0][0], None, "model declined")]
            out = []  # one listing tripped a filter; read them one by one so the rest still get read
            for kl in items:
                out.extend(self.extract_batch([kl]))
            return out
        if status != "ok":
            self.failed_batches += 1
            return [ExtractionResult(k, None, f"api error: {status}") for k, _ in items]
        self.failed_batches = 0
        by_id = {}
        for r in results:
            if isinstance(r, dict) and str(r.get("id")) in ids and "is_relevant" in r:
                by_id[str(r.pop("id"))] = r
        return [ExtractionResult(key, by_id.get(i), None if i in by_id else "missing from AI answer")
                for i, key in ids.items()]

    # ---------------------------------------------------------- internals
    def _alive(self) -> list[str]:
        now = self.clock()
        for m, until in list(self.dead_until.items()):
            if now >= until:            # a new quota day has started: the model is usable again
                del self.dead_until[m]
                self.dead.discard(m)
                self.used[m] = 0
                log.info("gemini %s: new quota day, using it again", m)
        for m in self.models:           # the day's request cap reached: also wait for the reset
            if self.used[m] >= self.max_requests_per_model and m not in self.dead_until:
                self.dead_until[m] = next_quota_reset(now)
        return [m for m in self.models if m not in self.dead and self.used[m] < self.max_requests_per_model]

    def _model(self) -> Optional[str]:
        """First usable model in list order; a Gemma model still waiting out its pacing gap lets a later Gemma
        model go first (each has its own per-minute allowance)."""
        now = time.monotonic()
        usable = [m for m in self._alive() if self.cool.get(m, 0.0) <= now]
        if not usable:
            return None
        if not _is_gemma(usable[0]):
            return usable[0]
        gemmas = [m for m in usable if _is_gemma(m)]
        return min(gemmas, key=lambda m: (self._ready.get(m, 0.0), gemmas.index(m)))

    def _pace(self, model: str = "") -> None:
        if _is_gemma(model):
            wait = self._ready.get(model, 0.0) - time.monotonic()
            if wait > 0:
                self.sleep(wait)
            self._ready[model] = time.monotonic() + self.gemma_min_interval
            return
        wait = self._last + self.min_interval - time.monotonic()
        if wait > 0:
            self.sleep(wait)
        self._last = time.monotonic()

    def _body(self, prompt: str, n: int, model: str = "") -> dict:
        gen: dict[str, Any] = {"maxOutputTokens": min(65000, 1200 * n + 2000)}
        system = f"{SYSTEM}\n\n{BATCH_RULES}"
        if _is_gemma(model):
            system += ("\n\nAnswer with only a JSON object (no other text) matching this JSON Schema:\n"
                       + json.dumps(self._schema))
            return {"contents": [{"role": "user", "parts": [{"text": f"{system}\n\n{prompt}"}]}],
                    "generationConfig": gen}
        gen["responseMimeType"] = "application/json"
        if self.schema_mode == "json_schema":
            gen["responseJsonSchema"] = self._schema
        else:
            system += "\n\nAnswer with JSON matching this JSON Schema:\n" + json.dumps(self._schema)
        return {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": gen}

    def _call(self, prompt: str, n: int) -> tuple[str, list]:
        attempts = 0
        while True:
            model = self._model()
            if model is None:
                raise (RateLimited() if self._alive() else QuotaExhausted())
            attempts += 1
            if attempts > 8:
                return "too many retries", []
            self._pace(model)
            self.used[model] += 1
            self.requests += 1
            text = prompt(self.gemma_char_limit if _is_gemma(model) else self.char_limit) if callable(prompt) else prompt
            try:
                r = self.session.post(API.format(model=model), json=self._body(text, n, model), timeout=180,
                                      headers={"x-goog-api-key": self.api_key})
            except requests.RequestException as e:
                log.warning("gemini network error: %s", e)
                self.sleep(10)
                continue
            if r.status_code == 200:
                self.strikes[model] = 0
                return self._parse(r.json())
            err = _error(r)
            if r.status_code == 429:
                if _is_daily(err):
                    log.info("gemini %s: daily free quota used up; trying next model", model)
                    self.dead.add(model)
                    self.dead_until[model] = next_quota_reset(self.clock())
                else:
                    self.used[model] = max(0, self.used[model] - 1)   # a refused request used none of the day's quota
                    n = self.strikes[model] = self.strikes.get(model, 0) + 1
                    if n >= 3:   # rest this model; the next model or reader takes over meanwhile
                        self.strikes[model] = 0
                        self.cool[model] = time.monotonic() + self.cooldown_seconds
                        log.info("gemini %s: still rate limited; resting it for %.0fs", model, self.cooldown_seconds)
                    else:
                        delay = min(_retry_delay(err) or 20.0, 60.0)
                        log.info("gemini %s: per-minute limit, waiting %.0fs", model, delay)
                        self.sleep(delay)
                continue
            if r.status_code in (404,) or (r.status_code == 400 and "model" in err.get("message", "").lower()
                                            and "not found" in err.get("message", "").lower()):
                log.warning("gemini model %s unavailable (%s); dropping it", model, err.get("message"))
                self.dead.add(model)
                continue
            if r.status_code == 400 and self.schema_mode == "json_schema" and not _is_gemma(model):
                log.warning("gemini rejected the schema (%s); switching to prompt-only JSON", err.get("message"))
                self.schema_mode = "prompt"
                continue
            if r.status_code in (403,) and "api key" in err.get("message", "").lower():
                log.error("gemini: API key rejected: %s", err.get("message"))
                self.dead.update(self.models)
                raise QuotaExhausted()
            if r.status_code >= 500:
                self.sleep(15)
                continue
            return f"http {r.status_code}: {err.get('message', '')[:150]}", []

    @staticmethod
    def _parse(data: dict) -> tuple[str, list]:
        if (data.get("promptFeedback") or {}).get("blockReason"):
            return "blocked", []
        cands = data.get("candidates") or []
        if not cands:
            return "no answer", []
        c = cands[0]
        if c.get("finishReason") in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION"):
            return "blocked", []
        text = "".join(p.get("text", "") for p in (c.get("content") or {}).get("parts", [])
                       if not p.get("thought"))
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
        if not text.startswith(("{", "[")) and "{" in text:   # Gemma may add a line before the JSON
            text = text[text.index("{"):text.rindex("}") + 1]
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            return ("truncated answer" if c.get("finishReason") == "MAX_TOKENS" else "unreadable answer"), []
        results = obj.get("results") if isinstance(obj, dict) else obj
        return ("ok", results) if isinstance(results, list) else ("unreadable answer", [])


def _is_gemma(model: str) -> bool:
    return model.startswith("gemma")


def _error(r: requests.Response) -> dict:
    try:
        return (r.json() or {}).get("error") or {}
    except ValueError:
        return {"message": r.text[:300]}


def _is_daily(err: dict) -> bool:
    for d in err.get("details") or []:
        for v in d.get("violations") or []:
            if "perday" in (v.get("quotaId") or "").lower().replace("_", ""):
                return True
    msg = (err.get("message") or "").lower()
    return "per day" in msg or "perday" in msg.replace(" ", "")


def _retry_delay(err: dict) -> Optional[float]:
    for d in err.get("details") or []:
        rd = d.get("retryDelay")
        if rd:
            m = re.match(r"([\d.]+)s", rd)
            if m:
                return float(m.group(1)) + 1
    return None


def list_models(api_key: Optional[str] = None) -> list[str]:
    """Model ids this key can call with generateContent (used by `python -m dealfinder.probe --ai`)."""
    key = api_key or os.environ["GEMINI_API_KEY"]
    out, token = [], None
    while True:
        r = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                         params={"pageSize": 200, **({"pageToken": token} if token else {})},
                         headers={"x-goog-api-key": key}, timeout=30)
        r.raise_for_status()
        d = r.json()
        out += [m["name"].split("/", 1)[-1] for m in d.get("models", [])
                if "generateContent" in m.get("supportedGenerationMethods", [])]
        token = d.get("nextPageToken")
        if not token:
            return out
