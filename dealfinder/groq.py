"""Backup AI readers (Groq, Mistral) used only after Gemini's daily quota is used up.

Groq's free tier is small (per model about 8,000 tokens a minute and 200,000 a day), so this
reader sends small batches, paces its requests, and gives each model's daily allowance up as
soon as Groq says it is spent. It adds a few hundred listings a day at most; Gemini does the
bulk of the reading. Without GROQ_API_KEY it is simply not used."""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, Optional

import requests

from .extract import SYSTEM, ExtractionResult, listing_prompt
from .gemini import BATCH_RULES, batch_schema
from .models import Listing

log = logging.getLogger(__name__)

API = "https://api.groq.com/openai/v1/chat/completions"

QUOTA = "ai quota used up for today"
BUSY = "ai rate limited"
HAND_ON = {QUOTA, BUSY}   # errors that mean "this reader could not do it; let the next one try"


class GroqExtractor:
    """Reader for any OpenAI-style chat API; Groq by default (see MistralExtractor)."""

    label, key_env, api_url, token_param = "groq", "GROQ_API_KEY", API, "max_completion_tokens"
    start_mode = "json_schema"   # "prompt" for services whose models mostly lack schema support

    def __init__(self, models: list[str], *, batch_size: int = 4, char_limit: int = 1200,
                 max_requests_per_model: int = 35, min_interval: float = 45.0,
                 api_key: Optional[str] = None, session: Optional[requests.Session] = None,
                 sleep=time.sleep):
        self.api_key = api_key or os.environ[self.key_env]
        self.models = list(models)
        self.batch_size = max(1, int(batch_size))
        self.char_limit = char_limit
        self.max_requests_per_model = max_requests_per_model
        self.min_interval = min_interval
        self.session = session or requests.Session()
        self.sleep = sleep
        self.used: dict[str, int] = {m: 0 for m in self.models}
        self.dead: set[str] = set()
        self.cool: dict[str, float] = {}      # model -> time.monotonic() until which it is resting after repeated 429s
        self.strikes: dict[str, int] = {}     # consecutive per-minute 429s per model
        self.cooldown_seconds = 150.0
        self.schema_mode = self.start_mode   # falls back to "prompt" if Groq rejects the schema
        self._schema = batch_schema()
        self._last = 0.0
        self.requests = 0
        self.failed_batches = 0
        self.extra_body: dict[str, Any] = {}
        self.tokens_per_listing, self.tokens_base = 700, 1500   # answer room; more for models that think first

    @property
    def exhausted(self) -> bool:
        """Finished for today: every model is used up or refused, or the service keeps failing.
        A model that is only resting after rate limits does not count; it comes back."""
        return not self._alive() or self.failed_batches >= 3

    def retry_in(self) -> float:
        """Seconds until a resting model can be used again (0 if one is usable now or none is resting)."""
        if self._model() is not None:
            return 0.0
        now = time.monotonic()
        waits = [self.cool[m] - now for m in self._alive() if m in self.cool]
        return max(0.0, min(waits)) if waits else 0.0

    def cost_usd(self) -> float:
        return 0.0

    def extract_batch(self, items: list[tuple[str, Listing]]) -> list[ExtractionResult]:
        out: list[ExtractionResult] = []
        for i in range(0, len(items), self.batch_size):
            out.extend(self._extract_group(items[i:i + self.batch_size]))
        return out

    # ---------------------------------------------------------- internals
    def _extract_group(self, items: list[tuple[str, Listing]]) -> list[ExtractionResult]:
        if self.exhausted:
            return [ExtractionResult(k, None, QUOTA) for k, _ in items]
        ids = {str(i + 1): key for i, (key, _) in enumerate(items)}
        prompt = "\n\n".join(f"=== Listing id={i + 1} ===\n{listing_prompt(l, self.char_limit)}"
                             for i, (_, l) in enumerate(items))
        status, results = self._call(prompt, len(items))
        if status == "quota":
            return [ExtractionResult(k, None, QUOTA) for k, _ in items]
        if status == "rate_limited":
            return [ExtractionResult(k, None, BUSY) for k, _ in items]
        if status != "ok":
            self.failed_batches += 1
            log.warning("%s: batch of %d not read (%s)%s", self.label, len(items), status,
                        "; stopping it for today" if self.failed_batches >= 3 else "")
            return [ExtractionResult(k, None, f"api error: {status}") for k, _ in items]
        self.failed_batches = 0
        by_id = {}
        for r in results:
            if isinstance(r, dict) and str(r.get("id")) in ids and "is_relevant" in r:
                by_id[str(r.pop("id"))] = r
        if len(by_id) < len(ids):
            log.info("%s: answer covered %d of %d listings", self.label, len(by_id), len(ids))
        return [ExtractionResult(key, by_id.get(i), None if i in by_id else "missing from AI answer")
                for i, key in ids.items()]

    def _alive(self) -> list[str]:
        return [m for m in self.models if m not in self.dead and self.used[m] < self.max_requests_per_model]

    def _model(self) -> Optional[str]:
        now = time.monotonic()
        for m in self._alive():
            if self.cool.get(m, 0.0) <= now:
                return m
        return None

    def _rate_limited(self, model: str, wait: float) -> None:
        """A per-minute 429: wait a little; after three in a row rest this model so the next reader gets the work."""
        self.used[model] = max(0, self.used[model] - 1)   # a refused request used none of the day's allowance
        n = self.strikes[model] = self.strikes.get(model, 0) + 1
        if n >= 3:
            self.strikes[model] = 0
            self.cool[model] = time.monotonic() + self.cooldown_seconds
            log.info("%s %s: still rate limited; resting it for %.0fs and moving on", self.label, model, self.cooldown_seconds)
        else:
            log.info("%s %s: per-minute limit, waiting %.0fs", self.label, model, wait)
            self.sleep(wait)

    def _pace(self) -> None:
        wait = self._last + self.min_interval - time.monotonic()
        if wait > 0:
            self.sleep(wait)
        self._last = time.monotonic()

    def _body(self, model: str, prompt: str, n: int) -> dict:
        system = f"{SYSTEM}\n\n{BATCH_RULES}"
        body: dict[str, Any] = {"model": model, "temperature": 0, self.token_param: self.tokens_per_listing * n + self.tokens_base}
        if "gpt-oss" in model:
            body["reasoning_effort"] = "low"
        body.update(self.extra_body)
        if self.schema_mode == "json_schema":
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": "listings", "schema": self._schema}}
        else:
            if self.schema_mode == "prompt":
                body["response_format"] = {"type": "json_object"}
            system += "\n\nAnswer with JSON matching this JSON Schema:\n" + json.dumps(self._schema)
        body["messages"] = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        return body

    def _call(self, prompt: str, n: int) -> tuple[str, list]:
        attempts = 0
        while True:
            model = self._model()
            if model is None:
                return ("rate_limited" if self._alive() else "quota"), []
            attempts += 1
            if attempts > 6:
                return "too many retries", []
            self._pace()
            self.used[model] += 1
            self.requests += 1
            try:
                r = self.session.post(self.api_url, json=self._body(model, prompt, n), timeout=120,
                                      headers={"Authorization": f"Bearer {self.api_key}"})
            except requests.RequestException as e:
                log.warning("%s network error: %s", self.label, e)
                self.sleep(10)
                continue
            if r.status_code == 200:
                self.strikes[model] = 0
                return self._parse(r.json())
            msg = _message(r)
            if "daily free allocation" in msg.lower():   # Cloudflare: the day's free neurons are used up
                log.info("%s %s: free quota used up; trying next model", self.label, model)
                self.dead.add(model)
                continue
            low = msg.lower() + " " + r.text[:600].lower()
            if r.status_code in (402, 429) and any(w in low for w in ("insufficient_quota", "credit_balance",
                                                                       "exceeded your current quota", "billing_hard_limit")):
                log.info("%s: credit used up or billing needed; stopping it for today", self.label)
                self.dead.update(self.models)
                return "quota", []
            if r.status_code == 429 and "upstream" in low:
                # A free model that is busy for everyone (OpenRouter's shared pool): try the next model now
                # instead of waiting; this one rests a while.
                self.used[model] = max(0, self.used[model] - 1)
                self.cool[model] = time.monotonic() + self.cooldown_seconds
                log.info("%s %s: busy for all users right now; trying the next model", self.label, model)
                continue
            if r.status_code == 429:
                if any(w in low for w in ("per day", "per-day", "(tpd)", "(rpd)", "per month", "monthly", "quota exceeded")):
                    log.info("%s %s: free quota used up; trying next model", self.label, model)
                    self.dead.add(model)
                else:
                    self._rate_limited(model, min(_retry_after(r) or 20.0, 45.0))
                continue
            if r.status_code in (401, 402, 403):
                log.error("%s: key or plan refused (%s): %s", self.label, r.status_code, msg[:150])
                self.dead.update(self.models)
                return "quota", []
            gone = any(w in msg.lower() for w in ("not found", "does not exist", "unavailable", "no endpoints"))
            if r.status_code == 404 or (r.status_code == 400 and gone):
                log.warning("%s model %s unavailable (%s); dropping it", self.label, model, msg[:150])
                self.dead.add(model)
                continue
            if r.status_code == 400 and self.schema_mode in ("json_schema", "prompt"):
                nxt = "prompt" if self.schema_mode == "json_schema" else "plain"
                log.warning("%s rejected the %s request (%s); trying %s", self.label, self.schema_mode, msg[:150], nxt)
                self.schema_mode = nxt
                continue
            if r.status_code >= 500:
                self.used[model] = max(0, self.used[model] - 1)
                self._rate_limited(model, 15.0)   # a flaky provider is treated like a busy one
                continue
            return f"http {r.status_code}: {msg[:150]}", []

    @staticmethod
    def _parse(data: dict) -> tuple[str, list]:
        choices = data.get("choices") or []
        if not choices:
            return "no answer", []
        c = choices[0]
        text = ((c.get("message") or {}).get("content") or "").strip()
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            return ("truncated answer" if c.get("finish_reason") == "length" else "unreadable answer"), []
        results = obj.get("results") if isinstance(obj, dict) else obj
        return ("ok", results) if isinstance(results, list) else ("unreadable answer", [])


class MistralExtractor(GroqExtractor):
    """Mistral's API is the same style. Limits for a free key are only shown in Mistral's admin panel, so
    this paces conservatively and gives up on any refusal (bad key, no API access on the plan, payment needed)."""

    label, key_env = "mistral", "MISTRAL_API_KEY"
    api_url, token_param = "https://api.mistral.ai/v1/chat/completions", "max_tokens"


class CloudflareExtractor(GroqExtractor):
    """Cloudflare Workers AI: 10,000 free 'neurons' a day shared by every model (no card needed, no data kept).
    Needs two values, the account id and an API token; the models are asked for plain JSON in the prompt."""

    label, key_env, start_mode = "cloudflare", "CLOUDFLARE_API_TOKEN", "plain"
    also_env = ("CLOUDFLARE_ACCOUNT_ID",)
    token_param = "max_tokens"

    def __init__(self, models, *, account_id: Optional[str] = None, **kw):
        super().__init__(models, **kw)
        acct = account_id or os.environ["CLOUDFLARE_ACCOUNT_ID"]
        self.api_url = f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/v1/chat/completions"


class OpenRouterExtractor(GroqExtractor):
    """OpenRouter's ':free' models. One account's free allowance is shared by all of them: 50 requests a day and
    20 a minute until $10 of credits has ever been bought (never needed here)."""

    label, key_env, start_mode = "openrouter", "OPENROUTER_API_KEY", "prompt"
    api_url, token_param = "https://openrouter.ai/api/v1/chat/completions", "max_tokens"


class OpenAIExtractor(GroqExtractor):
    """OpenAI's API, paid from monthly API credit (for example the credit that comes with ChatGPT Pro).
    Used only when OPENAI_API_KEY is set. Two spending caps keep it inside the credit: one per run and one per
    calendar month (the month's spend so far is kept in the database). Any 'out of credit' or billing answer stops
    it for the day; it never retries those."""

    label, key_env, api_url, token_param = "openai", "OPENAI_API_KEY", "https://api.openai.com/v1/chat/completions", "max_completion_tokens"
    start_mode = "json_schema"

    def __init__(self, models, *, price_in: float = 0.10, price_out: float = 0.50, run_cap_usd: float = 1.0,
                 month_cap_usd: float = 20.0, **kw):
        super().__init__(models, **kw)
        self.price_in, self.price_out = price_in, price_out   # USD per million tokens
        self.run_cap_usd, self.month_cap_usd = run_cap_usd, month_cap_usd
        self.spent_usd = 0.0          # this run
        self.month_spent_usd = 0.0    # earlier runs this month (set from the database by main)

    @property
    def exhausted(self) -> bool:
        if self.spent_usd >= self.run_cap_usd or self.month_spent_usd + self.spent_usd >= self.month_cap_usd:
            return True
        return super().exhausted

    def _model(self):
        return None if self.exhausted else super()._model()

    def cost_usd(self) -> float:
        return round(self.spent_usd, 4)

    def _parse(self, data: dict):
        u = data.get("usage") or {}
        self.spent_usd += (u.get("prompt_tokens", 0) * self.price_in + u.get("completion_tokens", 0) * self.price_out) / 1e6
        return GroqExtractor._parse(data)


class FallbackExtractor:
    """Reads with the first reader; whatever it could not read (daily quota used up, rate limited, or an API
    error) goes to the next reader. If every reader is only resting after rate limits, waits for the first one
    to come back instead of giving up, so a busy minute does not end the day's reading."""

    max_rounds = 3

    def __init__(self, readers: list, sleep=time.sleep):
        self.readers = readers
        self.batch_size = readers[0].batch_size
        self.counts: dict[str, int] = {}   # listings each reader read successfully
        self.sleep = sleep
        self.dry_batches = 0               # consecutive batches in which nothing could be read

    @property
    def exhausted(self) -> bool:
        return all(r.exhausted for r in self.readers) or self.dry_batches >= 4

    @property
    def requests(self) -> int:
        return sum(getattr(r, "requests", 0) or 0 for r in self.readers)

    def cost_usd(self) -> float:
        return sum(r.cost_usd() for r in self.readers)

    def _resting(self) -> float:
        waits = [w for r in self.readers if not r.exhausted and (w := getattr(r, "retry_in", lambda: 0.0)()) > 0]
        return min(waits) if waits else 0.0

    def extract_batch(self, items):
        results = {}
        todo = list(items)
        for round_no in range(self.max_rounds):
            for reader in self.readers:
                if not todo:
                    break
                if reader.exhausted:
                    continue
                leftover = []
                label = getattr(reader, "label", "gemini")
                for res, item in zip(reader.extract_batch(todo), todo):
                    if res.data is None and res.error != "model declined":
                        leftover.append(item)
                        results[res.key] = res        # keep the reason in case nobody can read it
                    else:
                        if res.data is not None:
                            self.counts[label] = self.counts.get(label, 0) + 1
                        results[res.key] = res
                todo = leftover
            wait = self._resting() if todo else 0.0
            if not todo or wait <= 0 or round_no == self.max_rounds - 1:
                break
            self.sleep(min(wait + 1, 150.0))
        for key, _ in todo:   # nobody could read these just now
            results.setdefault(key, ExtractionResult(key, None, QUOTA))
        done = sum(1 for r in results.values() if r.data is not None)
        self.dry_batches = 0 if done else self.dry_batches + 1
        return [results[key] for key, _ in items]


def _message(r: requests.Response) -> str:
    try:
        e = r.json().get("error")
        return (e.get("message") if isinstance(e, dict) else str(e)) or ""
    except ValueError:
        return r.text[:300]


def _retry_after(r: requests.Response) -> Optional[float]:
    try:
        return float(r.headers.get("retry-after")) + 1
    except (TypeError, ValueError):
        return None
