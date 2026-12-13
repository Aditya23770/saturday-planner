"""Score trip budgets against the golden set.

Offline (default): every outside service is faked, so this scores the planner's own cost arithmetic.
Live: python tests/golden/run_golden.py --base https://saturday-planner-pi.vercel.app (one plan per trip)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TRIPS = json.loads((HERE / "trips.json").read_text(encoding="utf-8"))["trips"]


def trip_total(plan: dict) -> float:
    """What the page shows as the trip's total: the same sum as public/logic.js totalOf."""
    total = plan.get("total_cost") or 0
    trip = plan.get("trip") or {}
    total += (trip.get("travel_cost") or 0) + (trip.get("stay_cost") or 0)
    total += ((plan.get("journey") or {}).get("round_trip_total") or 0)
    total += ((plan.get("stay") or {}).get("total") or 0)
    total += sum(d.get("total_cost") or 0 for d in plan.get("extra_days") or [])
    total += plan.get("essentials") or 0
    return total


def score(trip: dict, plan: dict | None, city: str) -> list[str]:
    """Every way the plan misses the trip's bands. Empty means it passes."""
    if not plan:
        return ["no plan"]
    e, misses = trip["expect"], []
    if e.get("city") and e["city"].lower() not in (city or "").lower():
        misses.append(f"city {city!r}, expected {e['city']}")
    j = plan.get("journey") or {}
    lo, hi = e.get("journey_round_trip", [0, 0])
    rt = j.get("round_trip_total") or 0
    if hi and not lo <= rt <= hi:
        misses.append(f"round trip {rt:,.0f} outside {lo:,}-{hi:,}")
    if e.get("journey_mode") and j.get("mode") != e["journey_mode"]:
        misses.append(f"travel by {j.get('mode')}, expected {e['journey_mode']}")
    if "stay_per_night" in e:
        s = plan.get("stay") or {}
        lo, hi = e["stay_per_night"]
        if not lo <= (s.get("per_night") or 0) <= hi:
            misses.append(f"night {s.get('per_night') or 0:,.0f} outside {lo:,}-{hi:,}")
    total = trip_total(plan)
    if not e["trip_total_min"] <= total <= e["trip_total_max"]:
        misses.append(f"total {total:,.0f} outside {e['trip_total_min']:,}-{e['trip_total_max']:,}")
    return misses


async def live(base: str) -> int:
    import httpx
    fails = 0
    async with httpx.AsyncClient(timeout=90) as http:
        for trip in TRIPS:
            plan, city = None, ""
            async with http.stream("POST", f"{base}/api/plan", json={"text": trip["text"], "answers": trip["answers"]}) as r:
                async for line in r.aiter_lines():
                    if not line.strip():
                        continue
                    ev = json.loads(line)
                    if ev.get("type") == "prefs":
                        city = (ev.get("prefs") or {}).get("city", "")
                    if ev.get("type") == "plan":
                        plan = ev["plan"]
            misses = score(trip, plan, city)
            fails += bool(misses)
            print(f"{trip['id']:16} {'PASS' if not misses else 'FAIL'}  total {trip_total(plan or {}):>9,.0f}  " + "; ".join(misses))
    print(f"{len(TRIPS) - fails}/{len(TRIPS)} trips inside their bands")
    return fails


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="")
    args = ap.parse_args()
    if not args.base:
        sys.exit("Offline scoring runs in the test suite: python -m pytest tests/unit/test_golden_budgets.py -s")
    sys.exit(1 if asyncio.run(live(args.base.rstrip("/"))) else 0)
