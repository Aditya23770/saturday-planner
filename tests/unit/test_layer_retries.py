"""Every layer retries a busy provider or a dropped connection, 2 times by default and never more than 3."""
import asyncio
import json

import httpx
import pytest

from app.core.llm import LLMClient, LLMError

OK = {"choices": [{"message": {"content": "{\"a\": 1}"}}], "usage": {}}


def _client(fails: int, status: int = 503, retries=None):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] <= fails:
            return httpx.Response(status, json={"error": "busy"})
        return httpx.Response(200, json=OK)

    llm = LLMClient("https://llm.test/v1", "m", "k", transport=httpx.MockTransport(handler), retries=retries)
    return llm, calls


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    async def fast(_s):
        return None
    monkeypatch.setattr(asyncio, "sleep", fast)


def test_a_busy_provider_is_tried_again():
    llm, calls = _client(fails=2)
    assert asyncio.run(llm.chat_json("s", "u", label="route")) == {"a": 1}
    assert calls["n"] == 3


def test_retries_stop_at_the_layer_setting():
    llm, calls = _client(fails=5, status=429, retries={"planner": 1})
    with pytest.raises(LLMError):
        asyncio.run(llm.chat_text([{"role": "user", "content": "x"}], label="plan"))
    assert calls["n"] == 2


def test_no_layer_retries_more_than_three_times():
    llm, calls = _client(fails=10, retries={"writer": 9, "preferences": 9, "planner": 9})
    assert llm.retries_for("write") == llm.retries_for("route") == llm.retries_for("plan") == 3
    with pytest.raises(LLMError):
        asyncio.run(llm.chat_json("s", "u", label="write"))
    assert calls["n"] == 4


def test_a_timeout_is_not_retried():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        raise httpx.ReadTimeout("slow", request=request)

    llm = LLMClient("https://llm.test/v1", "m", "k", transport=httpx.MockTransport(handler))
    with pytest.raises(LLMError):
        asyncio.run(llm.chat_json("s", "u", label="route"))
    assert calls["n"] == 1


def test_the_writer_stream_is_retried_before_any_text():
    calls = {"n": 0}
    sse = "data: " + json.dumps({"choices": [{"delta": {"content": "Hello"}}]}) + "\n\ndata: [DONE]\n\n"

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    llm = LLMClient("https://llm.test/v1", "m", "k", transport=httpx.MockTransport(handler))

    async def go():
        return "".join([p async for p in llm.stream_text([{"role": "user", "content": "x"}], label="write")])

    assert asyncio.run(go()) == "Hello"
    assert calls["n"] == 2


def test_a_tap_alone_counts_as_input():
    from app.contracts import PlanRequest
    assert not PlanRequest().has_input()
    for kw in ({"moods": ["sunrise_views"]}, {"occasion": "date"}, {"lat": 12.9, "lon": 77.6}, {"budget": 2000},
               {"constraints": ["vegetarian"]}, {"day": "Sunday"}, {"text": "Pune"}):
        assert PlanRequest(**kw).has_input(), kw
