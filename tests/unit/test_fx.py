"""Live currency conversion: rates from Frankfurter (cached, with a fixed-table fallback), page prices kept with
their own currency and converted by code, and the planner's convertCurrency tool."""

import asyncio

import httpx
import pytest

from app.contracts.tool_io import ResearchOut
from app.tools import fx, research

RATES = {"amount": 1.0, "base": "USD", "date": "2026-12-12",
         "rates": {"INR": 90.0, "MYR": 4.5, "EUR": 0.95, "THB": 35.0}}


def _reset():
    fx._live.clear()
    fx._state.update({"at": 0.0, "date": "", "tried": 0.0})


@pytest.fixture(autouse=True)
def clean_rates():
    _reset()
    yield
    _reset()


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_live_rates_are_fetched_once_and_used():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json=RATES)

    async def go():
        async with _client(handler) as http:
            assert await fx.ensure(http)
            assert await fx.ensure(http)     # cached: no second call
    asyncio.run(go())
    assert len(calls) == 1 and "base=USD" in calls[0]
    out = fx.convert(27, "USD", "INR")
    assert out.live and out.amount == 2430 and "2026-12-12" in out.note
    assert round(fx.convert(100, "MYR", "INR").amount) == 2000


def test_a_failed_fetch_falls_back_to_the_table_and_says_so():
    async def go():
        async with _client(lambda r: httpx.Response(503)) as http:
            assert not await fx.ensure(http)
    asyncio.run(go())
    out = fx.convert(27, "USD", "INR")
    assert not out.live and out.amount == 27 * 85 and "typical" in out.note


def test_a_currency_the_bank_does_not_publish_uses_the_table():
    async def go():
        async with _client(lambda r: httpx.Response(200, json=RATES)) as http:
            await fx.ensure(http)
    asyncio.run(go())
    out = fx.convert(100, "AED", "INR")
    assert out and not out.live
    assert fx.convert(5, "XYZ", "INR") is None


def test_page_text_gets_rupee_figures_beside_foreign_prices():
    async def go():
        async with _client(lambda r: httpx.Response(200, json=RATES)) as http:
            await fx.ensure(http)
    asyncio.run(go())
    text = fx.annotate("Rooms from $27 a night, dinner RM 20, ferry 15 EUR, chai ₹30")
    assert "$27 (about ₹2,430)" in text
    assert "RM 20 (about ₹400)" in text
    assert "15 EUR (about ₹1,421)" in text
    assert "₹30 (about" not in text


def test_summary_prices_are_converted_and_shown_with_the_original():
    async def go():
        async with _client(lambda r: httpx.Response(200, json=RATES)) as http:
            await fx.ensure(http)
    asyncio.run(go())
    out = ResearchOut.model_validate({
        "summary": "Kuala Lumpur on a budget.",
        "prices": [{"label": "Hostel bed in Bukit Bintang", "amount": "45", "currency": "RM", "per": "night",
                    "url": "https://example.com/kl"},
                   {"label": "broken", "amount": "n/a", "currency": "MYR", "url": "https://example.com/kl"}],
        "stay_per_night": {"low": 27, "high": 75, "currency": "USD", "url": "https://example.com/kl"}})
    assert len(out.prices) == 1 and out.prices[0].currency == "MYR"
    assert research.foreign(out, "INR")
    research.convert_prices(out, "INR")
    assert out.prices[0].amount_inr == 900 and "Frankfurter" in out.prices[0].rate_note
    text = research.as_context(out, currency="INR")
    assert "900 INR (45 MYR)" in text
    assert "2,430 INR (27 USD)" in text
    assert "Rate used: 1 MYR = 20.00 INR" in text
    assert research.band_check(out.stay_per_night, "INR", 2500, prefer_low=True) == 2430


def test_the_planner_can_convert_a_price():
    from app.agents.planner import TOOLS, Toolbox
    from app.contracts.models import Preferences
    assert "convertCurrency" in TOOLS
    fx._live.update({"USD": 1.0, "INR": 90.0, "THB": 35.0})
    fx._state.update({"at": fx.time.time(), "date": "2026-12-12"})
    box = Toolbox(Preferences(city="Bangkok", currency="INR"), [], {}, "Bangkok", kit=None)
    reply = asyncio.run(box.call("convertCurrency", {"amount": 350, "from": "฿"}))
    assert reply.startswith("350 THB = 900 INR")
    assert "No rate" in asyncio.run(box.call("convertCurrency", {"amount": 3, "from": "XYZ"}))
