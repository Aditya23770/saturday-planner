"""Tools: estimate_cost, validate_plan and the two plan writers (model and rules).

The split of work is deliberate. The model chooses which places, in what order, for how long, and explains
why. Code does every number: start and end times, travel, fares and totals. Then code checks the plan
against the user's limits, and the model only gets the list of problems back to fix.
"""

import json
import math
import re
from datetime import date

from app import prompts
from app.contracts import Candidate, ComposeOut, Issue, Plan, Preferences, Stop
from app.core.llm import LLMClient
from app.tools import hours as opening
from app.tools.geo import haversine_km, leg, map_link
from app.tools.places import ADULTS_ONLY, MIN_MINUTES
from app.tools.preferences import fmt_money

INTEREST_CATEGORIES = {
    "food": {"cafe", "restaurant", "veg_restaurant", "fast_food", "ice_cream", "bakery", "food_court"},
    "walks": {"park", "garden", "lake", "viewpoint"},
    "music": {"music_venue", "live_music_bar", "event"},
    "art": {"museum", "gallery", "arts_centre"},
    "books": {"bookshop", "library"},
    "movies": {"cinema"},
    "theatre": {"theatre"},
    "comedy": {"comedy", "theatre", "arts_centre", "event"},
    "games": {"board_games", "arcade"},
    "history": {"heritage", "museum"},
    "shopping": {"market", "mall"},
    "spiritual": {"worship", "ghat"},
    "beach": {"beach"},
    "views": {"viewpoint", "peak"},
    "nightlife": {"pub", "live_music_bar"},
    "wellness": {"spa"},
    "adventure": {"adventure", "peak", "water_park"},
}
MIN_STOP = 25
RIDE_SEATS = 3  # people who share one ride


# ---------- time helpers ----------


def city_of(c: Candidate, city: str) -> str:
    """The city a place belongs to on a trip of several cities: its city tag, else the trip's first city."""
    for t in c.tags or []:
        if t.startswith("city:") and t[5:].strip():
            return t[5:].strip()
    return city

def to_min(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def to_hhmm(minutes: int) -> str:
    minutes = max(0, min(minutes, 24 * 60 - 1))
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def weekday(prefs: Preferences) -> int:
    """Day of the week of the outing, 0 = Monday. Saturday when no date is set."""
    try:
        return date.fromisoformat(prefs.date).weekday()
    except ValueError:
        return 5


def open_ok(c: Candidate, wd: int, start: int, end: int) -> bool | None:
    return opening.open_at(c.hours, wd, start, end) if c.hours else None


def closed_all_day(c: Candidate, wd: int) -> bool:
    return bool(c.hours) and opening.day_text(c.hours, wd) == "closed that day"


def ruled_out(c: Candidate, prefs: Preferences, wd: int | None = None, window: tuple[int, int] | None = None) -> str:
    """Why the checker would reject this place whatever the plan does with it, or "" when it can be used.
    The same hard limits validate() holds every stop to, so a place that can only fail is never offered to the
    planner and never counted as a way to cover an interest (each wasted pick costs a model redraft)."""
    if prefs.avoid_crowds and c.crowded:
        return "crowded"
    if prefs.kids and c.category in ADULTS_ONLY:
        return "adults_only"
    if prefs.step_free and c.step_free is False:
        return "not_step_free"
    if prefs.indoor_only and not c.indoor:
        return "outdoor"
    if prefs.vegetarian and c.kind == "food" and c.veg_friendly is False:
        return "not_veg"
    if window is not None and wd is not None and c.hours:
        start, end = window
        open_for = opening.open_minutes(c.hours, wd, start, end)
        if open_for is not None and open_for < min(30, max(1, c.duration_min or 30)):
            return "closed"
    return ""


def plan_window(prefs: Preferences) -> tuple[int, int] | None:
    """The minutes of the day a single outing covers, from its start time and hours."""
    try:
        start = to_min(prefs.start_time)
    except (ValueError, AttributeError):
        return None
    if not prefs.hours or prefs.hours > 24:
        return None
    return start, start + int(prefs.hours * 60)


def matches(c: Candidate, interest: str) -> bool:
    return c.category in INTEREST_CATEGORIES.get(interest, set()) or interest in [t.lower() for t in c.tags]


# ---------- estimate_cost + scheduling ----------

def schedule(picks: list[tuple[Candidate, int, str]], prefs: Preferences, city: str) -> Plan:
    """Lay picks end to end from the start time, adding travel time and fares. Pure arithmetic.

    Entry and food costs are per person; a ride is shared by up to RIDE_SEATS people."""
    clock = to_min(prefs.start_time)
    stops, prev, total = [], None, 0.0
    people = max(1, prefs.people)
    rides = math.ceil(people / RIDE_SEATS)
    wd = weekday(prefs)
    for c, minutes, why in picks:
        travel_min, fare, mode = (0, 0.0, "") if prev is None else leg(
            (prev.lat, prev.lon) if prev.lat is not None else None,
            (c.lat, c.lon) if c.lat is not None else None, city, prefs.currency)
        clock += travel_min
        start = clock
        clock += minutes
        cost = round(c.cost_pp)
        total += cost * people + fare * rides
        until = opening.closes(c.hours, wd, start) if c.hours and open_ok(c, wd, start, clock) else ""
        stops.append(Stop(
            open_note=f"Open until {until}" if until else "",
            candidate_id=c.id, start=to_hhmm(start), end=to_hhmm(clock), title=c.name, kind=c.kind,
            category=c.category, area=c.area, cost=cost, travel_min=travel_min, travel_cost=fare * rides,
            why=why.strip(), map_url=map_link(c.name, c.lat, c.lon, city_of(c, city)), source=c.source, url=c.url,
            place=c,
        ))
        prev = c
    plan = Plan(stops=stops, total_cost=round(total), people=people,
                total_minutes=(clock - to_min(prefs.start_time)) if stops else 0)
    return plan


# ---------- validate_plan ----------

def interest_categories(interest: str) -> set[str]:
    """The place categories that count as covering an interest (events count for the evening-out ones)."""
    from app.tools.places import ACTIVITY_QUERIES
    cats = {cat for _, cat, _ in ACTIVITY_QUERIES.get(interest, [])}
    extra = {"walks": {"garden", "lake", "viewpoint"}, "music": {"event", "pub"}, "comedy": {"event", "theatre"},
             "theatre": {"event"}, "movies": {"event"}, "books": {"library"}}
    return cats | extra.get(interest, set())


def covers(c: Candidate, interest: str) -> bool:
    """A stop covers an interest by its category or by a tag (a music museum covers music)."""
    return c.category in interest_categories(interest) or interest in [t.lower() for t in c.tags]


def serves_must(c: Candidate, prefs: Preferences) -> bool:
    """True when the stop is what a must-have ("a movie", "an aarti") asked for: budget trims keep it."""
    from app.orchestrator.report import MUST_CHECK
    for must in prefs.must_include:
        interest, cats = MUST_CHECK.get(must, ("", None))
        if interest and (c.category in cats if cats else covers(c, interest)):
            return True
    return False


def validate(plan: Plan, prefs: Preferences, candidates: dict[str, Candidate], weather: dict,
             elsewhere: list[Candidate] | None = None) -> list[Issue]:
    issues: list[Issue] = []
    wd = weekday(prefs)

    def add(code: str, severity: str, message: str) -> None:
        issues.append(Issue(code=code, severity=severity, message=message))

    if len(plan.stops) < 2 and prefs.hours >= 2:
        only = candidates.get(plan.stops[0].candidate_id) if plan.stops else None
        show = only is not None and serves_must(only, prefs) and only.duration_min >= 120
        # a film night that is only the film is thin, not wrong
        add("too_few", "warning" if show else "error", "The plan has fewer than 2 stops for a multi-hour outing.")
    ids = [s.candidate_id for s in plan.stops]
    if len(ids) != len(set(ids)):
        add("duplicate", "error", "The same place appears twice.")
    for s in plan.stops:
        c = candidates.get(s.candidate_id)
        if c is None:
            add("unknown_place", "error", f"'{s.title or s.candidate_id}' is not one of the places the tools found.")
            continue
        if prefs.vegetarian and c.kind == "food" and c.veg_friendly is False:
            add("not_veg", "error", f"{c.name} is not vegetarian-friendly.")
        if prefs.vegetarian and c.kind == "food" and c.veg_friendly is None:
            add("veg_unknown", "warning", f"{c.name} may not have a strong vegetarian menu; check before ordering.")
        if prefs.avoid_crowds and c.crowded:
            add("crowded", "error", f"{c.name} is usually crowded on weekends.")
        if prefs.kids and c.category in ADULTS_ONLY:
            add("adults_only", "error", f"{c.name} is a bar, which doesn't suit a day with children.")
        if prefs.step_free and c.step_free is False:
            add("not_step_free", "error", f"{c.name} is marked on the map as not wheelchair accessible.")
        if prefs.indoor_only and not c.indoor:
            add("outdoor", "error", f"{c.name} is outdoors, and you asked for indoor places.")
        start_h, end_h = to_min(s.start) // 60, (to_min(s.end) - 1) // 60
        if not c.indoor and any(start_h <= h <= end_h for h in weather.get("rainy_hours", [])):
            add("rain_clash", "error", f"{c.name} is outdoors during hours with likely rain.")
        if s.travel_min > 50:
            add("long_travel", "warning", f"Getting to {c.name} takes about {s.travel_min} minutes.")
        if c.kind == "event" and not c.url:
            add("event_no_link", "error", f"{c.name} has no link to confirm it.")
        if open_ok(c, wd, to_min(s.start), to_min(s.end)) is False:
            when = opening.day_text(c.hours, wd)
            add("closed", "error", f"{c.name} is not open from {s.start} to {s.end} that day ({when}).")
    budget = prefs.budget
    if plan.total_cost > budget:
        add("over_budget", "error",
            f"Total {fmt_money(plan.total_cost, prefs.currency)} is over the {fmt_money(budget, prefs.currency)} budget.")
    limit = prefs.hours * 60
    if plan.total_minutes > limit + 10:
        add("over_time", "error", f"Takes {plan.total_minutes} minutes but you have {int(limit)}.")
    if plan.stops and to_min(plan.stops[-1].end) >= 23 * 60 + 30:
        add("too_late", "warning", "The plan runs close to midnight.")
    used = [candidates[s.candidate_id] for s in plan.stops if s.candidate_id in candidates]
    people = max(1, prefs.people)
    affordable = [c for c in candidates.values() if c.cost_pp * people <= budget / 2]
    from app.orchestrator.report import MUST_CHECK
    # money a swap could free: what the plan has left plus the stops no must-have depends on
    room = max(0.0, budget - plan.total_cost) + sum(c.cost_pp * people for c in used if not serves_must(c, prefs))
    for interest in prefs.interests:
        cats = interest_categories(interest)
        must = any(MUST_CHECK.get(m, ("",))[0] == interest for m in prefs.must_include)
        pool_ok = [c for c in candidates.values() if c.cost_pp * people <= budget] if must else affordable
        # a place the checker would reject anyway (crowded, closed then, not step-free) is no option: asking for it
        # only sends the planner round again, and a fix can't satisfy both rules
        options = [c for c in pool_ok if covers(c, interest) and not ruled_out(c, prefs, wd, plan_window(prefs))]
        # on a stay of several days, an interest another day covers is covered for the trip
        if cats and options and not any(covers(c, interest) for c in used + list(elsewhere or [])) and prefs.hours >= 3:
            fits = min(c.cost_pp for c in options) * people <= room
            add("missing_interest", "error" if fits and interest not in prefs.inferred else "warning",
                f"You asked for {interest}, and there are options for it nearby, but no stop covers it."
                + ("" if fits else " Adding one would go over the budget."))
    food_stops = sum(1 for s in plan.stops if s.kind == "food")
    if len(plan.stops) >= 3 and food_stops > (len(plan.stops) + 1) // 2 and set(prefs.interests) - {"food"}:
        add("food_heavy", "error", f"{food_stops} of {len(plan.stops)} stops are places to eat; "
                                   f"mix in what else you asked for.")
    if prefs.hours >= 4 and plan.total_minutes < 0.6 * limit and prefs.energy != "low":
        add("underfilled", "warning", f"The plan fills {plan.total_minutes // 60}h of your {prefs.hours:g}h.")
    if "food" in prefs.interests and not any(s.kind == "food" for s in plan.stops):
        add("no_food", "warning", "You mentioned food but the plan has no food stop.")
    unknown = [candidates[s.candidate_id].name for s in plan.stops
               if s.candidate_id in candidates and candidates[s.candidate_id].step_free is None]
    if prefs.step_free and unknown:
        add("step_free_unknown", "warning", f"The map doesn't say whether {', '.join(unknown[:3])} "
                                            f"{'has' if len(unknown) == 1 else 'have'} step-free access; call ahead.")
    if prefs.energy == "low" and len(plan.stops) > 4:
        add("too_busy", "warning", "Five stops is a lot for a tiring day.")
    return issues


# ---------- rules writer (fallback and repair) ----------

def _why(c: Candidate, prefs: Preferences, travel_min: int) -> str:
    bits = []
    liked = [i for i in prefs.interests if matches(c, i)]
    if liked:
        bits.append(f"matches your interest in {liked[0]}")
    if c.cost_pp == 0:
        bits.append("free")
    elif c.cost_pp <= prefs.budget * 0.2:
        bits.append(f"about {fmt_money(c.cost_pp, prefs.currency)}, light on the budget")
    if prefs.vegetarian and c.veg_friendly:
        bits.append("vegetarian-friendly")
    if prefs.energy == "low" and c.category in {"cafe", "park", "garden", "lake", "gallery", "museum", "bookshop"}:
        bits.append("easy-going pace for a tired day")
    if prefs.avoid_crowds and not c.crowded:
        bits.append("usually calmer than the big spots")
    if 0 < travel_min <= 15:
        bits.append("short hop from the last stop")
    text = ", ".join(bits) or "a good fit near the others"
    return text[0].upper() + text[1:] + "."


def _score(c: Candidate, prefs: Preferences, prev: Candidate | None, weather: dict, remaining: float,
           city: str) -> float:
    score = 0.0
    score += 3 * sum(1 for i in prefs.interests if matches(c, i))
    if prefs.vegetarian and c.kind == "food":
        score += 2 if c.veg_friendly else (-20 if c.veg_friendly is False else -1)
    if prefs.avoid_crowds and c.crowded:
        score -= 20
    if not c.indoor and (prefs.indoor_only or weather.get("rain_risk") == "high"):
        score -= 20 if prefs.indoor_only else 6
    if prev is not None:
        minutes, _, _ = leg((prev.lat, prev.lon) if prev.lat is not None else None,
                            (c.lat, c.lon) if c.lat is not None else None, city, prefs.currency)
        score -= minutes / 10
    if c.cost_pp > remaining:
        score -= 10
    if prefs.energy == "low" and c.duration_min > 120:
        score -= 2
    if c.kind == "event":
        score -= 1  # leads from the web are less certain than mapped places
    return score


def rule_plan(prefs: Preferences, candidates: list[Candidate], weather: dict, city: str,
              exclude: set[str] | None = None) -> Plan:
    exclude = exclude or set()
    wd = weekday(prefs)
    pool = [c for c in candidates if c.id not in exclude and not closed_all_day(c, wd)
            and not (prefs.kids and c.category in ADULTS_ONLY) and not (prefs.step_free and c.step_free is False)]
    people = max(1, prefs.people)
    hours = prefs.hours
    n = 2 if hours <= 2.5 else 3 if hours <= 4.5 or prefs.energy == "low" else 4 if hours <= 7 else 5
    # alternate: activity, food, activity... with food in the middle for longer plans
    kinds = ["activity", "food", "activity", "food", "activity"][:n]
    if n == 2 and "food" not in prefs.interests:
        kinds = ["activity", "activity"]
    picks: list[tuple[Candidate, int, str]] = []
    prev, spent, used = None, 0.0, set()
    for i, kind in enumerate(kinds):
        remaining = prefs.budget / people - spent
        options = [c for c in pool if c.id not in used and (c.kind == kind or (kind == "activity" and c.kind == "event"))]
        if not options:
            options = [c for c in pool if c.id not in used]
        if not options:
            break
        # rain early and late: keep outdoor stops away from rainy hours by preferring indoor in those slots
        best = max(options, key=lambda c: _score(c, prefs, prev, weather, remaining / max(1, n - i), city))
        travel = 0 if prev is None else leg((prev.lat, prev.lon) if prev.lat is not None else None,
                                            (best.lat, best.lon) if best.lat is not None else None, city,
                                            prefs.currency)[0]
        picks.append((best, best.duration_min, _why(best, prefs, travel)))
        used.add(best.id)
        spent += best.cost_pp
        prev = best
    # every interest the area can serve gets a stop: swap the weakest activity for the best match
    if prefs.hours >= 3:
        from app.orchestrator.report import MUST_CHECK
        asked = {MUST_CHECK[m][0] for m in prefs.must_include if m in MUST_CHECK}
        # what they named as a must comes first, and may take most of the budget ("a movie" for three on 1500)
        for interest in sorted(prefs.interests, key=lambda i: i not in asked):
            taken = {c.id for c, _, _ in picks}
            if not interest_categories(interest) or any(covers(c, interest) for c, _, _ in picks):
                continue
            cap = prefs.budget * (1.0 if interest in asked else 0.5)
            fits = [c for c in pool if covers(c, interest) and c.id not in taken and c.cost_pp * people <= cap
                    and (interest not in asked or serves_must(c, prefs))]
            def sole(k: int) -> bool:   # stop k is the only one serving some other interest
                c = picks[k][0]
                return any(covers(c, i) and not any(covers(o, i) for j, (o, _, _) in enumerate(picks) if j != k)
                           for i in prefs.interests if i != interest)
            slots = [k for k, (c, _, _) in enumerate(picks) if c.kind != "food" and not sole(k)]
            if not fits or not slots:
                continue
            best = max(fits, key=lambda c: _score(c, prefs, None, weather, prefs.budget / people, city))
            k = slots[-1]
            picks[k] = (best, best.duration_min, _why(best, prefs, 0))
    picks = _fit_time(picks, prefs, city)
    plan = schedule(picks, prefs, city)
    while plan.total_cost > prefs.budget and picks:
        taken = {c.id for c, _, _ in picks}
        swapped = False
        # cheapen the priciest stop first; a must-have stop ("a movie") only swaps for another place that serves it
        for k in sorted(range(len(picks)), key=lambda j: -picks[j][0].cost_pp):
            cur = picks[k][0]
            must = serves_must(cur, prefs)
            cheaper = [c for c in pool if c.id not in taken and c.cost_pp < cur.cost_pp
                       and (not must or serves_must(c, prefs))]
            if cheaper:
                lost = [i for i in prefs.interests if covers(cur, i)]
                alt = min(cheaper, key=lambda c: (-sum(covers(c, i) for i in lost), c.cost_pp,
                                                  -_score(c, prefs, None, weather, 0, city)))
                picks[k] = (alt, alt.duration_min, _why(alt, prefs, 0))
                swapped = True
                break
        if not swapped:
            free = [k for k in range(len(picks)) if not serves_must(picks[k][0], prefs)]
            if len(picks) > 2 and free:
                picks.pop(max(free, key=lambda k: picks[k][0].cost_pp))
            elif len(picks) > 1 and any(picks[k][0].cost_pp > 0 for k in free):   # keep the must-have alone
                picks.pop(max(free, key=lambda k: picks[k][0].cost_pp))
            elif len(picks) > 1:   # nothing left to trim but must-haves: budget wins
                priciest = max(range(len(picks)), key=lambda k: picks[k][0].cost_pp)
                cheaper = [c for c in pool if c.id not in taken and c.cost_pp < picks[priciest][0].cost_pp]
                if cheaper:
                    alt = min(cheaper, key=lambda c: (c.cost_pp, -_score(c, prefs, None, weather, 0, city)))
                    picks[priciest] = (alt, alt.duration_min, _why(alt, prefs, 0))
                else:
                    picks.pop(priciest)
            else:
                break
        picks = _fit_time(picks, prefs, city)
        plan = schedule(picks, prefs, city)
    shut = {s.candidate_id for s in plan.stops
            if (c := next((x for x in pool if x.id == s.candidate_id), None)) and open_ok(c, wd, to_min(s.start), to_min(s.end)) is False}
    if shut and len(exclude) < 12:   # plan again around places that would be closed when we arrive
        return rule_plan(prefs, candidates, weather, city, exclude | shut)
    # the backup plan keeps the same hard rules the checker holds the model to: no crowded place when the user
    # avoids crowds, no outdoor stop during rainy hours, nothing outdoors when they asked for indoor only
    rainy = weather.get("rainy_hours", []) or []
    by_id = {c.id: c for c in pool}
    hard = set()
    for s in plan.stops:
        c = by_id.get(s.candidate_id)
        if c is None:
            continue
        sh, eh = to_min(s.start) // 60, (to_min(s.end) - 1) // 60
        if (prefs.avoid_crowds and c.crowded) or (prefs.indoor_only and not c.indoor) \
                or (not c.indoor and any(sh <= h <= eh for h in rainy)):
            hard.add(c.id)
    if hard and len(exclude) < 12:
        used_ids = {s.candidate_id for s in plan.stops}
        spare = [c for c in pool if c.id not in used_ids and not (prefs.avoid_crowds and c.crowded)
                 and (c.indoor or not rainy)]
        if len(spare) >= len(hard):
            return rule_plan(prefs, candidates, weather, city, exclude | hard)
    plan.composed_by = "rules"
    day = prefs.day_label.split(", ")[-1].split(" ")[0] if prefs.day_label else "day"
    plan.title = f"{'A calm' if prefs.energy == 'low' else 'An easy'} {day} in {city}"
    plan.summary = "Built from nearby places that match what you asked for, with times and costs worked out."
    return plan


def _floor(c: Candidate) -> int:
    return max(MIN_STOP, MIN_MINUTES.get(c.category, 0))


def _fit_time(picks: list[tuple[Candidate, int, str]], prefs: Preferences, city: str) -> list[tuple[Candidate, int, str]]:
    """Shrink stays (never a show below its running time), then drop a stop, until the plan fits the time.
    A show is the last thing dropped: a film night without the film is not the plan they asked for."""
    limit = int(prefs.hours * 60)
    picks = list(picks)
    while picks:
        plan = schedule(picks, prefs, city)
        over = plan.total_minutes - limit
        if over <= 0:
            return picks
        flexible = sum(max(0, m - _floor(c)) for c, m, _ in picks)
        if flexible >= over:
            ratio = over / flexible
            picks = [(c, max(_floor(c), math.floor(m - (m - _floor(c)) * ratio)), w) for c, m, w in picks]
            if schedule(picks, prefs, city).total_minutes < plan.total_minutes:
                continue
        shows = [i for i, (c, _, _) in enumerate(picks) if c.category in MIN_MINUTES]
        drop = next((i for i in range(len(picks) - 1, -1, -1) if i not in shows), len(picks) - 1)
        picks = picks[:drop] + picks[drop + 1:]
    return picks


def backup_text(plan: Plan, prefs: Preferences, candidates: list[Candidate], weather: dict, city: str) -> str:
    used = {s.candidate_id for s in plan.stops}
    outdoor = [s for s in plan.stops if s.candidate_id in {c.id for c in candidates if not c.indoor}]
    indoor = [c for c in candidates if c.indoor and c.kind == "activity" and c.id not in used
              and not (prefs.avoid_crowds and c.crowded)]
    if outdoor and indoor:
        alt = max(indoor, key=lambda c: sum(1 for i in prefs.interests if matches(c, i)) - (c.cost_pp > prefs.budget / 3))
        return (f"If it rains or {outdoor[0].title} feels too much, swap it for {alt.name}"
                f"{' in ' + alt.area if alt.area else ''} (indoors, about {fmt_money(alt.cost_pp, prefs.currency)}).")
    spare = [c for c in candidates if c.id not in used and c.kind == "food" and not (prefs.avoid_crowds and c.crowded)]
    if spare:
        c = spare[0]
        return f"If a place is full, {c.name}{' in ' + c.area if c.area else ''} is a nearby alternative."
    return "If anything is closed, the map links help you find the nearest similar place."


# ---------- model writer ----------

COMPOSE_TASK = prompts.load("compose")

REVISE_PREFIX = "Fix option 1 and return the full JSON again, every option included.\n"


def candidate_table(candidates: list[Candidate], currency: str, wd: int | None = None) -> str:
    lines = []
    for c in candidates:
        flags = []
        if c.step_free is not None:
            flags.append("step-free" if c.step_free else "not step-free")
        if c.category in ADULTS_ONLY:
            flags.append("bar")
        if c.hours and wd is not None and opening.day_text(c.hours, wd):
            flags.append(opening.day_text(c.hours, wd))
        if c.crowded:
            flags.append("often crowded")
        if c.veg_friendly is True:
            flags.append("veg-friendly")
        if c.veg_friendly is False:
            flags.append("not veg")
        if c.kind == "event":
            flags.append(c.note[:100])
        elif c.note:
            flags.append(c.note[:60])
        lines.append(" | ".join([c.id, c.name, c.kind, c.category, c.area or "-", fmt_money(c.cost_pp, currency),
                                 str(c.duration_min), "indoor" if c.indoor else "outdoor", "; ".join(flags) or "-"]))
    return "\n".join(lines)


def compose_input(prefs: Preferences, candidates: list[Candidate], weather: dict, change: str = "",
                  on_screen: list[str] | None = None) -> str:
    you = {
        "day": prefs.day_label, "budget": fmt_money(prefs.budget, prefs.currency), "hours": prefs.hours,
        "start": prefs.start_time, "energy": prefs.energy, "mood": prefs.mood, "occasion": prefs.occasion,
        "interests": prefs.interests, "vegetarian": prefs.vegetarian, "avoid_crowds": prefs.avoid_crowds,
        "indoor_only": prefs.indoor_only, "step_free": prefs.step_free, "other": prefs.other_constraints,
        "people": prefs.people, "kids": prefs.kids,
    }
    if prefs.people > 1:
        you["budget"] += f" in total for {prefs.people} people; place costs are per person"
    text = (f"You: {json.dumps(you, ensure_ascii=False)}\n"
            f"Weather: {weather.get('text')} Rainy hours: {weather.get('rainy_hours') or 'none'}\n"
            f"Places:\n{candidate_table(candidates, prefs.currency, weekday(prefs))}")
    if change:
        text += f"\nPlan on screen (ids in order): {', '.join(on_screen or [])}\nChange: <user>{change}</user>"
    return text


def options_of(data: dict | None) -> list[dict]:
    """The model's options as a list, whether it sent {"options": [...]} or one plan on its own."""
    if not isinstance(data, dict):
        return []
    opts = data.get("options")
    if isinstance(opts, list):
        return [o for o in opts if isinstance(o, dict)][:7]
    return [data] if "stops" in data else []


def picks_from_model(data: dict, by_id: dict[str, Candidate]) -> tuple[list[tuple[Candidate, int, str]], list[str]]:
    if isinstance(data, dict) and "options" in data:
        data = (options_of(data) or [{}])[0]
    picks, unknown = [], []
    for row in (data.get("stops") or [])[:5]:
        if not isinstance(row, dict):
            continue
        cid = str(row.get("id", "")).strip()
        c = by_id.get(cid)
        if c is None:
            unknown.append(cid or "(blank)")
            continue
        try:
            minutes = int(row.get("minutes") or c.duration_min)
        except (TypeError, ValueError):
            minutes = c.duration_min
        floor = max(MIN_STOP, MIN_MINUTES.get(c.category, 0))   # a film is never squeezed into an hour
        picks.append((c, max(floor, min(minutes, 300)), _clean(str(row.get("why", "")))))
    return picks, unknown


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()[:320]


def finish(plan: Plan, data: dict) -> Plan:
    if isinstance(data, dict) and "options" in data:
        data = (options_of(data) or [{}])[0]
    plan.label = _clean(str(data.get("label", "")))[:40]
    plan.title = _clean(str(data.get("title", "")))[:80] or plan.title
    summary = _clean(str(data.get("summary", "")))
    if len(summary) > 360:   # cut at a sentence end, never mid-word
        summary = summary[:360].rsplit(". ", 1)[0].rstrip(".") + "."
    plan.summary = summary or plan.summary
    raw = data.get("tradeoffs") or []
    raw = [raw] if isinstance(raw, str) else raw   # a model sometimes returns one string, not a list
    plan.tradeoffs = [_clean(str(t))[:240] for t in raw if t][:3]
    plan.backup = _clean(str(data.get("backup", "")))[:300]
    return plan


async def model_draft(llm: LLMClient, prefs: Preferences, candidates: list[Candidate], weather: dict,
                      feedback: str = "", previous: dict | None = None, *, persona: str = "", change: str = "",
                      on_screen: list[str] | None = None, max_tokens: int = 900, options: int = 1) -> dict:
    n = 1 if change else max(1, min(options, 3))
    user = compose_input(prefs, candidates, weather, change, on_screen)
    if feedback and previous is not None:
        user += f"\n\n{REVISE_PREFIX}Option 1 broke these checks:\n{feedback}\nYour last answer: {json.dumps(previous, ensure_ascii=False)}"
    system = (persona + "\n\n" if persona else "") + COMPOSE_TASK.format(n=n if n > 1 else "one")
    out = await llm.chat_contract(system, user, ComposeOut, max_tokens=max_tokens, temperature=0.4,
                                  label="revise" if feedback else "compose")
    return out.model_dump()


# ---------- swap, "not for me" and re-timing (round 6) ----------

def drop_avoided(candidates: list[Candidate], avoid: list[str]) -> list[Candidate]:
    """Leave out places the person marked "not for me" (matched on the name, case and spacing ignored)."""
    gone = {re.sub(r"\s+", " ", a).strip().lower() for a in avoid if a and a.strip()}
    return [c for c in candidates if re.sub(r"\s+", " ", c.name).strip().lower() not in gone] if gone else candidates


def attach_alternatives(plan: Plan, pool: list[Candidate], prefs: Preferences, weather: dict, city: str,
                        k: int = 3) -> Plan:
    """Give every stop up to k real places it could be swapped for: same kind, not already planned, open
    that day, affordable within what the budget leaves, ranked by the planner's score and closeness."""
    wd = weekday(prefs)
    people = max(1, prefs.people)
    used = {s.candidate_id for s in plan.stops}
    spare = max(0.0, prefs.budget - plan.total_cost) / people
    for stop in plan.stops:
        here = stop.place
        group = {"food"} if stop.kind == "food" else {"activity", "event"}
        options = [c for c in pool if c.id not in used and c.kind in group and not closed_all_day(c, wd)
                   and c.cost_pp <= stop.cost + spare
                   and not (prefs.kids and c.category in ADULTS_ONLY) and not (prefs.step_free and c.step_free is False)]

        def rank(c: Candidate) -> float:
            km = haversine_km((here.lat, here.lon), (c.lat, c.lon)) if here and None not in (here.lat, here.lon, c.lat, c.lon) else 3.0
            return _score(c, prefs, None, weather, prefs.budget / people, city) - min(km, 15) * 0.4
        stop.alternatives = sorted(options, key=rank, reverse=True)[:k]
    for day in plan.extra_days:
        attach_alternatives(day, pool, prefs, weather, city, k)
    return plan


def reschedule(prefs: Preferences, places: list[tuple[Candidate, int, str]], city: str,
               alternatives: list[list[Candidate]] | None = None) -> Plan:
    """Re-time a plan after a swap. No model call: the same arithmetic and checks every plan goes through."""
    plan = schedule(places, prefs, city)
    known = {c.id: c for c, _, _ in places}
    plan.issues = validate(plan, prefs, known, {})
    for stop, alts in zip(plan.stops, alternatives or []):
        stop.alternatives = [a for a in alts if a.id not in known][:3]
    plan.composed_by = "rules"
    return plan


# ---------- what a place is known for, and when ----------

BEST_TIME_WORDS = {"sunrise": "sunrise", "sunset": "sunset", "morning": "the morning", "afternoon": "the afternoon",
                   "evening": "the evening", "night": "the night"}


def _replan(plan: Plan, order: list[Stop], prefs: Preferences, city: str) -> Plan:
    """The same stops in a new order or from a new start, re-timed; the plan's words and checks carry over."""
    picks = [(s.place, max(10, to_min(s.end) - to_min(s.start)), s.why) for s in order if s.place is not None]
    fresh = schedule(picks, prefs, city)
    for new, old in zip(fresh.stops, order):
        new.alternatives, new.speciality, new.timing_note = old.alternatives, old.speciality, old.timing_note
    return plan.model_copy(update={"stops": fresh.stops, "total_cost": fresh.total_cost,
                                   "total_minutes": fresh.total_minutes})


def sunrise_start(sun: dict, spot: Candidate, before: int = 20) -> str:
    """When to be at a sunrise spot: a little before sunrise, never before the gates open."""
    arrive = to_min(sun["sunrise"]) - before
    if spot.opens:
        arrive = max(arrive, to_min(spot.opens))
    return to_hhmm(arrive)


def _event_at_its_time(plan: Plan, prefs: Preferences, city: str) -> Plan:
    """An event with a start time ("from 7:30 PM") goes last in the day and begins at that time, never in the
    afternoon before it has started. The wait before it is free time, so the day's active hours stay as planned."""
    idx = next((i for i, s in enumerate(plan.stops) if s.place is not None and s.place.kind == "event"
                and s.place.opens), None)
    if idx is None:
        return plan
    stop = plan.stops[idx]
    opens = to_min(stop.place.opens)
    if to_min(stop.start) >= opens - 15:
        stop.timing_note = stop.timing_note or f"Starts at {to_hhmm(opens)}."
        return plan
    if len(plan.stops) > 1:
        order = [s for i, s in enumerate(plan.stops) if i != idx] + [stop]
        plan = _replan(plan, order, prefs, city)
    last = plan.stops[-1]
    length = max(30, to_min(last.end) - to_min(last.start))
    begin = max(to_min(last.start), opens)
    if begin + length > 24 * 60 - 1:
        length = max(30, 24 * 60 - 1 - begin)
    last.start, last.end = to_hhmm(begin), to_hhmm(begin + length)
    last.timing_note = f"Starts at {to_hhmm(opens)}, so it closes the day."
    return plan


def time_specials(plan: Plan, prefs: Preferences, city: str, sun: dict, by_id: dict[str, Candidate],
                  weather: dict) -> Plan:
    """Put each place at the time it is known for. A sunset stop moves to the slot nearest sunset when the
    day covers it; otherwise the stop says when it is best. Every stop shows what it is known for."""
    if not plan.stops:
        return plan
    for s in plan.stops:
        if s.place is not None and s.place.speciality and not s.speciality:
            s.speciality = s.place.speciality
    sunset = to_min(sun["sunset"]) if sun.get("sunset") else None
    target_idx = next((i for i, s in enumerate(plan.stops) if s.place is not None and s.place.best_time == "sunset"), None)
    if sunset is not None and target_idx is not None and len(plan.stops) > 1:
        begin, end = to_min(plan.stops[0].start), to_min(plan.stops[-1].end)
        want = sunset - 40
        if begin - 30 <= want <= end:
            best, best_gap = plan, abs(to_min(plan.stops[target_idx].start) - want)
            stop = plan.stops[target_idx]
            rest = [s for i, s in enumerate(plan.stops) if i != target_idx]
            for pos in range(len(plan.stops)):
                order = rest[:pos] + [stop] + rest[pos:]
                trial = _replan(plan, order, prefs, city)
                errors = [i for i in validate(trial, prefs, by_id, weather) if i.severity == "error"]
                gap = abs(to_min(trial.stops[pos].start) - want)
                if not errors and gap < best_gap:
                    best, best_gap = trial, gap
            plan = best
    plan = _event_at_its_time(plan, prefs, city)
    for s in plan.stops:
        when = s.place.best_time if s.place is not None else ""
        start, end = to_min(s.start), to_min(s.end)
        if when == "sunset" and sunset is not None:
            s.timing_note = (f"Timed for sunset at {to_hhmm(sunset)}." if start <= sunset + 10 and end >= sunset - 30
                             else f"Best around sunset, which is at {to_hhmm(sunset)} that day.")
        elif when == "sunrise" and sun.get("sunrise"):
            rise = to_min(sun["sunrise"])
            s.timing_note = (f"Timed for sunrise at {sun['sunrise']}." if start <= rise <= end + 10
                             else f"Best at sunrise ({sun['sunrise']} that day), worth an early start another time.")
        elif when == "morning" and start >= 11 * 60:
            s.timing_note = "Best earlier in the morning."
        elif when == "evening" and end <= 17 * 60:
            s.timing_note = "Best in the evening."
    return plan


# ---------- the planner going back on a misread ----------

_NUMBERS = {"budget": (1.0, 1e8), "hours": (0.5, 24.0), "people": (1.0, 50.0)}
_LIMITS = ("kids", "vegetarian", "avoid_crowds", "step_free", "indoor_only")
_SAY = {"budget": "your budget", "hours": "your time", "people": "how many are going", "kids": "kids coming",
        "vegetarian": "vegetarian food", "avoid_crowds": "no crowds", "step_free": "step-free access",
        "indoor_only": "indoors only"}


def said_as(fix: str) -> str:
    """'avoid_crowds=True' as the user would say it: 'no crowds'."""
    return _SAY.get(fix.split("=")[0], fix.split("=")[0])


def apply_corrections(prefs: Preferences, corrections: list[dict], words: str) -> list[str]:
    """Take the planner's fixes to what the first step read, but only where the user's own words back them.

    A fix counts when the words it quotes are in the message, and it can only set a number inside sane bounds or
    turn a limit on (kids, vegetarian, no crowds...). It never turns a limit off, so a misreading model cannot make
    a plan looser than the user asked. Returns a line per fix made, for the log and the plan's assumptions.
    """
    low = " ".join((words or "").lower().split())
    done = []
    for c in corrections or []:
        field, value, said = c.get("field"), c.get("value"), " ".join(str(c.get("said") or "").lower().split())
        if not said or said not in low:
            continue
        if field in _NUMBERS and isinstance(value, (int, float)) and not isinstance(value, bool):
            lo, hi = _NUMBERS[field]
            new = int(value) if field == "people" else float(value)
            if not lo <= new <= hi or getattr(prefs, field) == new:
                continue
            setattr(prefs, field, new)
            if field == "budget":
                prefs.budget_assumed = False
        elif field in _LIMITS and value is True and not getattr(prefs, field):
            setattr(prefs, field, True)
        else:
            continue
        done.append(f"{field}={getattr(prefs, field)}")
        prefs.assumptions.append(f'I went back to your words for {_SAY[field]} ("{c.get("said")}").')
    return done
