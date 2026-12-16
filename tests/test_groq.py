"""Groq backup reader and the Gemini -> Groq fallback (offline)."""
import json

from dealfinder.groq import FallbackExtractor, GroqExtractor, MistralExtractor, OpenRouterExtractor, CloudflareExtractor
from tests.test_free_direct import answer as gemini_answer, items, rec, FakeSession


class Resp:
    def __init__(self, status, body, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}
        self.text = json.dumps(body)

    def json(self):
        return self._body


def ok(results):
    return Resp(200, {"choices": [{"finish_reason": "stop",
                                   "message": {"content": json.dumps({"results": results})}}]})


def groq(responses, **kw):
    s = FakeSession(responses)
    return GroqExtractor(["g1", "g2"], api_key="k", session=s, sleep=lambda x: None, min_interval=0, **kw), s


def test_groq_maps_ids_and_splits_into_small_batches():
    ex, s = groq([ok([rec(1), rec(2)]), ok([rec(1)])], batch_size=2)
    out = ex.extract_batch(items(3))
    assert [r.key for r in out] == ["t:0", "t:1", "t:2"] and all(r.data for r in out)
    assert len(s.bodies) == 2
    b = s.bodies[0]
    assert b["response_format"]["type"] == "json_schema" and b["messages"][1]["content"].count("=== Listing id=") == 2
    assert s.urls[0] == "https://api.groq.com/openai/v1/chat/completions"


def test_groq_daily_limit_moves_to_next_model_then_stops():
    daily = Resp(429, {"error": {"message": "Rate limit reached on tokens per day (TPD): Limit 200000"}})
    ex, s = groq([daily, ok([rec(1)]), daily])
    assert ex.extract_batch(items(1))[0].data
    assert s.bodies[0]["model"] == "g1" and s.bodies[1]["model"] == "g2"
    out = ex.extract_batch(items(1))
    assert out[0].data is None and out[0].error == "ai quota used up for today" and ex.exhausted


def test_groq_per_minute_limit_waits_and_retries():
    waits = []
    rpm = Resp(429, {"error": {"message": "Rate limit reached on tokens per minute (TPM)"}}, {"retry-after": "12"})
    s = FakeSession([rpm, ok([rec(1)])])
    ex = GroqExtractor(["g1"], api_key="k", session=s, sleep=waits.append, min_interval=0)
    assert ex.extract_batch(items(1))[0].data and 13.0 in waits


def test_groq_bad_key_stops_cleanly():
    ex, _ = groq([Resp(401, {"error": {"message": "Invalid API Key"}})])
    out = ex.extract_batch(items(1))
    assert out[0].data is None and ex.exhausted


def test_groq_schema_rejected_falls_back_to_prompt_json():
    ex, s = groq([Resp(400, {"error": {"message": "schema not supported"}}), ok([rec(1)])])
    assert ex.extract_batch(items(1))[0].data
    assert s.bodies[1]["response_format"] == {"type": "json_object"}


def test_fallback_sends_only_unread_listings_to_groq():
    from dealfinder.gemini import GeminiExtractor
    daily = Resp(429, {"error": {"code": 429, "message": "quota", "details": [
        {"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]}})
    gs = FakeSession([gemini_answer([rec(1)]), daily])          # model 1 reads the batch, then its day ends
    g = GeminiExtractor(["m1"], api_key="k", session=gs, sleep=lambda x: None, min_interval=0, batch_size=8)
    q, qs = groq([ok([rec(1)])])
    fb = FallbackExtractor([g, q])
    first = fb.extract_batch(items(1))
    assert first[0].data and not fb.exhausted and not qs.bodies
    second = fb.extract_batch(items(1))                          # Gemini is out; Groq reads it
    assert second[0].data and len(qs.bodies) == 1
    assert fb.batch_size == 8


def test_fallback_not_used_without_key(monkeypatch):
    from dealfinder import config as C
    from dealfinder.main import make_extractor

    def load_config():
        cfg = C.load_config()
        cfg.settings.setdefault("ai", {})["parallel_readers"] = False
        return cfg
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    assert type(make_extractor(load_config())).__name__ == "GeminiExtractor"
    monkeypatch.setenv("GROQ_API_KEY", "y")
    assert [type(r).__name__ for r in make_extractor(load_config()).readers] == ["GeminiExtractor", "GroqExtractor"]
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "t")   # needs the account id too
    assert len(make_extractor(load_config()).readers) == 2
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct123")
    assert [type(r).__name__ for r in make_extractor(load_config()).readers] == [
        "GeminiExtractor", "CloudflareExtractor", "GroqExtractor"]
    monkeypatch.setenv("MISTRAL_API_KEY", "z")
    assert [type(r).__name__ for r in make_extractor(load_config()).readers] == [
        "GeminiExtractor", "CloudflareExtractor", "MistralExtractor", "GroqExtractor"]
    monkeypatch.setenv("OPENROUTER_API_KEY", "w")
    assert [type(r).__name__ for r in make_extractor(load_config()).readers] == [
        "GeminiExtractor", "CloudflareExtractor", "MistralExtractor", "OpenRouterExtractor", "GroqExtractor"]


def test_mistral_uses_its_own_url_and_stops_when_plan_refuses():
    s = FakeSession([ok([rec(1)]), Resp(402, {"message": "payment required"})])
    ex = MistralExtractor(["mistral-small-latest"], api_key="k", session=s, sleep=lambda x: None, min_interval=0)
    assert ex.extract_batch(items(1))[0].data
    assert s.urls[0] == "https://api.mistral.ai/v1/chat/completions" and "max_tokens" in s.bodies[0]
    assert ex.extract_batch(items(1))[0].data is None and ex.exhausted


def test_openrouter_uses_prompt_json_and_schema_error_does_not_drop_the_model():
    s = FakeSession([ok([rec(1)])])
    ex = OpenRouterExtractor(["a:free"], api_key="k", session=s, sleep=lambda x: None, min_interval=0)
    assert ex.extract_batch(items(1))[0].data
    assert s.urls[0] == "https://openrouter.ai/api/v1/chat/completions" and s.bodies[0]["response_format"] == {"type": "json_object"}
    s2 = FakeSession([Resp(400, {"error": {"message": "this model does not support response_format json_schema"}}), ok([rec(1)])])
    g = GroqExtractor(["m"], api_key="k", session=s2, sleep=lambda x: None, min_interval=0)
    assert g.extract_batch(items(1))[0].data and "m" not in g.dead


def test_cloudflare_url_plain_json_and_daily_allocation():
    daily = Resp(429, {"errors": [{"code": 4006, "message": "you have used up your daily free allocation of 10,000 neurons"}],
                       "error": {"message": "you have used up your daily free allocation of 10,000 neurons"}})
    s = FakeSession([ok([rec(1)]), daily, daily])
    ex = CloudflareExtractor(["m1", "m2"], account_id="acct123", api_key="k", session=s, sleep=lambda x: None, min_interval=0)
    assert ex.extract_batch(items(1))[0].data
    assert s.urls[0] == "https://api.cloudflare.com/client/v4/accounts/acct123/ai/v1/chat/completions"
    assert "response_format" not in s.bodies[0] and "JSON Schema" in s.bodies[0]["messages"][0]["content"]
    out = ex.extract_batch(items(1))
    assert out[0].data is None and ex.exhausted


def test_fallback_counts_reads_per_reader_and_email_footer():
    from dealfinder.report import render_email
    q1 = GroqExtractor(["g"], api_key="k", session=FakeSession([ok([rec(1)])]), sleep=lambda x: None, min_interval=0)
    q2 = GroqExtractor(["x"], api_key="k", session=FakeSession([ok([rec(1)])]), sleep=lambda x: None, min_interval=0)
    q1.label, q2.label = "alpha", "beta"
    q1.max_requests_per_model = 1
    fb = FallbackExtractor([q1, q2])
    fb.extract_batch(items(1))
    fb.extract_batch(items(1))
    assert fb.counts == {"alpha": 1, "beta": 1}
    _, body = render_email([], None, {"ai_by_reader": {"gemini": 7200, "groq": 40}, "ai_backlog": 1234, "run_minutes": 185})
    assert "Gemini 7,200" in body and "Groq 40" in body and "Left unread: 1,234" in body and "185 min" in body
    assert "Run time" not in render_email([], None)[1]


def test_repeated_per_minute_429_rests_model_and_next_reader_takes_over():
    busy = Resp(429, {"error": {"message": "Provider returned error: temporarily rate-limited upstream"}})
    a = GroqExtractor(["m1"], api_key="k", session=FakeSession([busy] * 3), sleep=lambda x: None, min_interval=0)
    a.label = "openrouter"
    b = GroqExtractor(["m2"], api_key="k", session=FakeSession([ok([rec(1)])]), sleep=lambda x: None, min_interval=0)
    b.label = "groq"
    fb = FallbackExtractor([a, b], sleep=lambda x: None)
    out = fb.extract_batch(items(1))
    assert out[0].data and fb.counts == {"groq": 1}
    assert not a.exhausted and a.retry_in() > 0          # resting, not finished for the day


def test_all_readers_resting_waits_then_reads():
    busy = Resp(429, {"error": {"message": "slow down"}})
    waits = []
    a = GroqExtractor(["m1"], api_key="k", session=FakeSession([busy] * 3 + [ok([rec(1)])]),
                      sleep=lambda x: None, min_interval=0)
    a.cooldown_seconds = 30
    fb = FallbackExtractor([a], sleep=waits.append)
    fb.max_rounds = 3
    # a rests after 3 strikes; the fallback waits for it and tries again
    import dealfinder.groq as g
    t = [1000.0]
    g.time = type("T", (), {"monotonic": staticmethod(lambda: t[0]), "sleep": staticmethod(lambda x: None)})
    fb.sleep = lambda w: (waits.append(w), t.__setitem__(0, t[0] + w + 1))
    try:
        out = fb.extract_batch(items(1))
    finally:
        import time as real
        g.time = real
    assert out[0].data and waits and not fb.exhausted


def test_openai_stops_on_used_up_credit_and_on_its_caps():
    from dealfinder.groq import OpenAIExtractor
    out_of_credit = Resp(429, {"error": {"message": "You exceeded your current quota, please check your plan and "
                                                    "billing details.", "code": "insufficient_quota"}})
    s = FakeSession([out_of_credit])
    ex = OpenAIExtractor(["m"], api_key="k", session=s, sleep=lambda x: None, min_interval=0)
    assert ex.extract_batch(items(1))[0].data is None and ex.exhausted and len(s.bodies) == 1

    big = ok([rec(1)])
    big._body["usage"] = {"prompt_tokens": 2_000_000, "completion_tokens": 0}   # $0.20 at $0.10 per million
    s = FakeSession([big, ok([rec(1)])])
    ex = OpenAIExtractor(["m"], api_key="k", session=s, sleep=lambda x: None, min_interval=0, run_cap_usd=0.15)
    assert ex.extract_batch(items(1))[0].data and ex.exhausted and abs(ex.cost_usd() - 0.2) < 1e-9
    assert ex.extract_batch(items(1))[0].data is None and len(s.bodies) == 1
    ex2 = OpenAIExtractor(["m"], api_key="k", session=FakeSession([]), sleep=lambda x: None, month_cap_usd=5)
    ex2.month_spent_usd = 5.0
    assert ex2.exhausted


def test_upstream_busy_free_model_moves_on_without_waiting():
    waits = []
    busy = Resp(429, {"error": {"message": "Provider returned error",
                                "metadata": {"raw": "x:free is temporarily rate-limited upstream."}}})
    s = FakeSession([busy, ok([rec(1)])])
    ex = OpenRouterExtractor(["a:free", "b:free"], api_key="k", session=s, sleep=waits.append, min_interval=0)
    assert ex.extract_batch(items(1))[0].data and s.bodies[1]["model"] == "b:free" and not waits


def test_groq_billing_link_in_minute_limit_is_not_used_up_credit():
    rpm = Resp(429, {"error": {"message": "Rate limit reached on tokens per minute (TPM). Need more tokens? "
                                          "Upgrade at https://console.groq.com/settings/billing"}})
    ex, s = groq([rpm, ok([rec(1)])])
    assert ex.extract_batch(items(1))[0].data and not ex.exhausted


def test_gemma_on_gemini_key_gets_json_in_prompt_and_takes_turns():
    from dealfinder.gemini import GeminiExtractor
    g = GeminiExtractor(["gemini-x", "gemma-4-31b-it", "gemma-4-26b-a4b-it"], api_key="k", sleep=lambda s: None)
    b = g._body("listing text", 2, "gemma-4-31b-it")
    assert "systemInstruction" not in b and "responseMimeType" not in b["generationConfig"]
    assert "JSON Schema" in b["contents"][0]["parts"][0]["text"]
    assert "responseMimeType" in g._body("x", 2, "gemini-x")["generationConfig"]
    g.dead.add("gemini-x")
    first = g._model(); g._pace(first)
    assert g._model() != first          # the other Gemma model goes while the first waits out its gap
    ok, res = g._parse({"candidates": [{"content": {"parts": [{"text": 'Here it is:\n{"results": []}'}]}}]})
    assert ok == "ok"


def test_parallel_readers_make_lanes(monkeypatch):
    from dealfinder.config import load_config
    from dealfinder.main import Lanes, make_extractor
    for k in ("GROQ_API_KEY", "MISTRAL_API_KEY", "OPENROUTER_API_KEY", "CLOUDFLARE_API_TOKEN", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    monkeypatch.setenv("GROQ_API_KEY", "y")
    ex = make_extractor(load_config())
    assert isinstance(ex, Lanes)
    assert [getattr(l, "label", "") for l in ex.lanes][-1] == "groq"
    assert "gemini" in [getattr(l, "label", "") for l in ex.lanes]
