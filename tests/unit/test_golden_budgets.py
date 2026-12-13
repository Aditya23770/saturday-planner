"""Trip budgets held to the golden set (tests/golden/trips.json), offline with every outside service faked."""

import asyncio
import sys
from pathlib import Path

import httpx
import pytest

from app.contracts import PlanRequest
from app.orchestrator import agent

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "golden"))
from run_golden import TRIPS, score, trip_total  # noqa: E402


def _run(req, settings, world):
    http = httpx.AsyncClient(transport=httpx.MockTransport(world.handler))

    async def go():
        return [e async for e in agent.run(req, settings, http, None)]
    return asyncio.run(go())


@pytest.mark.parametrize("trip", TRIPS, ids=[t["id"] for t in TRIPS])
def test_golden_trip_budget(trip, settings, world):
    answers = dict(trip["answers"])
    events = _run(PlanRequest(text=trip["text"], answers=answers), settings, world)
    # a trip away with no home city asks for one first; answer it like a person would
    asked = next((e for e in events if e["type"] == "clarify"), None)
    rounds = 0
    while asked and rounds < 3:
        rounds += 1
        for q in asked.get("questions", []):
            if q["id"] == "origin":
                answers["origin"] = trip["text"].split(" from ")[-1].split(",")[0].split(" under")[0].strip()
            elif q.get("options"):
                answers[q["id"]] = q["options"][0]
        events = _run(PlanRequest(text=trip["text"], answers=answers), settings, world)
        asked = next((e for e in events if e["type"] == "clarify"), None)
    plan_event = next((e for e in events if e["type"] == "plan"), None)
    prefs = next((e["prefs"] for e in events if e["type"] == "prefs"), {})
    plan = plan_event["plan"] if plan_event else None
    misses = score(trip, plan, prefs.get("city", ""))
    print(f"\n{trip['id']}: total {trip_total(plan or {}):,.0f}; " + ("; ".join(misses) or "inside every band"))
    assert not misses, misses
