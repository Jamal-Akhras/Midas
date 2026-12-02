"""Cached prompt tokens: OpenAI bills them at a lower rate, reports them in
usage.prompt_tokens_details.cached_tokens, and counts them inside
prompt_tokens. Midas must read them and price them, or its cost ledger
overstates every cache hit (and raises false gateway divergence alerts)."""

import json

import httpx
import pytest
import yaml
from pydantic import BaseModel
from sqlalchemy import select

from midas.config import settings
from midas.models import AuditEvent, CostEvent, ModelCall
from midas.pipeline.runner import SpendLimitError, check_daily_spend
from midas.providers import openai_provider
from midas.providers.base import ModelResponse
from midas.providers.router import ROUTING_PATH, ModelRouter
from tests.conftest import FakeProvider


class Out(BaseModel):
    answer: str


_dumps = json.dumps
GOOD = json.dumps({"answer": "yes"})


class UsageProvider(FakeProvider):
    """Scripted provider reporting fixed usage and an optional gateway charge."""

    def __init__(self, name, *, tin, cached, tout, charge=None):
        super().__init__(name, [GOOD])
        self.usage = (tin, cached, tout)
        self.charge = charge

    def complete(self, **kw) -> ModelResponse:
        resp = super().complete(**kw)
        resp.tokens_in, resp.cached_tokens_in, resp.tokens_out = self.usage
        resp.gateway_cost_usd = self.charge
        return resp


def _run(db, provider, *, routing_path=ROUTING_PATH):
    # only openai is registered, so gpt-4o is the candidate that gets used
    router = ModelRouter(providers={"openai": provider}, routing_path=routing_path)
    router.run(db, task_type="deep_research", output_schema=Out, system_prompt="s", user_prompt="u")
    return db.scalars(select(CostEvent)).one()


def _divergences(db):
    return db.scalars(select(AuditEvent).where(AuditEvent.event_type == "cost.divergence")).all()


def _parse(monkeypatch, usage: dict) -> ModelResponse:
    monkeypatch.setattr(settings, "openai_api_key", "k")
    body = {"choices": [{"message": {"content": "{}"}}], "usage": usage}

    def fake_post(url, *, json=None, timeout=None, headers=None):  # noqa: A002
        return httpx.Response(
            200, content=_dumps(body).encode(), request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(openai_provider.httpx, "post", fake_post)
    return openai_provider.OpenAIProvider().complete(
        model="gpt-4o", system_prompt="s", messages=[{"role": "user", "content": "u"}]
    )


# ---------- provider ----------


def test_provider_reads_cached_tokens_and_keeps_prompt_tokens_whole(monkeypatch):
    resp = _parse(
        monkeypatch,
        {
            "prompt_tokens": 2728,
            "completion_tokens": 28,
            "prompt_tokens_details": {"cached_tokens": 2560},
        },
    )
    assert resp.tokens_in == 2728
    assert resp.cached_tokens_in == 2560


@pytest.mark.parametrize(
    "usage, expected",
    [
        ({"prompt_tokens": 100, "completion_tokens": 1}, 0),
        ({"prompt_tokens": 100, "prompt_tokens_details": None}, 0),
        ({"prompt_tokens": 100, "prompt_tokens_details": {}}, 0),
        ({"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": None}}, 0),
        ({"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": "lots"}}, 0),
        ({"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": True}}, 0),
        ({"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": -5}}, 0),
        ({"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 900}}, 100),
        ({"prompt_tokens": 100, "prompt_tokens_details": "x"}, 0),
        ({"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 40.0}}, 40),
    ],
)
def test_provider_treats_malformed_cached_tokens_as_zero_and_caps_at_prompt(
    monkeypatch, usage, expected
):
    assert _parse(monkeypatch, usage).cached_tokens_in == expected


def test_other_providers_default_to_no_cached_tokens():
    assert ModelResponse(provider="p", model="m", text="").cached_tokens_in == 0


# ---------- router pricing ----------


def test_the_observed_cache_hit_prices_to_the_gateway_figure_and_raises_no_divergence(db):
    provider = UsageProvider("openai", tin=2728, cached=2560, tout=28, charge=0.0039)
    event = _run(db, provider)
    assert event.cost_usd == pytest.approx(0.0039)
    assert event.tokens_in == 2728  # total prompt tokens, as the vendor calls them
    assert _divergences(db) == []


def test_the_first_uncached_call_is_unchanged(db):
    provider = UsageProvider("openai", tin=2728, cached=0, tout=19, charge=0.00701)
    event = _run(db, provider)
    assert event.cost_usd == pytest.approx(0.00701)
    assert _divergences(db) == []


def test_a_response_without_cache_details_prices_as_before(db):
    event = _run(db, FakeProvider("openai", [GOOD]))  # 100 in, no cached field set
    out = len(GOOD) // 4
    assert event.cost_usd == pytest.approx((100 * 2.50 + out * 10.00) / 1_000_000)


def test_a_model_without_price_cached_in_prices_cached_tokens_at_the_input_rate(db):
    # claude-sonnet-5-5 has no price_cached_in
    provider = UsageProvider("anthropic", tin=1000, cached=800, tout=10)
    router = ModelRouter(providers={"anthropic": provider})
    router.run(db, task_type="bull_case", output_schema=Out, system_prompt="s", user_prompt="u")
    event = db.scalars(select(CostEvent)).one()
    assert event.cost_usd == pytest.approx((1000 * 2.00 + 10 * 10.00) / 1_000_000)


@pytest.mark.parametrize("cached", [5000, -3])
def test_out_of_range_cached_count_never_goes_negative(db, cached):
    # a provider that hands the router a bad count: clamp, do not raise
    provider = UsageProvider("openai", tin=1000, cached=cached, tout=10)
    event = _run(db, provider)
    assert event.cost_usd > 0
    assert event.cost_usd <= (1000 * 2.50 + 10 * 10.00) / 1_000_000 + 1e-12


def test_the_cached_count_is_recorded_in_the_router_decision(db):
    _run(db, UsageProvider("openai", tin=2728, cached=2560, tout=28))
    call = db.scalars(select(ModelCall)).one()
    assert call.router_decision["cached_tokens_in"] == 2560


# ---------- routing file ----------


def test_the_routing_file_prices_cached_input_for_the_two_openai_models():
    models = yaml.safe_load(ROUTING_PATH.read_text())["models"]
    assert models["gpt-4o"]["price_cached_in"] == 1.25
    assert models["gpt-4o-mini"]["price_cached_in"] == 0.075
    assert [m for m, v in models.items() if "price_cached_in" in v] == ["gpt-4o", "gpt-4o-mini"]


def test_the_routing_file_loads_with_and_without_the_new_key(db, tmp_path):
    table = yaml.safe_load(ROUTING_PATH.read_text())
    for m in table["models"].values():
        m.pop("price_cached_in", None)
    path = tmp_path / "routing.yaml"
    path.write_text(yaml.safe_dump(table))
    provider = UsageProvider("openai", tin=2728, cached=2560, tout=28)
    event = _run(db, provider, routing_path=path)
    assert event.cost_usd == pytest.approx((2728 * 2.5 + 28 * 10.0) / 1_000_000)  # today's figure
    assert ModelRouter(providers={}).models["gpt-4o"]["price_cached_in"] == 1.25


# ---------- spend cap ----------


def test_the_daily_spend_cap_sums_the_corrected_figure(db, monkeypatch):
    monkeypatch.setattr(settings, "daily_spend_limit_usd", 0.005)
    _run(db, UsageProvider("openai", tin=2728, cached=2560, tout=28))
    check_daily_spend(db)  # 0.0039 < 0.005: the old 0.0071 would have tripped the cap
    monkeypatch.setattr(settings, "daily_spend_limit_usd", 0.0035)
    with pytest.raises(SpendLimitError):
        check_daily_spend(db)


# ---------- hardening: non-finite counts, null cached price ----------

INF = float("inf")


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": INF}},
        {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": -INF}},
        {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": float("nan")}},
        {"prompt_tokens": INF, "prompt_tokens_details": {"cached_tokens": 50}},
        {"prompt_tokens": float("nan"), "prompt_tokens_details": {"cached_tokens": 50}},
    ],
)
def test_non_finite_counts_do_not_crash_the_provider(monkeypatch, usage):
    usage = {**usage, "completion_tokens": INF}
    resp = _parse(monkeypatch, usage)
    assert resp.cached_tokens_in == 0
    assert resp.tokens_in in (0, 100)
    assert resp.tokens_out == 0


def test_a_null_price_cached_in_falls_back_to_the_input_rate(db, tmp_path):
    table = yaml.safe_load(ROUTING_PATH.read_text())
    table["models"]["gpt-4o"]["price_cached_in"] = None
    path = tmp_path / "routing.yaml"
    path.write_text(yaml.safe_dump(table))
    event = _run(db, UsageProvider("openai", tin=2728, cached=2560, tout=28), routing_path=path)
    assert event.cost_usd == pytest.approx((2728 * 2.5 + 28 * 10.0) / 1_000_000)
