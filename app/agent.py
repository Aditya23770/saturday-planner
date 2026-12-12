"""The agent loop: understand → gather (in parallel) → draft → check → revise → answer.

It is a fixed graph rather than a free-roaming tool loop on purpose. A free loop needs one model call per
tool decision (6 to 8 calls back to back, 15 to 30 seconds). Here the model makes 2 calls in the usual case
(read the request, draft the plan) and a third only when the checker finds a problem, while the data tools
run at the same time. Every step is streamed to the browser as it happens, which is the trace.
"""

import asyncio
import time
from collections.abc import AsyncIterator

import httpx

from app.config import Settings
from app.llm import LLMClient, LLMError
from app.schemas import Candidate, Plan, PlanRequest, Preferences
from app.tools import events as events_tool
from app.tools import geo, places, planning, weather
from app.tools.preferences import fmt_money, parse_city, understand
from app.tools.geo import KNOWN_CITIES, canonical_city

MAX_REVISIONS = 2


def step(sid: str, label: str, status: str, detail: str = "", ms: int | None = None, tool: str = "") -> dict:
    event = {"type": "step", "id": sid, "label": label, "status": status, "detail": detail, "tool": tool}
    if ms is not None:
        event["ms"] = ms
    return event


def _ms(t0: float) -> int:
    return int((time.perf_counter() - t0) * 1000)


def generic_candidates(prefs: Preferences) -> list[Candidate]:
    """Last resort when no place data could be fetched: honest, unnamed suggestions."""
    from app.tools.costs import typical
    rows = [
        ("gen-park", "A large park or lakeside near you", "park", "activity"),
        ("gen-museum", "A museum or gallery in the city centre", "museum", "activity"),
        ("gen-cafe", "A quiet cafe with a vegetarian menu" if prefs.vegetarian else "A quiet cafe nearby", "cafe", "food"),
        ("gen-meal", "A well-reviewed local restaurant" + (" (vegetarian)" if prefs.vegetarian else ""),
         "veg_restaurant" if prefs.vegetarian else "restaurant", "food"),
        ("gen-books", "An independent bookshop", "bookshop", "activity"),
    ]
    out = []
    for cid, name, cat, kind in rows:
        cost, minutes, indoor = typical(cat, prefs.currency)
        out.append(Candidate(id=cid, name=name, kind=kind, category=cat, cost_pp=cost, duration_min=minutes,
                             indoor=indoor, veg_friendly=True if kind == "food" else None, source="general idea"))
    return out


async def run(req: PlanRequest, settings: Settings, http: httpx.AsyncClient,
              llm: LLMClient | None) -> AsyncIterator[dict]:
    started = time.perf_counter()

    # Start the city lookup now if the city is already obvious, so it overlaps with reading the request.
    early_city = canonical_city(req.city or req.answers.get("city", "") or parse_city(req.text) or "") if (
        req.city or req.answers.get("city") or parse_city(req.text)) else ""
    geo_task = asyncio.create_task(geo.geocode(early_city, http)) if early_city else None

    # 1. parse_user_preferences
    yield step("understand", "Understanding your request", "running", tool="parse_user_preferences")
    t0 = time.perf_counter()
    prefs, questions, how = await understand(req, llm)
    detail = "Read with the model" if how == "model" else (
        "Read with rules (model not configured)" if llm is None else "Read with rules (model unavailable)")
    yield step("understand", "Understanding your request", "done", detail, _ms(t0), "parse_user_preferences")
    yield {"type": "prefs", "prefs": prefs.model_dump(exclude={"search_queries"})}

    if questions:
        if geo_task:
            geo_task.cancel()
        yield {"type": "clarify", "questions": [q.model_dump() for q in questions]}
        yield {"type": "done", "stats": _stats(started, llm)}
        return

    city = prefs.city
    # 2. locate the city
    yield step("locate", f"Finding {city} on the map", "running", tool="geocode")
    t0 = time.perf_counter()
    try:
        if geo_task is None or early_city != city:
            if geo_task:
                geo_task.cancel()
            geo_task = asyncio.create_task(geo.geocode(city, http))
        loc = await geo_task
    except Exception:
        loc = None
    if loc is None:
        yield step("locate", f"Finding {city} on the map", "failed", f"Could not find {city}.", _ms(t0), "geocode")
        yield {"type": "clarify", "questions": [{"id": "city", "text": f"I couldn't find {city}. Which city did you mean?",
                                                  "options": list(KNOWN_CITIES)[:5]}]}
        yield {"type": "done", "stats": _stats(started, llm)}
        return
    yield step("locate", f"Finding {city} on the map", "done",
               f"{loc['lat']:.3f}, {loc['lon']:.3f}", _ms(t0), "geocode")

    offset = KNOWN_CITIES.get(city, {}).get("utc_offset", 5.5 if prefs.currency == "INR" else 0)
    day = weather.plan_date(offset)

    # 3. gather data in parallel: weather, places, events
    labels = {"weather": ("Checking Saturday's weather", "get_weather"),
              "places": ("Finding places on OpenStreetMap", "get_activity_options + get_food_options"),
              "events": ("Searching this weekend's events", "search_events")}

    async def get_weather():
        return await weather.saturday_forecast(loc["lat"], loc["lon"], day, http)

    async def get_places():
        return await places.osm_places(loc["lat"], loc["lon"], prefs.interests, prefs.vegetarian, prefs.currency, http)

    async def get_events():
        return await events_tool.search_events(city, prefs.interests, day.isoformat(), prefs.currency,
                                               prefs.search_queries, settings.firecrawl_api_key,
                                               settings.search_api_key, http)

    for key, (label, tool) in labels.items():
        yield step(key, label, "running", tool=tool)
    t0 = time.perf_counter()
    tasks = {asyncio.create_task(_named(k, f)): k for k, f in
             (("weather", get_weather), ("places", get_places), ("events", get_events))}
    results: dict[str, object] = {}
    for coro in asyncio.as_completed(list(tasks)):
        key, value = await coro
        results[key] = value
        label, tool = labels[key]
        ms = _ms(t0)
        if isinstance(value, Exception):
            fallback = {"weather": "Forecast unavailable; the plan keeps an indoor backup.",
                        "places": "OpenStreetMap did not answer in time; using a fallback list.",
                        "events": "Event search unavailable; planning with mapped places only."}[key]
            yield step(key, label, "fallback", f"{fallback} ({reason(value)})", ms, tool)
        else:
            if key == "weather":
                detail = f"Forecast for {value['date']} loaded"
            elif key == "places":
                detail = f"{len(value)} places nearby"
            else:
                leads, provider = value
                detail = f"{len(leads)} leads via {provider}"
            yield step(key, label, "done", detail, ms, tool)

    start_hour = int(prefs.start_time[:2])
    wx = weather.summarise(None if isinstance(results.get("weather"), Exception) else results.get("weather"),
                           start_hour, prefs.hours)
    yield {"type": "weather", "weather": wx}

    found = results.get("places")
    source_note = ""
    if isinstance(found, Exception) or not found:
        curated = places.curated_places(city, prefs.currency)
        if curated:
            found, source_note = curated, "curated"
            yield step("places", labels["places"][0], "fallback", f"Using {len(curated)} curated places for {city}",
                       None, labels["places"][1])
        else:
            found, source_note = generic_candidates(prefs), "generic"
            yield step("places", labels["places"][0], "fallback",
                       "No place data reachable; using general ideas you can match locally", None, labels["places"][1])
    ev = results.get("events")
    leads = [] if isinstance(ev, Exception) or not ev else ev[0]
    if leads:
        yield {"type": "leads", "events": [{"name": c.name, "url": c.url, "note": c.note} for c in leads]}

    candidates = list(found) + leads
    by_id = {c.id: c for c in candidates}

    # 4. estimate_cost is applied inside schedule(); 5. generate + validate (+ revise)
    plan: Plan | None = None
    if llm is not None:
        yield step("draft", "Drafting the plan", "running", tool="generate_plan")
        t0 = time.perf_counter()
        data, feedback = None, ""
        for attempt in range(MAX_REVISIONS + 1):
            try:
                data = await planning.model_draft(llm, prefs, candidates, wx, feedback, data)
            except LLMError as exc:
                sid = "draft" if attempt == 0 else f"revise{attempt}"
                yield step(sid, "Drafting the plan" if attempt == 0 else "Fixing the plan", "fallback",
                           f"{exc} Switching to the rule-based planner.", _ms(t0), "generate_plan")
                plan = None
                break
            picks, unknown = planning.picks_from_model(data, by_id)
            if attempt == 0:
                yield step("draft", "Drafting the plan", "done", f"{len(picks)} stops proposed", _ms(t0), "generate_plan")
            picks = planning._fit_time(picks, prefs, city) if picks else picks
            plan = planning.finish(planning.schedule(picks, prefs, city), data)
            plan.composed_by = "model"
            yield step(f"check{attempt}", "Checking the plan" if attempt == 0 else "Re-checking the plan", "running",
                       tool="validate_plan")
            t1 = time.perf_counter()
            issues = planning.validate(plan, prefs, by_id, wx)
            issues += [planning.Issue(code="unknown_place", severity="error",
                                      message=f"'{u}' is not one of the listed places.") for u in unknown]
            errors = [i for i in issues if i.severity == "error"]
            plan.issues = issues
            if not errors:
                yield step(f"check{attempt}", "Checking the plan" if attempt == 0 else "Re-checking the plan", "done",
                           "Within budget, time and your constraints" + (
                               f" ({len(issues)} note{'s' if len(issues) != 1 else ''})" if issues else ""),
                           _ms(t1), "validate_plan")
                break
            yield step(f"check{attempt}", "Checking the plan" if attempt == 0 else "Re-checking the plan", "failed",
                       "; ".join(e.message for e in errors[:3]), _ms(t1), "validate_plan")
            if attempt == MAX_REVISIONS:
                plan = None
                yield step("repair", "Still not right after 2 fixes", "fallback",
                           "Switching to the rule-based planner, which enforces every limit.", None, "generate_plan")
                break
            feedback = "\n".join(f"- {e.message}" for e in errors)
            yield step(f"revise{attempt + 1}", "Fixing the plan", "running", f"Asking the model to fix {len(errors)} "
                       f"problem{'s' if len(errors) != 1 else ''}", tool="generate_plan")
            t0 = time.perf_counter()
    else:
        yield step("draft", "Drafting the plan", "skipped", "Model not configured; using the rule-based planner",
                   tool="generate_plan")

    if plan is None:
        t0 = time.perf_counter()
        yield step("rules", "Building the plan with rules", "running", tool="generate_plan (rules)")
        plan = planning.rule_plan(prefs, candidates, wx, city)
        plan.issues = planning.validate(plan, prefs, by_id, wx)
        errors = [i for i in plan.issues if i.severity == "error"]
        yield step("rules", "Building the plan with rules", "done" if not errors else "failed",
                   "Within budget, time and your constraints" if not errors else
                   "; ".join(e.message for e in errors[:2]), _ms(t0), "generate_plan (rules)")

    if not plan.tradeoffs:
        plan.tradeoffs = _rule_tradeoffs(prefs, plan, wx)
    if not plan.backup:
        plan.backup = planning.backup_text(plan, prefs, candidates, wx, city)
    plan.weather_note = wx["text"]
    if source_note == "curated":
        plan.tradeoffs.append("Live map data was unavailable, so these come from a curated list. Check hours before you go.")
    elif source_note == "generic":
        plan.tradeoffs.append("No place data could be reached, so these are general ideas rather than named places.")
    yield {"type": "plan", "plan": plan.model_dump(), "assumptions": prefs.assumptions,
           "budget": prefs.budget, "currency": prefs.currency, "hours": prefs.hours,
           "budget_text": fmt_money(prefs.budget, prefs.currency)}
    yield {"type": "done", "stats": _stats(started, llm)}


def _rule_tradeoffs(prefs: Preferences, plan: Plan, wx: dict) -> list[str]:
    out = []
    if prefs.energy == "low":
        out.append("Kept it to a few unhurried stops because you're tired, instead of packing more in.")
    if prefs.avoid_crowds:
        out.append("Skipped the famous, busy spots for calmer ones nearby.")
    if wx.get("rain_risk") in ("high", "some"):
        out.append("Favoured indoor places because of the rain forecast.")
    left = prefs.budget - plan.total_cost
    if left > 0:
        out.append(f"Leaves about {fmt_money(left, prefs.currency)} of the budget spare for extras or a ride home.")
    return out[:3]


def reason(exc: Exception) -> str:
    """A short, safe description of why a tool failed, for the trace."""
    if isinstance(exc, httpx.TimeoutException) or isinstance(exc, asyncio.TimeoutError):
        return "timed out"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError):
        return "could not connect"
    return exc.__class__.__name__


async def _named(key: str, fn) -> tuple[str, object]:
    try:
        return key, await fn()
    except Exception as exc:  # each tool fails on its own; the agent falls back per tool
        return key, exc


def _stats(started: float, llm: LLMClient | None) -> dict:
    stats = {"total_ms": _ms(started), "llm_calls": 0}
    if llm is not None:
        u = llm.usage
        stats.update({"llm_calls": u.calls, "input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
                      "cached_tokens": u.cached_tokens, "llm_ms": u.ms, "model": llm.model})
    return stats
