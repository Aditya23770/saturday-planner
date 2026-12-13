"""The writer's convertCurrency tool: inline tags resolved as text streams, plus a final check for missed prices."""

import asyncio

from app.agents import writer
from app.contracts import WriterOut
from app.tools import fx


def _fixed_rates(monkeypatch):
    monkeypatch.setattr(fx, "_live", {"USD": 1.0, "INR": 90.0, "MYR": 4.5})
    monkeypatch.setitem(fx._state, "at", 10**12)
    monkeypatch.setitem(fx._state, "date", "2026-12-11")


def test_tag_resolved_even_when_split_across_pieces(monkeypatch):
    _fixed_rates(monkeypatch)
    tool = writer.CurrencyTool("INR", 10)
    pieces = ["The flight is about <con", "vert amount=\"120\" fr", "om=\"USD\"/> each way."]
    text = "".join(tool.feed(p) for p in pieces) + tool.flush()
    assert text == "The flight is about ₹10,800 (120 USD) each way."
    assert tool.calls[0]["from"] == "USD" and tool.calls[0]["result"] == 10800


def test_tool_respects_its_limit_and_unknown_currency(monkeypatch):
    _fixed_rates(monkeypatch)
    tool = writer.CurrencyTool("INR", 1)
    text = tool.feed('<convert amount="90" from="MYR"/> and <convert amount="5" from="USD"/>') + tool.flush()
    assert text == "₹1,800 (90 MYR) and 5 USD"
    tool2 = writer.CurrencyTool("INR", 5)
    assert tool2.feed('<convert amount="7" from="ZZZ"/>') == "7 ZZZ"


def test_plain_less_than_sign_still_passes_through(monkeypatch):
    _fixed_rates(monkeypatch)
    tool = writer.CurrencyTool("INR", 5)
    assert tool.feed("a <b> c") + tool.flush() == "a <b> c"
    stream = writer.TagStream()
    parts = list(stream.feed(tool.feed('<summary>Room <convert amount="20" from="USD"/> a night.</summary>')))
    assert stream.parts["summary"] == "Room ₹1,800 (20 USD) a night."
    assert parts


def test_final_check_converts_a_price_the_writer_left_foreign(monkeypatch):
    _fixed_rates(monkeypatch)
    tool = writer.CurrencyTool("INR", 10)
    out = WriterOut.model_validate({"summary": "Stays start near RM 90 a night.", "why": {"a": "Good."},
                                    "tradeoffs": ["The $120 fare is the cheapest."], "backup": "Stay in."})
    fixed = tool.sweep_out(out)
    assert "RM 90 (about ₹1,800)" in fixed.summary
    assert "$120 (about ₹10,800)" in fixed.tradeoffs[0]
    assert tool.swept == 2
    step = tool.step()
    assert step["tool"] == "convertCurrency" and "final check" in step["detail"]


def test_writer_run_uses_the_tool(monkeypatch):
    _fixed_rates(monkeypatch)
    from app.contracts import Preferences

    class FakeLLM:
        async def stream_text(self, messages, **_):
            assert "convertCurrency" in messages[0]["content"]
            for piece in ['<summary>Fly for <convert amount="120" ', 'from="USD"/> and relax.</summary>',
                          '<why id="s1">It fits.</why>']:
                yield piece

    from app.contracts import Plan, Stop
    prefs = Preferences(budget=80000, hours=4)
    plan = Plan(stops=[Stop(candidate_id="s1", start="16:00", end="17:00", why="Planner words.")], total_cost=900)

    async def go():
        items = [i async for i in writer.run(FakeLLM(), prefs, plan, {}, "trip", deadline=1e12)]
        return items

    items = asyncio.run(go())
    final = items[-1][1]
    assert final.summary == "Fly for ₹10,800 (120 USD) and relax."
    assert any(isinstance(i, dict) and i.get("tool") == "convertCurrency" for i in items)


def test_final_check_leaves_figures_already_in_rupees(monkeypatch):
    _fixed_rates(monkeypatch)
    tool = writer.CurrencyTool("INR", 10)
    text = "Flights run ₹11,090–₹14,695 (120–159 USD), a room is $20 (about ₹1,800), and a taxi is $10."
    assert tool.sweep(text) == ("Flights run ₹11,090–₹14,695 (120–159 USD), a room is $20 (about ₹1,800),"
                                " and a taxi is $10 (about ₹900).")
    assert tool.swept == 1
