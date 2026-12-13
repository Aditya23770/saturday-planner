"""'What if' follow-ups: at most two single changes the user could make to get a better plan.

They are worked out from the plan's own numbers, never guessed, and only appear when the plan falls short of
what the user asked for (a must-have or an interest left out, rain on the day, a much cheaper way to get there).
Each one carries the message a tap sends back, so the next plan applies that one change.
"""

from __future__ import annotations

from datetime import date, timedelta

from app.contracts import Candidate, Plan, Preferences
from app.tools.planning import covers
from app.tools.preferences import fmt_money

MAX_NUDGES = 2
MODE_WORD = {"flight": "flying", "train": "the train", "bus": "the bus", "car": "driving"}


def _round_up(value: float, currency: str) -> int:
    step = 100 if currency == "INR" else 5
    return int(-(-value // step) * step)


def _missing(plan: Plan, prefs: Preferences, by_id: dict[str, Candidate]) -> list[tuple[str, str, set[str] | None]]:
    """What the user asked for that no stop covers: (label, interest, categories)."""
    from app.orchestrator.report import MUST_CHECK
    stops = [by_id[s.candidate_id] for d in [plan] + plan.extra_days for s in d.stops if s.candidate_id in by_id]
    out = []
    for must in prefs.must_include:
        interest, cats = MUST_CHECK.get(must, ("", None))
        if not interest:
            continue
        hit = any(c.category in cats for c in stops) if cats else any(covers(c, interest) for c in stops)
        if not hit:
            out.append((must, interest, cats))
    for interest in prefs.interests:
        if interest in ("food", "kids") or any(m[1] == interest for m in out):
            continue
        if not any(covers(c, interest) for c in stops):
            out.append((interest, interest, None))
    return out


def _best_unused(plan: Plan, candidates: list[Candidate], interest: str, cats: set[str] | None) -> Candidate | None:
    used = {s.candidate_id for d in [plan] + plan.extra_days for s in d.stops}
    pool = [c for c in candidates if c.id not in used
            and ((c.category in cats) if cats else covers(c, interest))]
    return min(pool, key=lambda c: (c.cost_pp, c.duration_min), default=None)


def _relevant(c: Candidate, prefs: Preferences) -> bool:
    """The dropped place is something they asked for, not just a nice extra."""
    from app.orchestrator.report import MUST_CHECK
    for must in prefs.must_include:
        interest, cats = MUST_CHECK.get(must, ("", None))
        if interest and ((c.category in cats) if cats else covers(c, interest)):
            return True
    return any(covers(c, i) for i in prefs.interests if i not in ("food", "kids"))


def build(plan: Plan, prefs: Preferences, candidates: list[Candidate], by_id: dict[str, Candidate],
          weather: dict | None = None, budget_total: float | None = None, trip_text: str = "",
          dropped: list[dict] | None = None, limit: int = MAX_NUDGES) -> list[dict]:
    """At most two nudges, each {"kind", "text", "ask"} (and "fresh" when the tap starts the trip over).

    They come from what the planner gave up because of the user's own limits (its "dropped" list), checked here
    against the real numbers, plus a must-have the plan could not fit. Nothing is offered when the plan already
    gives them what they asked for, when the dropped place was only an extra, or when the change would be large.
    budget_total is the whole-trip budget the ask raises; trip_text is the request that set up a trip away."""
    out: list[dict] = []
    people = max(1, prefs.people)
    cur = prefs.currency
    budget = prefs.budget
    total = budget_total or budget
    used = {s.candidate_id for d in [plan] + plan.extra_days for s in d.stops}
    pool = {c.id: c for c in candidates} | by_id

    reasons: list[tuple[Candidate, str]] = []
    for row in dropped or []:
        c = pool.get(str(row.get("id", "")))
        if c is not None and c.id not in used and _relevant(c, prefs):
            reasons.append((c, row.get("blocked_by", "")))
    # a must-have the plan left out counts too, even when the planner did not say why
    for label, interest, cats in _missing(plan, prefs, by_id):
        if label not in prefs.must_include or any(_relevant(c, prefs) and
                                                  ((c.category in cats) if cats else covers(c, interest))
                                                  for c, _ in reasons):
            continue
        c = _best_unused(plan, candidates, interest, cats)
        if c is not None:
            reasons.append((c, ""))

    seen: set[str] = set()
    for c, why in reasons:
        if c.id in seen:
            continue
        seen.add(c.id)
        cost = c.cost_pp * people + (150 if cur == "INR" else 3)   # plus a short ride to it
        room = max(0.0, budget - plan.total_cost) if budget else cost
        hours = max(1, round((c.duration_min + 20) / 60))
        if why in ("budget", "") and budget and cost > room:
            more = _round_up(cost - room, cur)
            if more <= max(0.5 * total, 500 if cur == "INR" else 10):   # small enough to be a real option
                out.append({"kind": "budget", "text": f"With {fmt_money(more, cur)} more you could add {c.name}.",
                            "ask": f"Raise my budget to {fmt_money(total + more, cur)} and add {c.name}"})
        elif why in ("time", "") and prefs.hours and not prefs.end_by and hours <= 2:
            out.append({"kind": "time",
                        "text": f"{'One more hour' if hours == 1 else 'Two more hours'} would fit {c.name}.",
                        "ask": f"Give me {prefs.hours + hours:g} hours and add {c.name}"})
        elif why == "hours" and c.opens and not prefs.start_given:
            out.append({"kind": "time", "text": f"Starting at {c.opens} would fit {c.name}.",
                        "ask": f"Start at {c.opens} and add {c.name}"})
        elif (why == "weather" and weather and weather.get("rain_risk") in ("high", "some") and prefs.date
              and not prefs.range and prefs.days <= 1):
            name = (date.fromisoformat(prefs.date) + timedelta(days=1)).strftime("%A")
            out.append({"kind": "day", "text": f"Rain may rule out {c.name}. {name} could be drier.",
                        "ask": f"Plan it for {name} instead"})
        if len(out) >= limit:
            return out[:limit]

    # what only the model guessed they'd like ("shopping" for a market city) is offered, never planned in
    for interest in prefs.inferred:
        if len(out) >= limit:
            return out[:limit]
        c = _best_unused(plan, candidates, interest, None)
        if c is None or (prefs.avoid_crowds and c.crowded) or c.id in seen:
            continue
        seen.add(c.id)
        out.append({"kind": "suggest", "text": f"Fancy some {interest}? {c.name} is close by.",
                    "ask": f"Add {c.name} for {interest}"})

    journey = plan.journey
    if journey and journey.others and not prefs.travel_mode:   # the cheaper way we passed over for speed
        cheap = min(journey.others, key=lambda o: o.fare_high)
        save = (journey.fare_low + journey.fare_high - cheap.fare_low - cheap.fare_high) / 2 * people * 2
        slower = (cheap.minutes - journey.minutes) / 60
        if save >= max(1000 if cur == "INR" else 30, 0.3 * journey.round_trip_total) and 0.75 <= slower <= 10:
            out.append({"kind": "travel",
                        "text": f"{MODE_WORD[cheap.mode].capitalize()} saves about {fmt_money(_round_up(save, cur), cur)}"
                                f" and adds about {max(1, round(slower))} hour{'s' if round(slower) > 1 else ''} each way.",
                        "ask": (f"{trip_text.rstrip('. ')}, by {cheap.mode}" if trip_text else f"Go by {cheap.mode} instead"),
                        "fresh": bool(trip_text)})
    return out[:limit]
