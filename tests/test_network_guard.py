"""The suite's network guard (tests/conftest.py): an un-faked network call
fails the test naming the URL, and yfinance is unavailable unless faked."""

import httpx
import pytest


def test_a_bare_httpx_verb_is_blocked():
    with pytest.raises(BaseException, match="example.invalid"):
        httpx.get("https://example.invalid/x")


def test_a_real_client_is_blocked():
    with pytest.raises(BaseException, match="example.invalid"):
        httpx.Client().get("https://example.invalid/y")


def test_a_mock_transport_client_still_works():
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    assert client.get("https://example.invalid/z").status_code == 200


def test_yfinance_is_unavailable_unless_a_test_fakes_it():
    from midas.tools import market_data

    assert market_data._yf() is None
