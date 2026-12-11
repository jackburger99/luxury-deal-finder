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
        self.schema_mode = self.start_mode   # falls back to "prompt" if Groq rejects the schema
        self._schema = batch_schema()
        self._last = 0.0
        self.requests = 0
        self.failed_batches = 0

    @property
    def exhausted(self) -> bool:
        return self._model() is None or self.failed_batches >= 3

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
            return [ExtractionResult(k, None, "ai quota used up for today") for k, _ in items]
        ids = {str(i + 1): key for i, (key, _) in enumerate(items)}
        prompt = "\n\n".join(f"=== Listing id={i + 1} ===\n{listing_prompt(l, self.char_limit)}"
                             for i, (_, l) in enumerate(items))
        status, results = self._call(prompt, len(items))
        if status == "quota":
            return [ExtractionResult(k, None, "ai quota used up for today") for k, _ in items]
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

    def _model(self) -> Optional[str]:
        for m in self.models:
            if m not in self.dead and self.used[m] < self.max_requests_per_model:
                return m
        return None

    def _pace(self) -> None:
        wait = self._last + self.min_interval - time.monotonic()
        if wait > 0:
            self.sleep(wait)
        self._last = time.monotonic()

    def _body(self, model: str, prompt: str, n: int) -> dict:
        system = f"{SYSTEM}\n\n{BATCH_RULES}"
        body: dict[str, Any] = {"model": model, "temperature": 0, self.token_param: 700 * n + 1500}
        if model.startswith("openai/gpt-oss"):
            body["reasoning_effort"] = "low"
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
                return "quota", []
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
                return self._parse(r.json())
            msg = _message(r)
            if "daily free allocation" in msg.lower():   # Cloudflare: the day's free neurons are used up
                log.info("%s %s: free quota used up; trying next model", self.label, model)
                self.dead.add(model)
                continue
            if r.status_code == 429:
                low = msg.lower()
                if any(w in low for w in ("per day", "(tpd)", "(rpd)", "per month", "monthly", "quota exceeded")):
                    log.info("%s %s: free quota used up; trying next model", self.label, model)
                    self.dead.add(model)
                else:
                    delay = min(_retry_after(r) or 30.0, 90.0)
                    log.info("%s %s: per-minute limit, waiting %.0fs", self.label, model, delay)
                    self.sleep(delay)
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
                self.sleep(15)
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


class FallbackExtractor:
    """Reads with the first reader; whatever it could not read because its daily quota ended goes to the next."""

    def __init__(self, readers: list):
        self.readers = readers
        self.batch_size = readers[0].batch_size
        self.counts: dict[str, int] = {}   # listings each reader read successfully

    @property
    def exhausted(self) -> bool:
        return all(r.exhausted for r in self.readers)

    @property
    def requests(self) -> int:
        return sum(getattr(r, "requests", 0) or 0 for r in self.readers)

    def cost_usd(self) -> float:
        return sum(r.cost_usd() for r in self.readers)

    def extract_batch(self, items):
        results = {}
        todo = list(items)
        for reader in self.readers:
            if not todo or reader.exhausted:
                continue
            leftover = []
            label = getattr(reader, "label", "gemini")
            for res, item in zip(reader.extract_batch(todo), todo):
                if res.data is None and res.error == "ai quota used up for today":
                    leftover.append(item)
                elif res.data is not None:
                    self.counts[label] = self.counts.get(label, 0) + 1
                results[res.key] = res
            todo = leftover
        for key, _ in todo:   # nobody could read these today
            results[key] = ExtractionResult(key, None, "ai quota used up for today")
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
