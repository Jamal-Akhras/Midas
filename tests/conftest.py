import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from midas.models import Base
from midas.providers.base import Message, ModelResponse, ProviderError, ToolSpec
from midas.providers.demo_provider import DemoProvider
from midas.providers.router import ModelRouter


@pytest.fixture()
def factory():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


@pytest.fixture()
def db(factory):
    with factory() as session:
        yield session


@pytest.fixture()
def demo_router():
    demo = DemoProvider()
    return ModelRouter(providers={"openai": demo, "anthropic": demo, "gemini": demo})


class FakeProvider:
    """Scripted provider: pops responses in order. An entry may be a string
    (final text), a list of (name, args) tool calls, or provider_error."""

    def __init__(self, name: str, script: list):
        self.name = name
        self.script = list(script)
        self.calls: list[dict] = []

    def complete(
        self,
        *,
        model: str,
        system_prompt: str,
        messages: list[Message],
        tools: list[ToolSpec] | None = None,
        json_output: bool = False,
        json_schema: dict | None = None,
        max_tokens: int = 4000,
        temperature: float | None = None,
    ) -> ModelResponse:
        self.calls.append(
            {"model": model, "messages": list(messages), "tools": tools, "json_output": json_output}
        )
        if not self.script:
            raise ProviderError(f"{self.name}: script exhausted")
        step = self.script.pop(0)
        if step is provider_error:
            raise ProviderError(f"{self.name}: scripted failure")
        if isinstance(step, list):
            from midas.providers.base import ToolCall

            return ModelResponse(
                provider=self.name,
                model=model,
                text="",
                tool_calls=[
                    ToolCall(id=f"c{i}", name=n, arguments=a) for i, (n, a) in enumerate(step)
                ],
                tokens_in=100,
                tokens_out=10,
                latency_ms=1,
            )
        return ModelResponse(
            provider=self.name,
            model=model,
            text=step,
            tokens_in=100,
            tokens_out=len(step) // 4,
            latency_ms=1,
        )


provider_error = object()


def reset_settings_to_defaults(monkeypatch) -> None:
    """Every setting back to the model's default, whatever the operator's
    .env or the process environment says. Done by introspection, so a setting
    added later (a credential, a webhook, an endpoint, a switch) is covered
    without anyone remembering to list it. The suite's deliberate pins are
    applied after this."""
    import midas.config as _config

    for name, field in _config.Settings.model_fields.items():
        monkeypatch.setattr(_config.settings, name, field.get_default(call_default_factory=True))


@pytest.fixture(autouse=True)
def _pin_market_state(monkeypatch):
    """Tests must not depend on the wall clock or network: pretend the
    market is open unless a test explicitly overrides."""
    from midas.scheduler import monitor

    real = {
        "session": monitor.market_session_open,
        "day": monitor._market_open_today,
        "hours": monitor._us_market_hours,
        "pm_time": monitor._pm_review_time_reached,
        "minutes": monitor._minutes_since_open,
    }
    monkeypatch.setattr(monitor, "_real_market_fns", real, raising=False)
    import midas.config as _config

    monkeypatch.setattr(_config, "reload_settings", lambda: None)
    reset_settings_to_defaults(monkeypatch)  # then the deliberate pins below
    monkeypatch.setattr(_config.settings, "alpaca_mirror_orders", False)
    # the suite's baseline must not depend on the operator's live .env:
    # these are the values the tests were written against
    monkeypatch.setattr(_config.settings, "max_total_premium_pct", 10.0)
    monkeypatch.setattr(_config.settings, "paper_starting_cash", 100_000.0)
    monkeypatch.setattr(_config.settings, "daily_spend_limit_usd", 10.0)
    monkeypatch.setattr(_config.settings, "auto_cycle_max_committees", 4)
    monkeypatch.setattr(_config.settings, "max_notional_pct_per_trade", 15.0)
    monkeypatch.setattr(_config.settings, "universe", "demo")
    monkeypatch.setattr(_config.settings, "watchlist", "")
    monkeypatch.setattr(_config.settings, "deep_scan_enabled", False)
    # 2026-11-24: the live account moved to an 85% core book with a T-bill
    # sleeve, a binary regime block and a swing trial; six tests written
    # against the defaults failed on the operator's machine the day after
    monkeypatch.setattr(_config.settings, "core_allocation_pct", 60.0)
    monkeypatch.setattr(_config.settings, "core_trend_band_pct", 1.0)
    monkeypatch.setattr(_config.settings, "core_cash_ticker", "")
    monkeypatch.setattr(_config.settings, "regime_throttle", 0.5)
    monkeypatch.setattr(_config.settings, "swing_trial_trades", 0)
    monkeypatch.setattr(_config.settings, "swing_trial_start", "")
    # the cycle and the event scan run only where a test turns them on;
    # otherwise the suite would depend on the weekday and the operator's .env
    monkeypatch.setattr(_config.settings, "auto_cycle_weekdays", "")
    monkeypatch.setattr(_config.settings, "event_scan_weekdays", "")
    monkeypatch.setattr(monitor, "market_session_open", lambda: True)
    monkeypatch.setattr(
        monitor, "market_regime", lambda db: {"risk_on": True, "detail": "test", "date": ""}
    )
    monkeypatch.setattr(monitor, "_market_open_today", lambda: True)
    monkeypatch.setattr(monitor, "_us_market_hours", lambda: True)
    monkeypatch.setattr(monitor, "_pm_review_time_reached", lambda: True)
    # the suite's stop tests were written against a plain stop: well past
    # the opening guard, one pass to confirm (tests/test_stop_guard.py
    # exercises the guard itself)
    monkeypatch.setattr(monitor, "_minutes_since_open", lambda: 120.0)
    monkeypatch.setattr(_config.settings, "stop_confirmation_passes", 1)
    # likewise the suite's fixtures carry 1.1-1.3:1 trades written before the
    # reward-to-risk floor existed (tests/test_reward_to_risk.py turns it on),
    # and stops inside one ATR of the demo chart (tests/test_entry_rules.py
    # turns the ATR rule on)
    monkeypatch.setattr(_config.settings, "min_reward_to_risk", 0.0)
    monkeypatch.setattr(_config.settings, "min_stop_atr", 0.0)
    # and single-price entry zones written before entries had to be bought on
    # strength (tests/test_entry_strength.py turns the rule on)
    monkeypatch.setattr(_config.settings, "entry_require_strength", False)
    # and positions of a few dozen dollars trimmed in half (tests/test_trim_floor.py
    # turns the remainder floor on)
    monkeypatch.setattr(_config.settings, "trim_min_remainder_usd", 0.0)
    # a monitor pass reads these: the core book must run only where a test
    # turns it on, whatever the operator's file says
    monkeypatch.setattr(_config.settings, "core_enabled", False)
    monkeypatch.setattr(_config.settings, "core_universe", "SPY,QQQ,EFA,GLD,IEF")
    monkeypatch.setattr(_config.settings, "alpaca_api_key", "")
    monkeypatch.setattr(_config.settings, "alpaca_api_secret", "")


class NetworkBlocked(BaseException):
    """Raised by the suite's network guard. A BaseException so that the
    broad `except Exception` handlers around vendor calls cannot swallow it
    and let a test pass while quietly going out to the internet."""


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Any un-faked network call fails the test, naming the URL.

    Tests that install their own fake (monkeypatch.setattr on httpx.get/post/
    delete/request, on a module's httpx, or an httpx.MockTransport client)
    replace these and keep working: the guard sits on the real verbs and on
    the real socket transports only. The yfinance accessor returns nothing
    unless a test installs a fake."""
    import httpx

    def blocked_verb(name):
        def _blocked(url, *args, **kwargs):
            raise NetworkBlocked(f"un-faked httpx.{name} to {url}")

        return _blocked

    for verb in ("get", "post", "delete", "put", "patch", "head", "request"):
        if verb == "request":

            def _request(method, url, *args, **kwargs):
                raise NetworkBlocked(f"un-faked httpx.request {method} {url}")

            monkeypatch.setattr(httpx, "request", _request)
        else:
            monkeypatch.setattr(httpx, verb, blocked_verb(verb))

    def _sync(self, request):
        raise NetworkBlocked(f"un-faked httpx transport request to {request.url}")

    async def _async(self, request):
        raise NetworkBlocked(f"un-faked httpx transport request to {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _sync)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _async)
    from midas.tools import market_data

    monkeypatch.setattr(market_data, "_yf", lambda: None)
