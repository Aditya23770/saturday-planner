"""A slow model call can't outlive the planner's deadline, the server limit leaves room for the request
budget, and an unknown trip label no longer breaks the preferences reply."""

import asyncio
import json
import pathlib
import time

from app.agents import planner
from app.contracts import Candidate, Preferences
from app.contracts.tool_io import RouterOut
from app.core.config import load_settings


class SlowLLM:
    async def chat_text(self, messages, max_tokens=700, temperature=0.3, label=""):
        await asyncio.sleep(30)
        return "never"


def test_slow_planner_call_ends_at_the_deadline():
    prefs = Preferences(budget=2000, hours=4, interests=["food"])
    cands = [Candidate(id="a", name="Cafe A", kind="food", category="cafe", cost_pp=200, duration_min=60,
                       lat=12.97, lon=77.59)]

    async def go():
        out = []
        async for item in planner.run(SlowLLM(), prefs, cands, {}, "Bangalore", deadline=time.perf_counter() + 3.5):
            out.append(item)
        return out

    t0 = time.perf_counter()
    items = asyncio.run(go())
    assert time.perf_counter() - t0 < 6
    assert items[-1] == ("final", None)
    assert any("took too long" in json.dumps(i, default=str).lower() for i in items)


def test_server_limit_leaves_room_for_the_budget():
    limit = json.loads(pathlib.Path("vercel.json").read_text())["functions"]["api/index.py"]["maxDuration"]
    s = load_settings()
    assert limit == 300
    assert s.total_seconds + 30 <= limit
    assert s.planner_seconds + s.writer_seconds <= s.total_seconds


def test_unknown_trip_label_is_dropped_not_broken():
    assert RouterOut.model_validate({"trip": "week"}).trip is None
    assert RouterOut.model_validate({"trip": "Weekend"}).trip == "weekend"
    assert RouterOut.model_validate({"trip": "day_trip"}).trip == "day_trip"
