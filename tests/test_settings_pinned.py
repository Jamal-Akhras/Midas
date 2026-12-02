"""The suite must not depend on the operator's .env: every setting is reset to
the model default at the start of each test (tests/conftest.py), found by
introspection, so a credential, webhook or endpoint added later is covered
without anyone listing it."""

import pytest

import midas.config as config
from tests.conftest import reset_settings_to_defaults

_CREDENTIAL_WORDS = ("key", "token", "secret", "password", "chat", "webhook", "url")


def _outward_facing() -> list[str]:
    return [
        name
        for name in config.Settings.model_fields
        if any(word in name.lower() for word in _CREDENTIAL_WORDS)
    ]


def test_there_are_outward_facing_settings_to_check():
    names = _outward_facing()
    assert "alpaca_api_key" in names and "alpaca_paper_base_url" in names
    assert any("telegram" in n for n in names)


def test_every_credential_and_endpoint_reads_its_default_inside_a_test():
    for name in _outward_facing():
        default = config.Settings.model_fields[name].get_default(call_default_factory=True)
        assert getattr(config.settings, name) == default, name


def test_a_hostile_environment_cannot_leak_into_a_test(monkeypatch):
    names = [n for n in _outward_facing() if config.Settings.model_fields[n].annotation is str]
    for name in names:
        monkeypatch.setenv(name.upper(), "hostile-value")
    loaded = config.Settings()  # what the operator's environment would give
    leaked = [n for n in names if getattr(loaded, n) != getattr(config.settings, n)]
    assert leaked, "the hostile environment had no effect; the check proves nothing"
    for name in names:  # simulate the loop having loaded it into the live object
        monkeypatch.setattr(config.settings, name, getattr(loaded, name))
    reset_settings_to_defaults(monkeypatch)
    for name in names:
        default = config.Settings.model_fields[name].get_default(call_default_factory=True)
        assert getattr(config.settings, name) == default, name


def test_reload_settings_inside_a_test_is_a_no_op():
    config.settings.demo_mode = True
    config.reload_settings()
    assert config.settings.demo_mode is True  # not re-read from anywhere


@pytest.mark.parametrize("name", ["alpaca_api_key", "alpaca_api_secret"])
def test_broker_keys_are_empty_unless_a_test_sets_them(name):
    assert getattr(config.settings, name) == ""
