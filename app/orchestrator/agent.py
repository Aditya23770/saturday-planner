"""The agent loop: understand → gather (in parallel) → draft → check → revise → answer.

The first model call is a router: it checks safety and scope, reads intent (plan, edit, help, chat) and
pulls out preferences. Help, chat and refusals end there, with no tools run.

It is a fixed graph rather than a free-roaming tool loop on purpose. A free loop needs one model call per
tool decision (6 to 8 calls back to back, 15 to 30 seconds). Here the model makes 2 calls in the usual case
(read the request, draft the plan) and a third only when the checker finds a problem, while the data tools
run at the same time. Every step is streamed to the browser as it happens, which is the trace.
"""

import asyncio
import hashlib
import logging
import json
import re
import time
from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta, timezone

import httpx

from app import prompts
from app.agents import planner as planner_agent
from app.agents import writer as writer_agent
from app.contracts import Candidate, JourneyInfo, PickOut, Plan, PlanRequest, Preferences
from app.core import budget as budget_tool
from app.core.config import Settings
from app.core.llm import LLMClient, LLMError
from app.contracts.tool_io import ResearchOut, WebPlacesOut
from app.core.store import Store, trip_record, trip_text
from app.contracts.models import PreviousPlan, SpendIdea, Turn
from app.tools import events as events_tool
from app.tools import fx, research
from app.orchestrator import report as report_tool
from app.tools import explore, geo, getaways, places, planning, sun, travel, weather
from app.tools import nudges as nudge_tool
from app.tools import weeks as weeks_tool
from app.tools import breakdown as breakdown_tool
from app.tools import moods as mood_tool
from app.tools.geo import KNOWN_CITIES, canonical_city
from app.tools.preferences import (
    PERSONA,
    refusal_message,
    day_label,
    fmt_money,
    help_reply,
    parse_city,
    understand,
)

logger = logging.getLogger(__name__)


_log = logging.getLogger("saunter.trace")




def step(sid: str, label: str, status: str, detail: str = "", ms: int | None = None, tool: str = "") -> dict:
    event = {"type": "step", "id": sid, "label": label, "status": status, "detail": detail, "tool": tool}
    if ms is not None:
        event["ms"] = ms
    if status != "running":   # the trace in the server logs, so a live run can be checked step by step
        _log.info("step %s %s %s%s", sid, status, (detail or "")[:160], f" ({ms} ms)" if ms is not None else "")
    return event


_INTERNALS = re.compile(r"\b(json|tools?|prompts?|models?|llm|api|functions?|tokens?|schema|system|router)\b", re.I)


def status(text: str, fallback: str) -> dict:
    """One plain line for the loader. The model writes it when it can; anything that leaks internals is replaced."""
    line = re.sub(r"\s+", " ", str(text or "")).strip().strip('"')
    if not line or len(line) > 80 or _INTERNALS.search(line) or "<" in line:
        line = fallback
    return {"type": "status", "text": line}


def _add_min(hhmm: str, minutes: int) -> str:
    h, m = map(int, hhmm.split(":"))
    total = min(h * 60 + m + int(minutes), 23 * 60 + 30)
    return f"{total // 60:02d}:{total % 60:02d}"


def _ms(t0: float) -> int:
    return int((time.perf_counter() - t0) * 1000)


def places_radius(base: int, days: int) -> int:
    """How far to search for places: the usual radius for a day, wider for each extra day of a longer stay
    (a week in a city needs places beyond its centre), up to 15 km."""
    return base if days <= 1 else min(15000, int(base * (1 + (days - 1) / 2)))


_RANGE_DASH = re.compile(r"(?<=\d)\s*[–—]\s*(?=[₹$€£]?\d)")


def _undash(obj):
    """No em or en dashes in what the user reads: a number range reads "to", any other dash becomes a comma."""
    if isinstance(obj, str):
        if obj.startswith("http"):
            return obj
        s = _RANGE_DASH.sub(" to ", obj)
        return re.sub(r"\s*[—–]\s*", ", ", s).replace(", ,", ",")
    if isinstance(obj, list):
        return [_undash(x) for x in obj]
    if isinstance(obj, dict):
        return {k: (v if k in ("url", "id", "candidate_id") else _undash(v)) for k, v in obj.items()}
    return obj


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


def _mentions_day(text: str, d: date) -> bool:
    """Does an event lead's title or excerpt name this day ("Sat", "20 Dec", "December 20")?"""
    low = text.lower()
    mon = d.strftime("%b").lower()
    return bool(re.search(rf"\b{d.day}(st|nd|rd|th)?\s*{mon}|{mon}[a-z]*\s*{d.day}\b|\b{d.strftime('%a').lower()}\b", low))


def _today(req: PlanRequest) -> tuple[date, datetime]:
    """The user's local date and time, from the city they mention (India by default)."""
    name = canonical_city(req.city or parse_city(req.text) or "") if (req.city or parse_city(req.text)) else ""
    offset = KNOWN_CITIES.get(name, {}).get("utc_offset", 5.5)
    now = datetime.now(timezone.utc) + timedelta(hours=offset)
    return now.date(), now


async def _safe_geocode(name: str, http: httpx.AsyncClient) -> dict | None:
    """A map lookup that never stops the plan: a failure is no result, and the step after it falls back."""
    try:
        return await geo.geocode(name, http)
    except Exception:
        logger.warning("map lookup failed for %r", name, exc_info=True)
        return None


async def run(req: PlanRequest, settings: Settings, http: httpx.AsyncClient,
              llm: LLMClient | None, examples: list[str] | None = None) -> AsyncIterator[dict]:
    started = time.perf_counter()
    today, now = _today(req)
    persona = PERSONA.format(app=settings.app_name)

    # This conversation's own memory (Redis, keyed by the browser's session id). The browser keeps the last few
    # turns too; after a reload it has none, so the session's sliding window fills them back in.
    store = Store(settings.redis_url, req.session_id)
    saved_turns, trip = (await asyncio.gather(store.turns(), store.get_json("trip"))) if store.on else ([], None)
    if not req.history and saved_turns:
        # the browser forgot the conversation (a reload): the session brings back its last turns and, when a
        # plan was on screen, that plan, so "make day 2 calmer" still changes this trip
        req.history = [Turn(**t) for t in saved_turns[-6:]]
        if req.previous is None and trip and (trip.get("previous") or {}).get("stop_ids"):
            try:
                req.previous = PreviousPlan(**trip["previous"])
            except Exception:
                pass
    if store.on:
        logger.info("session memory: %d turns, trip %s", len(saved_turns), "yes" if trip else "no")
    if not trip and req.previous and len(req.previous.days) > 1:
        # no saved trip (memory off or expired): the browser's copy of every day stands in for it
        old = req.previous.prefs or {}
        trip = {"city": old.get("city", ""), "days_asked": old.get("days") or len(req.previous.days),
                "ask": "", "days": [{"label": "", "stops": [n for n in d if n][:8]} for d in req.previous.days]}

    # Start the city lookup now if the city is already obvious, so it overlaps with reading the request.
    early_city = canonical_city(req.city or req.answers.get("city", "") or parse_city(req.text) or "") if (
        req.city or req.answers.get("city") or parse_city(req.text)) else ""
    geo_task = asyncio.create_task(geo.geocode(early_city, http)) if early_city and req.lat is None else None

    # 1. understand + guardrails (model call 1)
    yield step("understand", "Understanding your request", "running", tool="parseUserPreferences")
    t0 = time.perf_counter()
    prefs, questions, how, route = await understand(req, llm, today, settings.app_name, settings.history_window,
                                                    settings.router_max_tokens)
    logger.info("gate: safety %s, scope %s, intent %s, context %s (%s)", route.safety, route.scope, route.intent,
                route.context or "-", how)
    if route.safety != "ok" or route.intent in ("help", "chat") or route.scope == "out":
        if geo_task:
            geo_task.cancel()
        # label from scope first: the model sometimes calls an off-topic ask "chat"; a greeting stays chat
        kind = ("refused" if route.safety != "ok" else "help" if route.intent == "help"
                else "out_of_scope" if route.scope == "out" else "chat")
        yield step("understand", "Understanding your request", "done", {
            "refused": "Not something I can help with", "help": "A question about what I do",
            "chat": "Just chatting", "out_of_scope": "Outside what I plan"}.get(kind, "Read"), _ms(t0),
            "parseUserPreferences")
        text = route.reply
        if route.safety != "ok":
            text = refusal_message(route.safety)
        elif not text:
            text = help_reply(settings.app_name, req, examples or []) if kind in ("help", "out_of_scope") else (
                "Happy to help. Tell me where you are and how much time you have, and I'll plan something.")
        yield {"type": "reply", "kind": kind, "text": text,
               "suggestions": (examples or [])[:2] if kind != "chat" or not req.history else []}
        if kind != "refused":
            await _remember(store, req.text, text)
        yield {"type": "done", "stats": _stats(started, llm)}
        return

    is_edit = route.intent == "edit" and bool(req.previous and req.previous.stop_ids)
    follow_up = ""
    if is_edit and prefs.days >= 2:
        # a follow-up on a trip of several days ("I asked for 3 days", "make day 2 calmer") brings back the
        # whole trip with the change made, never one loose day that drops the rest
        follow_up, is_edit = (route.edit or req.text).strip()[:200], False
    # The first layer decides whether the trip on screen belongs to this request. A new trip gets none of it:
    # no saved trip, no memory tool for the planner, no earlier turns in the notes. A different city is a new
    # trip whatever the model said (the rule is the floor).
    new_trip = route.context == "new_trip" or bool(
        trip and trip.get("city") and prefs.city and str(trip["city"]).strip().lower() != prefs.city.strip().lower())
    if new_trip:
        follow_up, is_edit, trip = "", False, None
    logger.info("context: %s (new trip %s, follow-up %s)", route.context or "-", new_trip, bool(follow_up))
    detail = ("Read with the model" if how == "model" else
              "Read with rules (model not configured)" if llm is None else "Read with rules (model unavailable)")
    if is_edit:
        detail = f"Changing your plan: {route.edit or req.text[:80]}"
    yield step("understand", "Understanding your request", "done", detail, _ms(t0), "parseUserPreferences")
    yield {"type": "prefs", "prefs": prefs.model_dump(exclude={"search_queries", "web_pages"})}
    if not questions:
        yield status(route.status, f"Planning {prefs.day_label or 'your day'} in {prefs.city}" if prefs.city
                     else "Planning your day")

    if questions:
        if geo_task:
            geo_task.cancel()
        yield {"type": "clarify", "questions": [q.model_dump() for q in questions]}
        await _remember(store, req.text, "I asked: " + " ".join(q.text for q in questions))
        yield {"type": "done", "stats": _stats(started, llm)}
        return

    city = prefs.city
    # If a plan for today starts in the past, move it to the next half hour.
    if prefs.date == today.isoformat():
        h, m = map(int, prefs.start_time.split(":"))
        if h * 60 + m < now.hour * 60 + now.minute + 20:
            mins = now.hour * 60 + now.minute + 30
            mins = (mins + 29) // 30 * 30
            if mins < 23 * 60:
                prefs.start_time = f"{mins // 60:02d}:{mins % 60:02d}"
                prefs.assumptions.append(f"It's already past the start time, so the plan starts at {prefs.start_time}.")

    # 1b. a day trip or a weekend away: pick destinations, then plan each one as an option
    if prefs.trip in ("day_trip", "weekend") and getaways.has_getaways(city) and not is_edit:
        state: dict = {}
        async for event in _trip(prefs, route, settings, http, llm, persona, state, req.avoid):
            yield event
        if state.get("planned"):
            if geo_task:
                geo_task.cancel()
            await _remember(store, req.text, f"I planned day-trip options from {city}.")
            yield {"type": "done", "stats": _stats(started, llm)}
            return

    # 2. locate: the city centre is where places are searched. A shared position is only the starting point,
    # for travel times and the first leg, never a limit to places right around it.
    yield step("locate", f"Finding {city} on the map", "running", tool="geocodeCity")
    t0 = time.perf_counter()
    loc = None
    start = None
    map_busy = False
    centre = KNOWN_CITIES.get(city)
    area = prefs.area if prefs.area and prefs.area.strip().lower() != city.strip().lower() else ""
    if area:
        # The first layer read a neighbourhood inside a city ("HSR Layout" in Bangalore): search around it, and
        # keep the city centre if the map cannot place it in that city.
        try:
            inside = await geo.geocode(f"{area}, {city}", http)
        except Exception:
            inside = None
        hub = centre or (await _safe_geocode(city, http))
        if inside and hub and geo.haversine_km((hub["lat"], hub["lon"]), (inside["lat"], inside["lon"])) <= 60:
            loc = {"lat": inside["lat"], "lon": inside["lon"]}
        elif hub:
            loc = {"lat": hub["lat"], "lon": hub["lon"]}
            prefs.assumptions.append(f"I couldn't place {area} on the map, so I searched around {city} centre.")
    if loc is None and centre is not None:
        loc = {"lat": centre["lat"], "lon": centre["lon"]}
    elif loc is None:
        # Read without the model: a shared position names the city you are in, so look the name up inside it
        # first and a neighbourhood such as "HSR" lands in Bangalore, not in a town of the same name elsewhere.
        # The model says this itself (the "area" it reads), so its reading is never second-guessed here. A city
        # abroad or a trip away is never a neighbourhood of where you are ("Bangkok, Bangalore" once matched a
        # street in Bangalore).
        near = geo.nearest_city(req.lat, req.lon, 80) if req.lat is not None and req.lon is not None else None
        abroad = city in geo.TRAVEL_HUBS or bool(prefs.country) or prefs.plan_type == "trip_away"
        if near and near != city and not abroad and how != "model":
            inside = await _safe_geocode(f"{city}, {near}", http)
            hub = KNOWN_CITIES[near]
            if inside and geo.haversine_km((hub["lat"], hub["lon"]), (inside["lat"], inside["lon"])) <= 60:
                prefs.area = prefs.area or city
                city = prefs.city = near
                loc = {"lat": inside["lat"], "lon": inside["lon"]}
        if loc is None:
            try:
                if geo_task is None or early_city != city:
                    if geo_task:
                        geo_task.cancel()
                    geo_task = asyncio.create_task(geo.geocode(city, http))
                loc = await geo_task
            except geo.MapBusy:
                map_busy = True
                loc = None
            except Exception:
                loc = None
        geo_task = None
    if req.lat is not None and req.lon is not None:
        here = (req.lat, req.lon)
        if loc is not None and geo.haversine_km(here, (loc["lat"], loc["lon"])) <= 60:
            start = here
        elif loc is None and geo.nearest_city(req.lat, req.lon) == city:
            start = here                   # the city was read from where you are, and the map lookup failed
            loc = {"lat": req.lat, "lon": req.lon}
    if geo_task:
        geo_task.cancel()
    if loc is None and map_busy:
        # the map services refused us (too many lookups), so the place may be fine: say so, don't ask which city
        yield step("locate", f"Finding {city} on the map", "failed", "The map services are busy right now.", _ms(t0),
                   "geocodeCity")
        yield {"type": "reply", "kind": "help", "text": f"I couldn't look up {city} just now because the map services are busy. "
                                        "Please try again in a minute."}
        yield {"type": "done", "stats": _stats(started, llm)}
        return
    if loc is None:
        yield step("locate", f"Finding {city} on the map", "failed", f"Could not find {city}.", _ms(t0), "geocodeCity")
        yield {"type": "clarify", "questions": [{"id": "city", "text": f"I couldn't find {city}. Which city did you mean?",
                                                  "options": list(KNOWN_CITIES)[:5]}]}
        yield {"type": "done", "stats": _stats(started, llm)}
        return
    yield step("locate", f"Finding {city} on the map", "done",
               (f"{city} centre, starting from your location" if start else f"{loc['lat']:.3f}, {loc['lon']:.3f}"),
               _ms(t0), "geocodeCity")

    day = date.fromisoformat(prefs.date)
    # a sunrise in the city: start just before it, unless you chose a start time yourself
    if (not prefs.start_given and not is_edit and prefs.days == 1 and prefs.trip not in ("day_trip", "weekend")
            and (prefs.sun_event == "sunrise" or "sunrise" in req.text.lower()
                 or mood_tool.wants(prefs.moods, "sunrise"))):
        rise = sun.times(loc["lat"], loc["lon"], day, KNOWN_CITIES.get(city, {}).get("utc_offset"))["sunrise"]
        if rise:
            begin = (planning.to_min(rise) - 30) // 15 * 15
            old = prefs.start_time
            prefs.start_time = planning.to_hhmm(begin)
            if prefs.end_by and planning.to_min(prefs.end_by) > begin + 60:   # "back by noon" still holds
                prefs.hours = round((planning.to_min(prefs.end_by) - begin) / 60, 2)
            prefs.assumptions = [a for a in prefs.assumptions if not a.startswith("No start time given")]
            prefs.assumptions.append(f"Sunrise is at {rise}, so the plan starts at {prefs.start_time} instead of {old}.")
    long_stay = prefs.days >= 2 and not is_edit
    # 16 to 30 days are planned week by week: the first week day by day, the money over the whole stay
    span_days = max(prefs.days, prefs.total_days) if long_stay and prefs.weeks else prefs.days
    trip_total = prefs.budget
    if long_stay:   # each day is planned against its share of the budget
        prefs.budget = round(trip_total / span_days, 2)
    stay_days = [day + timedelta(days=i) for i in range(prefs.days)] if long_stay else []

    # 3. gather data in parallel: weather, places, events
    labels = {"weather": (f"Checking the weather for {prefs.day_label}", "getWeather"),
              "places": ("Finding places on OpenStreetMap", "getActivityOptions"),
              "events": ("Searching events on that day", "getEventOptions"),
              "persona": (f"Reading what {city} is about", "getPlaceSummary")}

    span = [date.fromisoformat(d) for d in prefs.range]
    if span:
        labels["weather"] = (f"Checking the weather for {len(span)} days", "getWeather")
        labels["events"] = ("Searching events across those days", "getEventOptions")

    async def get_weather():
        if span:   # one call for the whole span; the chosen day reuses it
            return await weather.range_forecast(loc["lat"], loc["lon"], span[0], span[-1], http)
        if stay_days and (stay_days[0] - today).days <= 15:   # a longer stay: every day it can see
            last = min(stay_days[-1], today + timedelta(days=15))
            return await weather.range_forecast(loc["lat"], loc["lon"], stay_days[0], last, http)
        return await weather.saturday_forecast(loc["lat"], loc["lon"], day, http)

    cache_names: dict[str, str] = {}

    others = [c for c in (prefs.route or []) if c.lower() != city.lower()] if long_stay and not prefs.weeks else []
    centres: dict[str, tuple[float, float]] = {}

    async def get_places():
        # a follow-up in the same conversation reuses the places already found here (no map search again)
        n = prefs.days if long_stay else 1
        name = f"places:{loc['lat']:.3f},{loc['lon']:.3f}:{n}:" + _digest(
            sorted(prefs.interests), prefs.vegetarian, prefs.currency, others)
        cache_names["places"] = name
        hit = await store.get_json(name)
        if hit:
            try:
                rows = [Candidate.model_validate(c) for c in hit]
                if follow_up:   # the places the last plan used, including the ones the planner added itself
                    have = {c.id for c in rows}
                    for row in await store.get_json("places:last") or []:
                        try:
                            c = Candidate.model_validate(row)
                        except Exception:
                            continue
                        if c.id not in have:
                            rows.append(c)
                            have.add(c.id)
                logger.info("session places hit: %d", len(rows))
                return rows
            except Exception:
                pass
        found = await places.osm_places(loc["lat"], loc["lon"], prefs.interests, prefs.vegetarian, prefs.currency,
                                        http, places_radius(settings.places_radius_m, n), settings.places_timeout_s,
                                        days=n)
        if others:   # a trip through several cities: each other city's places too, tagged with their city
            found += await _route_places(others, prefs, settings, http, centres, {c.id for c in found})
        if follow_up:   # a change to the trip keeps the places it already had, so unchanged days can stay
            have = {c.id for c in found}
            for row in await store.get_json("places:last") or []:
                try:
                    c = Candidate.model_validate(row)
                except Exception:
                    continue
                if c.id not in have:
                    found.append(c)
                    have.add(c.id)
        if found:
            await store.set_json(name, [c.model_dump() for c in found])
            await store.set_json("places:last", [c.model_dump() for c in found])
        return found

    async def get_events():
        # the event leads cost web-search credits, so a follow-up in the same conversation reuses them
        when = f"{span[0].isoformat()}..{span[-1].isoformat()}" if span else prefs.date
        name = "events:" + _digest(city, sorted(prefs.interests), when, prefs.currency)
        hit = await store.get_json(name)
        if hit and hit.get("rows"):
            try:
                rows = [Candidate.model_validate(c) for c in hit["rows"]]
                logger.info("session events hit: %d", len(rows))
                return rows, str(hit.get("provider", "web")) + " (cached)"
            except Exception:
                pass
        if follow_up:   # a change to the trip keeps its event leads (a New Year's party) without searching again
            last = await store.get_json("events:last")
            if last and last.get("rows"):
                try:
                    rows = [Candidate.model_validate(c) for c in last["rows"]]
                    return rows, str(last.get("provider", "web")) + " (cached)"
                except Exception:
                    pass
        rows, provider = await events_tool.search_events(city, prefs.interests, when, prefs.currency,
                                                         prefs.search_queries, settings.firecrawl_api_key,
                                                         settings.search_api_key, http, settings.events_timeout_s,
                                                         pages=None if follow_up and not prefs.web_pages else prefs.web_pages)
        if rows and provider != "skipped":
            saved = {"rows": [c.model_dump() for c in rows], "provider": provider.replace(" (cached)", "")}
            await store.set_json(name, saved)
            await store.set_json("events:last", saved)
        return rows, provider

    async def get_persona():
        return await explore.place_summary(city, http, timeout=min(6.0, settings.places_timeout_s))

    # a trip away: how to get here from the home city, door to door, by the nearest airport, station or bus stand
    origin = canonical_city(prefs.origin) if prefs.origin and not is_edit else ""
    far_away = (req.lat is not None and req.lon is not None and start is None
                and geo.haversine_km((req.lat, req.lon), (loc["lat"], loc["lon"])) > 150)
    if not origin and far_away and not is_edit:   # you shared where you are, and it is far from here
        origin = geo.nearest_city(req.lat, req.lon, 80) or "your location"
    if origin and origin.lower() != city.lower():
        labels["travel"] = (f"Comparing ways to get here from {origin}", "getTravelOptions")
    elif prefs.days >= 2 and not is_edit and re.search(r"\b(trip|travel|visit|holiday|vacation|fly|flight)", req.text, re.I):
        prefs.assumptions.append("Tell me where you're travelling from and I'll add the best way to get here.")

    async def get_travel():
        if origin == "your location":
            o = {"lat": req.lat, "lon": req.lon}
        else:
            o = await geo.geocode(origin, http)
        if not o:
            return None
        home = (o["lat"], o["lon"])
        if req.lat is not None and req.lon is not None and geo.haversine_km((req.lat, req.lon), home) <= 80:
            home = (req.lat, req.lon)   # start from where you are, not the city centre
        here = (loc["lat"], loc["lon"])
        if geo.haversine_km(home, here) < 80:
            return None
        hubs_from, hubs_to = await asyncio.gather(travel.find_hubs(home, http), travel.find_hubs(here, http))
        return travel.options(origin, city, home, here, prefs.currency, prefs.people, hubs_from, hubs_to,
                              prefer=prefs.travel_mode, budget=trip_total)

    trip_search = research.trip_queries(prefs, origin, city) if settings.firecrawl_api_key and not is_edit else []
    if trip_search:
        labels["research"] = ("Looking up what the trip really costs", "searchWeb")

    async def get_research():
        # today's exchange rates load beside the search (free, cached 12 hours), so foreign page prices convert
        asyncio.create_task(fx.ensure(http))
        name = "research:" + _digest(trip_search)
        hit = await store.get_json(name)
        if not hit and follow_up:
            # a change to the trip keeps the fares and stay prices it already showed (same city, same pages),
            # so the costs don't jump and no search credits are spent again
            last = await store.get_json("research:last") or {}
            if str(last.get("city", "")).lower() == city.lower():
                hit = last.get("pages")
        if hit:
            logger.info("session research hit: %d pages", len(hit))
            return hit
        pages = await _research_pages()
        if pages:
            await store.set_json(name, pages)
            await store.set_json("research:last", {"city": city, "pages": pages})
        return pages

    async def _research_pages():
        # each search keeps what it found by the deadline: a slow fare search no longer loses the stay pages
        # the whole list runs at once: costs (getting there, the nights) and the itinerary for each city
        jobs = [asyncio.create_task(research.scrape_search(q, settings.firecrawl_api_key, http,
                                                           timeout=research.SEARCH_SECONDS - 1.5))
                for q in trip_search]
        done, late = await asyncio.wait(jobs, timeout=research.SEARCH_SECONDS - 1)
        for job in late:
            job.cancel()
        pages, urls = [], set()
        for q, job in zip(trip_search, jobs):
            if job not in done or job.cancelled() or job.exception() is not None:
                continue
            group = job.result()
            for pg in group if isinstance(group, list) else []:
                if pg["url"] not in urls:
                    urls.add(pg["url"])
                    pages.append({**pg, "purpose": "places" if research.is_itinerary(q) else "costs"})
        return pages

    for key, (label, tool) in labels.items():
        yield step(key, label, "running", tool=tool)
    t0 = time.perf_counter()
    tasks = {asyncio.create_task(_named(k, f)): k for k, f in
             (("weather", get_weather), ("places", get_places), ("events", get_events), ("persona", get_persona))
             + ((("travel", get_travel),) if "travel" in labels else ())
             + ((("research", get_research),) if "research" in labels else ())}
    results: dict[str, object] = {}
    pending = set(tasks)
    deadline = time.perf_counter() + max(settings.places_timeout_s, settings.events_soft_deadline_s) + 1
    # reading the trip's cost pages (search plus scrape) gets longer: on a trip away the money depends on it
    research_deadline = time.perf_counter() + research.SEARCH_SECONDS
    while pending:
        # Events have a soft deadline: once weather and places are in and the deadline passes, plan without them.
        waiting_on = {tasks[t] for t in pending}
        until = research_deadline if time.perf_counter() >= deadline and waiting_on == {"research"} else deadline
        timeout = max(0.05, until - time.perf_counter())
        done, pending = await asyncio.wait(pending, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            key, value = task.result()
            results[key] = value
            label, tool = labels[key]
            ms = _ms(t0)
            if isinstance(value, Exception):
                fallback = {"weather": "No forecast for that date yet; planning for fair weather, with an indoor backup.",
                            "places": "OpenStreetMap did not answer in time; using a fallback list.",
                            "events": "Event search unavailable; planning with mapped places only.",
                            "persona": "No summary of the place found; planning from what you asked.",
                            "travel": "Could not compare the ways to get here; the plan covers the trip itself.",
                            "research": "Couldn't read cost pages; using typical prices."}[key]
                yield step(key, label, "fallback", f"{fallback} ({reason(value)})", ms, tool)
            elif key == "weather":
                yield step(key, label, "done", f"Forecast for {value['date']} loaded" if "date" in value
                           else f"Forecast for {len(value)} days loaded", ms, tool)
            elif key == "places":
                yield step(key, label, "done", f"{len(value)} places nearby", ms, tool)
            elif key == "travel":
                yield step(key, label, "done" if value else "skipped",
                           value.why[:160] if value else "Close enough that no long journey is needed", ms, tool)
            elif key == "research":
                yield step(key, label, "done" if value else "skipped",
                           f"{len(value)} pages found and read" if value else "No useful pages found", ms, tool)
            elif key == "persona":
                known = ", ".join(value.get("known_for") or []) if isinstance(value, dict) else ""
                yield step(key, label, "done" if known else "skipped",
                           f"Known for {known}" if known else "No clear summary found", ms, tool)
            else:
                leads, provider = value
                if provider == "skipped":
                    yield step(key, label, "skipped", "Not needed for this plan", ms, tool)
                else:
                    yield step(key, label, "done", f"{len(leads)} leads via {provider}", ms, tool)
        if pending and time.perf_counter() >= deadline:
            late = {t for t in pending if tasks[t] != "research" or time.perf_counter() >= research_deadline}
            for task in late:
                task.cancel()
                key = tasks[task]
                label, tool = labels[key]
                yield step(key, label, "fallback", "Took too long; planning without it.", _ms(t0), tool)
            pending = pending - late

    start_hour = int(prefs.start_time[:2])
    if span:
        # 3b. compare the days, pick the best, then plan that one (a tapped day pins it next time)
        forecasts = results.get("weather") if isinstance(results.get("weather"), dict) else {}
        ev_rows = results.get("events")
        ev_rows = [] if isinstance(ev_rows, (Exception, type(None))) else ev_rows[0]
        rows = []
        for d in span:
            summary = weather.summarise(forecasts.get(d.isoformat()), start_hour, prefs.hours)
            mentions = sum(1 for c in ev_rows if _mentions_day(f"{c.name} {c.note}", d))
            score, why = weather.score_day(summary, mentions)
            rows.append({"date": d.isoformat(), "label": day_label(d, today), "score": score, "reason": why})
        best = max(rows, key=lambda r: (r["score"], -span.index(date.fromisoformat(r["date"]))))
        for r in rows:
            r["picked"] = r is best
        prefs.date, prefs.day_label = best["date"], best["label"]
        results["weather"] = forecasts.get(best["date"]) or results.get("weather")
        others = [r for r in rows if r is not best]
        yield step("compare", f"Comparing {len(span)} days", "done", f"{best['label']} looks best", None, "compareDays")
        yield {"type": "days", "days": rows, "picked": best["date"],
               "text": f"{best['label']} looks best: {best['reason'].lower()}."
                       + (f" Next best is {others[0]['label']}." if len(others) == 1 else "")}
    stay_forecasts: dict = {}
    if stay_days and isinstance(results.get("weather"), dict) and "hours" not in results["weather"]:
        stay_forecasts = results["weather"]
        results["weather"] = stay_forecasts.get(prefs.date)
    wx = weather.summarise(None if isinstance(results.get("weather"), (Exception, type(None))) else results.get("weather"),
                           start_hour, prefs.hours)
    yield {"type": "weather", "weather": wx}

    found = results.get("places")
    sources = []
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
    else:
        sources.append("Places from OpenStreetMap")
    if not isinstance(results.get("weather"), (Exception, type(None))):
        sources.append("Forecast from Open-Meteo")
    ev = results.get("events")
    leads = [] if isinstance(ev, (Exception, type(None))) or not ev else ev[0]
    if leads:
        sources.append(f"Event leads from {ev[1].replace(' (cached)', '')}")
        fresh = [c for c in leads if not events_tool.is_stale(f"{c.name} {c.url}", c.note, span or stay_days or [day])]
        if fresh:   # a lead about an earlier year is not worth showing
            yield {"type": "leads", "events": [_undash({"name": c.name, "url": c.url, "note": c.note}) for c in fresh]}

    # web research, step two: a model reads the scraped pages (event pages and the trip's cost pages) and keeps
    # what the plan needs, each fact with its page. The planner and the writer both get it.
    found_pages = events_tool.pages_for(leads[:3])
    trip_pages = results.get("research") if isinstance(results.get("research"), list) else []
    itinerary_pages = [pg for pg in trip_pages if pg.get("purpose") == "places"]
    found_pages += [pg for pg in trip_pages if pg.get("purpose") != "places"
                    and pg["url"] not in {f["url"] for f in found_pages}]
    notes = None
    web_places = None
    places_job = None
    if itinerary_pages and llm is not None:
        # the itinerary pages are read beside the cost pages; the planner plans from what they recommend
        last = await store.get_json("webplaces:last") if follow_up else None
        if last and str(last.get("city", "")).lower() == city.lower() and last.get("out"):
            try:
                web_places = WebPlacesOut.model_validate(last["out"])
            except Exception:
                web_places = None
        if web_places is None:
            places_job = asyncio.create_task(research.places_from_pages(llm, prefs, itinerary_pages, origin, city))
    room = started + settings.total_seconds - settings.writer_seconds - 18 - time.perf_counter()
    if llm is not None and found_pages and room > 5:
        t0 = time.perf_counter()
        yield step("research", "Reading the pages I found", "running", tool="summarisePages")
        notes = None
        if follow_up:   # a change to the trip keeps the fares and prices it already showed, read the same way
            last = await store.get_json("notes:last") or {}
            if str(last.get("city", "")).lower() == city.lower() and last.get("notes"):
                try:
                    notes = ResearchOut.model_validate(last["notes"])
                except Exception:
                    notes = None
        if notes is None:
            try:
                notes = await asyncio.wait_for(research.summarise(llm, prefs, found_pages, origin, city),
                                               timeout=min(14.0, room))
            except asyncio.TimeoutError:
                notes = None
            if notes:
                await store.set_json("notes:last", {"city": city, "notes": notes.model_dump()})
        if notes and research.foreign(notes, prefs.currency):
            try:   # usually loaded already beside the search; wait briefly if not
                await asyncio.wait_for(fx.ensure(http), timeout=fx.TIMEOUT)
            except asyncio.TimeoutError:
                pass
        research.convert_prices(notes, prefs.currency)
        if notes:
            _log.info("research rates %s prices %s", fx.status(),
                      [(p.label[:30], p.amount, p.currency, p.amount_inr) for p in notes.prices])
            _log.info("research fares %s stay %s daily %s", [(f.mode, f.low, f.high, f.currency, f.one_way) for f in notes.fares],
                      notes.stay_per_night and (notes.stay_per_night.low, notes.stay_per_night.high, notes.stay_per_night.currency),
                      notes.daily_spend and (notes.daily_spend.low, notes.daily_spend.high, notes.daily_spend.currency))
        yield step("research", "Reading the pages I found", "done" if notes else "skipped",
                   f"{len(notes.facts) + len(notes.fares)} facts from {len(found_pages)} pages" if notes
                   else "Couldn't summarise the pages in time; using typical prices.", _ms(t0), "summarisePages")
        if notes:
            sources.append(f"Costs and details checked against {len(found_pages)} travel and booking sites")
    if places_job is not None:
        t0 = time.perf_counter()
        yield step("itinerary", "Reading itineraries from travel sites", "running", tool="summarisePages")
        room = started + settings.total_seconds - settings.writer_seconds - 18 - time.perf_counter()
        try:
            web_places = await asyncio.wait_for(places_job, timeout=max(3.0, min(16.0, room)))
        except (asyncio.TimeoutError, Exception):
            places_job.cancel()
            web_places = None
        if web_places and web_places.places:
            await store.set_json("webplaces:last", {"city": city, "out": web_places.model_dump()})
        yield step("itinerary", "Reading itineraries from travel sites", "done" if web_places else "skipped",
                   f"{len(web_places.places)} places from {len(itinerary_pages)} pages" if web_places
                   else "No itinerary pages could be read in time", _ms(t0), "summarisePages")
    if web_places and web_places.places:
        sources.append(f"Places recommended by {len(itinerary_pages)} travel sites")

    # a listing page ("events in Pune this weekend") is a lead to browse, not a stop to put in the plan
    # and a lead about another date or a festival in another month (Dev Diwali in December) is stale
    plan_days = span or stay_days or [day]
    candidates = list(found) + [c for c in leads if not events_tool.is_listing(c.name, c.url)
                                and not events_tool.is_stale(f"{c.name} {c.url}", c.note, plan_days)]
    if long_stay:
        candidates += research.activity_candidates(notes, prefs.currency, {c.name.lower() for c in candidates})
    if web_places and web_places.places:
        have = {c.name.lower() for c in candidates}
        web = research.web_place_candidates(web_places, city, prefs.currency, have)
        for other in prefs.route if long_stay else []:   # the other cities of the route, each place tagged with its city
            web += research.web_place_candidates(web_places, other, prefs.currency, have, tag=other)
        if web and source_note == "generic":
            # the map had nothing: plan from the places the travel sites recommend, not placeholders
            candidates = [c for c in candidates if not c.id.startswith("gen-")] + web
            source_note = "web"
        else:
            candidates += web
    candidates = planning.drop_avoided(candidates, req.avoid)   # places marked "not for me" never come back
    # what is already planned stays offered: the stops on screen and every day of the saved trip
    planned = set(req.previous.stop_ids) | {n.lower() for d in req.previous.days for n in d} if req.previous else set()
    planned |= {str(n).lower() for d in ((trip or {}).get("days") or []) for n in (d.get("stops") or [])}
    candidates = usable_places(candidates, prefs, long_stay, keep=planned)
    by_id = {c.id: c for c in candidates}
    on_screen = [i for i in (req.previous.stop_ids if is_edit and req.previous else []) if i in by_id]
    change = (route.edit or req.text) if is_edit else ""

    # 4. the planner agent (ReAct over tagged text). It reads a context report (what you asked for, what each
    # step returned, what is missing), may rebuild the context with findNearby, searchWeb, addPlaces and
    # getPlaceSummary, checks drafts with estimateCost and validatePlan, and hands over a final plan that the
    # code checker holds to every limit.
    plan: Plan | None = None
    data = None
    want = 1 if is_edit else prefs.days if long_stay else settings.plan_options
    journey = results.get("travel") if isinstance(results.get("travel"), JourneyInfo) else None
    trip_away = bool(journey) or (long_stay and prefs.plan_type == "trip_away")
    nights = max(0, span_days - 1) if trip_away else 0
    stay_kind = travel.tier(trip_total / max(1, span_days), prefs.currency)
    rooms = -(-max(1, prefs.people) // 2)
    night = travel.night_price(stay_kind, prefs.currency, 0, city)
    seen_night = research.band_check(notes.stay_per_night if notes else None, prefs.currency, night,
                                     prefer_low=stay_kind != "hotel")
    if seen_night:
        night = round(seen_night, -1)
    essentials = 0.0
    if journey:
        seen = research.fare_check(notes, journey.mode, prefs.currency, journey.fare_low, journey.fare_high)
        if seen:
            old_mid = (journey.fare_low + journey.fare_high) / 2 or 1
            journey.fare_low, journey.fare_high = seen[0], seen[1]
            journey.round_trip_total = round(journey.round_trip_total * ((seen[0] + seen[1]) / 2) / old_mid, -1)
            journey.source = "web search"
            site = re.sub(r"^https?://(www[.])?", "", seen[2]).split("/")[0]
            journey.note = f"Fares checked against {site}; check live prices before you book."
        for opt in journey.others:   # the other ways get the page's fares too, so the comparison is fair
            seen_other = research.fare_check(notes, opt.mode, prefs.currency, opt.fare_low, opt.fare_high)
            if seen_other:
                opt.fare_low, opt.fare_high = seen_other[0], seen_other[1]
                if not seen:
                    site = re.sub(r"^https?://(www[.])?", "", seen_other[2]).split("/")[0]
                    journey.note = (f"{opt.mode.capitalize()} fares checked against {site}; the {journey.mode} fare is a"
                                    f" typical one worked out from the distance. Check live prices before you book.")
    if trip_away:   # getting there, the nights and each day's basics come out first; the days share the rest
        stay_guess = night * rooms * nights
        essentials = travel.essentials(prefs.currency, city, span_days, prefs.people)
        seen_daily = research.band_check(notes.daily_spend if notes else None, prefs.currency,
                                         essentials / max(1, span_days * prefs.people))
        fixed = (journey.round_trip_total if journey else 0) + stay_guess + essentials
        if prefs.budget_assumed:   # no budget given: what this trip usually costs, from the fares, rooms and daily
            # costs found above, with room on top for the things to do
            daily = seen_daily or essentials / max(1, span_days * prefs.people)
            picked = round(max(fixed + daily * span_days * max(1, prefs.people) * 0.6, fixed / 0.7),
                           -3 if prefs.currency == "INR" else -1)
            if picked > 0:
                trip_total = picked
                who = f" for {prefs.people}" if prefs.people > 1 else ""
                prefs.assumptions = [a for a in prefs.assumptions
                                     if not a.startswith("No budget given") and "covers getting there" not in a]
                prefs.assumptions.append(
                    f"No budget given, so I picked about {fmt_money(trip_total, prefs.currency)}{who}, what a"
                    f" mid-range trip like this usually costs: getting there and back, {nights} nights and each"
                    f" day's spending. Tell me a number and I'll replan.")
        left = trip_total - fixed
        floor = fixed + (seen_daily or essentials / max(1, span_days * prefs.people)) * span_days * max(1, prefs.people) * 0.5
        if floor > trip_total:
            prefs.assumptions.append(
                f"{fmt_money(trip_total, prefs.currency)} is tight for this trip: getting there, {nights} nights and"
                f" the daily basics come to about {fmt_money(round(floor, -2), prefs.currency)} on their own.")
        if left < trip_total * 0.2:
            if floor <= trip_total:
                prefs.assumptions.append(f"Getting there and the stay take most of the {fmt_money(trip_total, prefs.currency)}"
                                         f" budget, so the days are kept cheap.")
            left = trip_total * 0.2
        prefs.budget = round(left / max(1, span_days), 2)
    research_text = research.as_context(notes, currency=prefs.currency)
    if web_places and (web_places.summary or web_places.places):
        # what the itinerary pages say, summarised, goes to the planner as it is: it plans the days from this
        research_text = "\n\n".join(x for x in (research_text, research.itinerary_context(web_places)) if x)
    info = results.get("persona") if isinstance(results.get("persona"), dict) else {}
    place_persona = explore.persona_line(city, info)
    log = [("geocodeCity", f"{city} centre, starting from your location" if start else f"{city} centre"),
           ("getWeather", wx.get("text") or "no forecast"),
           ("getActivityOptions", f"{len(found)} places within {settings.places_radius_m / 1000:g} km"
            + (f" ({source_note} list)" if source_note else "")),
           ("getEventOptions", f"{len(leads)} web leads" if leads else "no leads")]
    report = report_tool.build(prefs, log, candidates, place_persona)
    if prefs.request:
        report = f"Standalone request: {prefs.request}\n" + report
    if prefs.route and long_stay and not prefs.weeks:
        split = route_split([city] + others, prefs.days)
        report += ("\n\nRoute, in order: " + ", then ".join([city] + others) + ". Split the days across these "
                   "cities in this order, with a travel morning when the city changes, and use the places tagged "
                   "with each city on its days (a place with no city tag is in " + city + "). A fair split: "
                   + "; ".join(f"{c}, {d} day{'s' if d != 1 else ''}" for c, d in split) + ".")
    if research_text:
        report += "\n\n" + research_text
    remembered = trip_text(trip) if trip and trip.get("city") == city and (
        follow_up or is_edit or route.intent == "edit") else ""
    if remembered:
        report += "\n\n" + remembered
    missing = report_tool.gaps(prefs, candidates)
    if missing:
        yield step("coverage", "Checking nothing is missing", "done",
                   "Missing: " + "; ".join(m.split(":")[0] for m in missing[:3]), None, "checkCoverage")
    else:
        yield step("coverage", "Checking nothing is missing", "done", "Every interest has a place", None,
                   "checkCoverage")
    # how much time and effort this request gets: the router's complexity reading, checked against the request
    budget = budget_tool.for_level(budget_tool.classify(prefs, said=prefs.complexity, is_edit=is_edit,
                                                        long_stay=long_stay), settings)
    logger.info("complexity %s: planner %gs, %d tools, %d redrafts, effort %s", budget.level, budget.planner_s,
                budget.max_tools, budget.retries, budget.effort or "as set")
    kit = explore.Kit(http=http, city=city, lat=loc["lat"], lon=loc["lon"], currency=prefs.currency,
                      firecrawl_key=settings.firecrawl_api_key,
                      # a trip may also search what each city is famous to eat, buy and do (findLocalSpecials)
                      searches_left=budget.searches if missing or (long_stay and trip_away) else 0,
                      results=settings.web_results_per_search, adds_left=settings.add_places_per_plan,
                      nearby_km=settings.nearby_max_km, timeout=min(8.0, settings.events_timeout_s),
                      search_timeout=settings.web_search_timeout_s,
                      centres=dict(centres))
    kit.seen_urls |= {pg["url"] for pg in trip_pages if pg.get("url")}
    if llm is not None:
        deadline = min(started + budget.total_s - budget.writer_s, time.perf_counter() + budget.planner_s)
        async for item in planner_agent.run(llm, prefs, candidates, wx, city, persona=persona, change=change,
                                            on_screen=on_screen, options=want, max_steps=settings.planner_max_steps,
                                            max_tools=budget.max_tools, retries=budget.retries, deadline=deadline,
                                            effort=budget.effort,
                                            max_tokens=(min(6000, settings.compose_max_tokens + 450 * (prefs.days - 1))
                                                        if long_stay else settings.compose_max_tokens),
                                            kit=kit, report=report, days=prefs.days if long_stay else 1, follow_up=follow_up, words=req.text,
                                            store=None if new_trip else store,
                                            keep=_kept_days(follow_up, trip) if remembered else None,
                                            changed=_named_days(follow_up, trip) if remembered else None,
                                            label="Changing the plan" if is_edit else "Planning with tools"):
            if isinstance(item, tuple):
                result = item[1]
                if result is not None:
                    plan, data = result.plan, result.data
                break
            yield item
    else:
        yield step("draft", "Drafting the plan", "skipped", "Model not configured; using the rule-based planner",
                   tool="generateFinalPlan")

    by_id = {c.id: c for c in candidates}   # the planner may have added places
    if store.on and cache_names.get("places") and candidates:
        # a follow-up must still know the places the planner found itself, or the kept days can't be kept
        rows = [c.model_dump() for c in candidates if c.source != "general idea"]
        await store.set_json(cache_names["places"], rows)
        await store.set_json("places:last", rows)
    keep = _kept_days(follow_up, trip) if remembered else {}
    kept_plan = None
    if plan is None and keep.get(1):   # the planner failed on a change: day 1 stays as it was
        kept_plan = _kept_plan(keep[1], prefs, candidates, by_id, wx, city)
        if kept_plan is not None:
            plan = kept_plan
            logger.info("day 1: kept as it was while the planner failed")
    if plan is None:
        t0 = time.perf_counter()
        yield step("rules", "Building the plan with rules", "running", tool="generateFinalPlan (rules)")
        held = {c.id for n, names in keep.items() if n > 1 for c in _by_names(names, candidates)}
        plan = planning.rule_plan(prefs, candidates, wx, city, exclude=held) if held else (
            planning.rule_plan(prefs, candidates, wx, city))
        plan.issues = planning.validate(plan, prefs, by_id, wx)
        errors = [i for i in plan.issues if i.severity == "error"]
        yield step("rules", "Building the plan with rules", "done" if not errors else "failed",
                   "Within budget, time and your constraints" if not errors else
                   "; ".join(e.message for e in errors[:2]), _ms(t0), "generateFinalPlan (rules)")

    # each place at the time it is known for: a viewpoint near sunset, and what every stop is famous for
    sun_times = sun.times(loc["lat"], loc["lon"], date.fromisoformat(prefs.date), KNOWN_CITIES.get(city, {}).get("utc_offset"))
    plan = planning.time_specials(plan, prefs, city, sun_times, by_id, wx)
    if not plan.tradeoffs:
        plan.tradeoffs = _rule_tradeoffs(prefs, plan, wx)
    if not plan.backup:
        plan.backup = planning.backup_text(plan, prefs, candidates, wx, city)
    plan.weather_note = wx["text"]
    plan.day_label = prefs.day_label
    first = by_id.get(plan.stops[0].candidate_id) if plan.stops else None
    if start is not None and first is not None and first.lat is not None:
        minutes = geo.leg(start, (first.lat, first.lon), city, prefs.currency)[0]
        plan.first_leg_min = minutes
        plan.leave_by = planning.to_hhmm(planning.to_min(plan.stops[0].start) - minutes)
    if source_note == "curated":
        sources.insert(0, "Places from a hand-picked list (live map data was unavailable)")
        plan.tradeoffs.append("Live map data was unavailable, so these come from a hand-picked list. Check hours before you go.")
    elif source_note == "web":
        plan.tradeoffs.append("The map had no places here, so these come from travel sites' itineraries. Each stop "
                              "links to the page that recommends it; check hours before you go.")
    elif source_note == "generic":
        sources.insert(0, "General ideas (no place data could be reached)")
        plan.tradeoffs.append("No place data could be reached, so these are general ideas rather than named places.")
    plan.sources = sources
    options = [plan]
    if long_stay:
        plan.extra_days = _more_days(plan, prefs, candidates, by_id, stay_forecasts, stay_days, city, loc,
                                     model_days=planning.options_of(data)[1:] if plan.composed_by == "model" else [],
                                     kept={n: v for n, v in keep.items() if n > 1}
                                     if plan.composed_by != "model" or kept_plan is not None else None)
        plan.label = (f"{span_days} days in {city}, week by week" if prefs.weeks
                      else f"{1 + len(plan.extra_days)} days in {city}")
        plan.title = f"Day 1: {plan.title}" if plan.title and not plan.title.startswith("Day 1") else plan.title
        if len(plan.extra_days) + 1 < prefs.days:
            prefs.assumptions.append(f"The places worth your time fill {1 + len(plan.extra_days)} days well, so the "
                                     f"other days are free to rest or wander; ask me for ideas for any of them.")
        plan.overview = _trip_overview(plan, prefs, stay_days, stay_forecasts)
        if follow_up:
            plan.overview.insert(0, f"Here's your whole {span_days if prefs.weeks else 1 + len(plan.extra_days)}-day trip again, "
                                    f"with your change worked in: \u201c{follow_up.rstrip(' .!?')}\u201d.")
        if prefs.weeks and stay_days:
            t0 = time.perf_counter()
            yield step("weeks", f"Outlining all {prefs.weeks} weeks", "running", tool="planWeeks")
            room = started + settings.total_seconds - settings.writer_seconds - 10 - time.perf_counter()
            plan.weeks = await weeks_tool.build(llm, plan, prefs, candidates, city, stay_days[0],
                                                persona=place_persona, research_text=research_text, room=room)
            by_model = sum(w.planned_by == "model" for w in plan.weeks[1:])
            yield step("weeks", f"Outlining all {prefs.weeks} weeks", "done",
                       f"{len(plan.weeks)} weeks, " + ("outlined by the planner" if by_model else "outlined from the places found"),
                       _ms(t0), "planWeeks")
            last = stay_days[0] + timedelta(days=span_days - 1)
            line = (f"Your {span_days} days: {stay_days[0].strftime('%a %-d %b')} to {last.strftime('%a %-d %b')},"
                    f" week by week, with week 1 planned day by day.")
            at = next((i for i, x in enumerate(plan.overview) if x.startswith("Your ")), None)
            if at is None:
                plan.overview.insert(1 if follow_up else 0, line)
            else:
                plan.overview[at] = line
        if stay_days and (stay_days[0] - today).days > 15:
            prefs.assumptions.append("The forecast only reaches 16 days ahead, so check the weather closer to the trip.")
    elif not is_edit:
        options += _more_options(plan, data, prefs, candidates, by_id, wx, city)
        for extra in options[1:]:
            extra.weather_note, extra.day_label, extra.sources = plan.weather_note, plan.day_label, sources
            extra.tradeoffs = extra.tradeoffs or _rule_tradeoffs(prefs, extra, wx)
            extra.backup = extra.backup or planning.backup_text(extra, prefs, candidates, wx, city)
        options = [options[0]] + [planning.time_specials(o, prefs, city, sun_times, by_id, wx) for o in options[1:]]
        if len(options) > 1 and not plan.label:
            plan.label = "Best fit"
    for option in options:   # what Swap offers on each stop; re-timed later with no model call
        planning.attach_alternatives(option, candidates, prefs, wx, city)
    if trip_away:
        t0 = time.perf_counter()
        stay = None
        if nights:
            yield step("stay", "Finding a place to stay near the plan", "running", tool="getStays")
            pts = [(s.place.lat, s.place.lon) for d in [plan] + plan.extra_days for s in d.stops
                   if s.place and s.place.lat is not None]
            centre = (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)) if pts else (loc["lat"], loc["lon"])
            stay = await travel.find_stay(centre, stay_kind, prefs.currency, nights, prefs.people, http, city=city)
            label = (f"{stay.name}, " + ("close to the stops" if stay.km_to_stops < 1 else
                                         f"{stay.km_to_stops:g} km from the stops")) if stay else ""
            if stay is None:
                stay = travel.stay_estimate(centre, stay_kind, prefs.currency, nights, prefs.people, city)
                label = "No hotel on the map nearby, so the nights use a typical price"
            if seen_night:
                stay.per_night = night * rooms
                stay.total = stay.per_night * nights
                band_cur = (notes.stay_per_night.currency or "").upper() if notes and notes.stay_per_night else ""
                stay.note = ("A typical price per night for hotels in the area"
                             + (f", converted from {band_cur} at {fx.note(band_cur, prefs.currency)}"
                                if band_cur and band_cur != prefs.currency.upper() else "")
                             + "; check live rates before you book.")
            yield step("stay", "Finding a place to stay near the plan", "done", label, _ms(t0), "getStays")
        plan.journey, plan.stay = journey, stay
        plan.essentials = essentials
        plan.abroad = prefs.abroad
        if journey and journey.source == "estimate":
            plan.sources.append("Travel times and fares are typical estimates, worked out from the distance")
    if notes:
        plan.sources.extend(u for u in notes.sources[:4] if u not in plan.sources)
    if prefs.budget_assumed and (long_stay or journey):
        # no budget given: the picked figure is a guess, so it grows to fit the trip once real prices are in
        spend = (plan.total_cost + sum(d.total_cost for d in plan.extra_days) + plan.essentials
                 + sum(w.cost for w in plan.weeks[1:])
                 + (plan.journey.round_trip_total if plan.journey else 0) + (plan.stay.total if plan.stay else 0))
        if spend > trip_total:
            step_to = 1000 if prefs.currency == "INR" else 10
            grown = -(-spend // step_to) * step_to
            prefs.assumptions = [a.replace(fmt_money(trip_total, prefs.currency), fmt_money(grown, prefs.currency))
                                 if a.startswith("No budget given") else a for a in prefs.assumptions]
            trip_total = grown
    total = trip_total if long_stay or journey else prefs.budget
    if plan.composed_by == "model" and data and llm is not None:
        # what the planner found worth eating, buying and trying there, each from a page it read in this request
        plan.spend_ideas = spend_ideas((data or {}).get("extras"), kit.seen_urls)
    used_ids = {s.candidate_id for d in [plan] + list(plan.extra_days) for s in d.stops}
    ideas = [i.title for i in plan.spend_ideas][:3] or [
        c.name for c in sorted((c for c in candidates if c.id not in used_ids and c.kind != "food"
                                and c.cost_pp > 0 and c.name), key=lambda c: -c.cost_pp)][:3]
    for o in options:   # where the money goes, from each option's own stops, stay and travel
        o.budget_breakdown = breakdown_tool.build(o, total, max(1, prefs.people), ideas=ideas,
                                                  days=1 + len(o.extra_days) if long_stay else 1,
                                                  currency=prefs.currency)
    follow_ups = nudge_tool.build(plan, prefs, candidates, by_id, wx, budget_total=total,
                                  trip_text=req.text if journey else "",
                                  dropped=(data or {}).get("dropped") if not is_edit else None,
                                  limit=settings.max_nudges)
    yield {"type": "plan", "plan": _undash(plan.model_dump()), "options": [_undash(o.model_dump()) for o in options],
           "nudges": follow_ups,
           "assumptions": prefs.assumptions,
           # the trip's whole budget goes back, never the day's share: a follow-up reads these prefs as its start
           "prefs": prefs.model_dump(exclude={"search_queries", "web_pages", "assumptions"})
                    | {"assumptions": prefs.assumptions, "budget": total},
           "budget": total, "currency": prefs.currency, "hours": prefs.hours, "days": 1 + len(plan.extra_days) if long_stay else 1,
           "budget_text": fmt_money(total, prefs.currency) + (f" across {prefs.days} days" if long_stay else "")
                          + (" with travel" if journey else ""),
           "edited": is_edit,
           "note": route.left_out if route.scope == "partial" else ""}
    # remember the trip and this turn while the writer works; awaited before the stream ends
    sent_prefs = prefs.model_dump(exclude={"search_queries", "web_pages", "assumptions"}) | {"budget": total}
    saving = asyncio.create_task(_remember_plan(store, req.text, plan, prefs, total, sent_prefs))

    # 5. the writer agent (generateFinalPlan): explains the checked plan, streamed onto the page
    left = started + budget.total_s - time.perf_counter()
    if llm is not None and plan.composed_by == "model" and plan.stops and budget.writer_s > 0 \
            and left > budget.writer_s / 2:
        async for item in writer_agent.run(llm, prefs, plan, wx, req.text, deadline=time.perf_counter() + min(
                left, budget.writer_s), max_tokens=settings.writer_max_tokens,
                notes="\n\n".join(x for x in (research_text, remembered, "" if new_trip else _recent(req.history)) if x),
                max_tools=settings.writer_max_tools):
            if isinstance(item, tuple):
                if item[1] is not None:
                    yield {"type": "story", **_undash(item[1].model_dump())}
                break
            yield item
    try:
        await asyncio.wait_for(saving, timeout=3)
    except Exception:
        pass
    yield {"type": "done", "stats": _stats(started, llm)}


_NUMBER_WORDS = {"one": 1, "first": 1, "two": 2, "second": 2, "three": 3, "third": 3, "four": 4, "fourth": 4,
                 "five": 5, "fifth": 5, "six": 6, "sixth": 6, "seven": 7, "seventh": 7}


def route_split(cities: list[str], days: int) -> list[tuple[str, int]]:
    """A fair share of the days for each city of the route, the first cities taking any extra day."""
    cities = [c for c in cities if c][:max(1, days)]
    if not cities:
        return []
    base, extra = divmod(max(days, len(cities)), len(cities))
    return [(c, base + (1 if n < extra else 0)) for n, c in enumerate(cities)]


async def _route_places(others: list[str], prefs: Preferences, settings: Settings, http: httpx.AsyncClient,
                        centres: dict, have: set[str]) -> list[Candidate]:
    """The map's places for each other city of the route, side by side, each tagged with its city."""
    split = dict(route_split([prefs.city or ""] + others, prefs.days))

    async def one(name: str) -> list[Candidate]:
        where = await geo.geocode(canonical_city(name), http)
        if not where:
            return []
        centres[name] = (where["lat"], where["lon"])
        n = max(1, split.get(name, 1))
        rows = await places.osm_places(where["lat"], where["lon"], prefs.interests, prefs.vegetarian,
                                       prefs.currency, http, places_radius(settings.places_radius_m, n),
                                       settings.places_timeout_s, days=n)
        for c in rows:
            c.tags = list(dict.fromkeys(list(c.tags) + [f"city:{name}"]))
            c.area = ", ".join(x for x in (c.area, name) if x)[:80]
        return rows

    got = await asyncio.gather(*(one(o) for o in others), return_exceptions=True)
    out: list[Candidate] = []
    for rows in got:
        for c in rows if isinstance(rows, list) else []:
            if c.id not in have:
                have.add(c.id)
                out.append(c)
    return out


def spend_ideas(extras, seen_urls: set[str]) -> list[SpendIdea]:
    """The planner's extras, kept only when they cite a page read in this request, with no dashes."""
    out = []
    for e in extras or []:
        if not isinstance(e, dict) or not e.get("title"):
            continue
        url = str(e.get("url") or "")
        if url not in seen_urls:
            continue
        out.append(SpendIdea(**{k: _undash(str(e.get(k) or "")) for k in
                                ("title", "city", "why", "where", "price_note", "url")},
                             kind=e.get("kind") if e.get("kind") in ("food", "shopping", "experience") else "other"))
    return out[:6]


def _kept_days(change: str, trip: dict | None) -> dict[int, list[str]]:
    """The days a follow-up leaves alone, with their places. "Make day 3 calmer" keeps days 1 and 2; a change
    that names no day ("make it cheaper") is for the whole trip, so no day is held."""
    days = (trip or {}).get("days") or []
    low = (change or "").lower()
    named = {int(n) for n in re.findall(r"\bday\s*(\d)\b", low)}
    named |= {_NUMBER_WORDS[w] for w in re.findall(r"\bday\s+(one|two|three|four|five|six|seven)\b", low)}
    named |= {_NUMBER_WORDS[w] for w in re.findall(r"\b(first|second|third|fourth|fifth|sixth|seventh)\s+day\b", low)}
    if re.search(r"\b(last|final)\s+day\b", low) and days:
        named.add(len(days))
    if not named:
        return {}
    return {n: list(d.get("stops") or []) for n, d in enumerate(days, 1) if n not in named and d.get("stops")}


def _named_days(change: str, trip: dict | None) -> dict[int, list[str]]:
    """The days a follow-up names, with their old places, so the planner has to rebuild them, not hand them back."""
    days = (trip or {}).get("days") or []
    kept = _kept_days(change, trip)
    if not kept:
        return {}
    return {n: list(d.get("stops") or []) for n, d in enumerate(days, 1) if n not in kept and d.get("stops")}


def _by_names(names: list[str], candidates: list[Candidate]) -> list[Candidate]:
    """The places with these names, in order (a kept day is saved by its place names)."""
    by_title = {}
    for c in candidates:
        by_title.setdefault(c.name.strip().lower(), c)
    return [by_title[n.strip().lower()] for n in names if n.strip().lower() in by_title]


def usable_places(candidates: list[Candidate], prefs: Preferences, long_stay: bool,
                  keep: set[str] | None = None) -> list[Candidate]:
    """The places the checker could accept. A crowded market on a quiet day out, or a bookshop that shuts before
    the evening starts, can only fail the check, and in the logs each such pick cost a full model redraft (and a
    fall back to rules after three). Places already planned (by id or name) stay, and when the filter would leave too
    little to plan with the list is kept as it was, so the checker can say what is missing."""
    keep = keep or set()
    wd = planning.weekday(prefs)
    window = None if long_stay else planning.plan_window(prefs)
    kept = [c for c in candidates
            if c.id in keep or c.name.lower() in keep or not planning.ruled_out(c, prefs, wd, window)]
    return kept if len(kept) >= min(4, len(candidates)) else candidates


_HARD = {"closed", "unknown_place", "duplicate", "not_veg", "not_step_free", "adults_only"}


def _kept_plan(names: list[str], prefs: Preferences, candidates: list[Candidate], by_id: dict[str, Candidate],
               wx: dict, city: str) -> Plan | None:
    """A day the change didn't name, rebuilt from its places, when the planner couldn't hand it back. None when
    the places can't be found any more or the day no longer passes the checks."""
    found = _by_names(names, candidates)
    if not found or len(found) < max(1, len(names) - 1):
        logger.info("kept day: only %d of %d places found", len(found), len(names))
        return None
    picks = [(c, c.duration_min, "") for c in found]
    plan = planning.schedule(planning._fit_time(picks, prefs, city), prefs, city)
    # the person asked to keep this day, so only a hard fault breaks it: a place closed then, gone or repeated,
    # or something that goes against who they are (vegetarian, step-free, no kids' places)
    bad = [x for x in planning.validate(plan, prefs, by_id, wx) if x.severity == "error" and x.code in _HARD]
    if bad:
        logger.info("kept day: %s", "; ".join(x.message for x in bad[:3]))
        return None
    plan.composed_by = "rules"
    return plan


def _digest(*parts) -> str:
    """A short, safe key part for a cache name (raw text never goes into a Redis key)."""
    return hashlib.sha1(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _recent(history: list) -> str:
    """The last few turns of this conversation, so the writer answers like a conversation, not a reset."""
    rows = [f"{'They' if t.role == 'user' else 'You'}: {t.text[:200]}" for t in history[-4:]]
    return ("Earlier in this conversation:\n" + "\n".join(rows)) if rows else ""


async def _remember(store: Store, ask: str, answer: str) -> None:
    if not store.on:
        return
    if ask:
        await store.add_turn("user", ask)
    if answer:
        await store.add_turn("assistant", answer)


async def _remember_plan(store: Store, ask: str, plan: Plan, prefs: Preferences, total: float | None,
                         sent_prefs: dict | None = None) -> None:
    """Save the whole trip on screen and add this turn to the sliding window."""
    if not store.on:
        return
    record = trip_record(plan.model_dump(), prefs.model_dump(), ask, total, sent_prefs)
    await store.set_json("trip", record)
    summary = f"I planned {plan.label or plan.title or 'the day'}:\n" + "\n".join(
        f"Day {n}: " + ", ".join(d["stops"]) for n, d in enumerate(record["days"], 1))
    await _remember(store, ask, summary)


def _more_options(plan: Plan, data: dict | None, prefs: Preferences, candidates: list[Candidate],
                  by_id: dict[str, Candidate], wx: dict, city: str) -> list[Plan]:
    """Up to two more plans that also respect every limit: the model's own extra options when they pass the
    checker, then rule-built variants from places the first plan did not use."""
    extras: list[Plan] = []
    seen = {tuple(s.candidate_id for s in plan.stops)}
    if plan.composed_by == "model":
        for opt in planning.options_of(data)[1:]:
            picks, unknown = planning.picks_from_model(opt, by_id)
            if unknown or len(picks) < 2:
                continue
            alt = planning.finish(planning.schedule(planning._fit_time(picks, prefs, city), prefs, city), opt)
            alt.composed_by = "model"
            alt.issues = planning.validate(alt, prefs, by_id, wx)
            key = tuple(s.candidate_id for s in alt.stops)
            if key in seen or any(i.severity == "error" for i in alt.issues):
                continue
            seen.add(key)
            extras.append(alt)
    # first try plans with none of the first plan's places; if the pool is too small for that, swap one at a time
    used = [s.candidate_id for s in plan.stops]
    tries = [set(used)] + [{sid} for sid in used] + [set(used[1:]), set(used[:-1])]
    for exclude in tries:
        if len(extras) >= 2:
            break
        for other in extras:
            exclude = exclude | {other.stops[0].candidate_id}
        alt = planning.rule_plan(prefs, candidates, wx, city, exclude=exclude)
        alt.issues = planning.validate(alt, prefs, by_id, wx)
        key = tuple(s.candidate_id for s in alt.stops)
        if len(alt.stops) < 2 or key in seen or any(i.severity == "error" for i in alt.issues):
            continue
        seen.add(key)
        names = ["Lighter on the wallet"] if alt.total_cost < plan.total_cost * 0.8 else []
        names += ["A different mix", "Another way to spend it"]
        alt.label = next(n for n in names if n not in {e.label for e in extras})
        alt.title = f"{alt.label} in {city}"
        extras.append(alt)
    for alt in extras:
        alt.label = alt.label or "Another way"
    return extras[:2]


PICK_TASK = prompts.load("pick")


async def _trip(prefs: Preferences, route, settings: Settings, http: httpx.AsyncClient, llm: LLMClient | None,
                persona: str, state: dict, avoid: list[str] | None = None) -> AsyncIterator[dict]:
    """A day trip or a weekend away. The model picks destinations (one call), code fetches weather and places at
    each in parallel, then each destination is planned as its own option, with drive time and travel and stay
    costs taken out of the day and the budget first. Sets state["planned"] when it produced a plan."""
    city = prefs.city
    weekend = prefs.trip == "weekend"
    what = "a weekend away" if weekend else "a day trip"
    yield step("getaways", f"Looking at {'weekend getaways' if weekend else 'day trips'} from {city}", "running",
               tool="getTripOptions")
    t0 = time.perf_counter()
    dests = getaways.fitting(city, prefs)
    if not dests:
        yield step("getaways", f"Looking at getaways from {city}", "done",
                   "Nothing within reach fits your time and budget", _ms(t0), "getTripOptions")
        prefs.assumptions.append(f"No {what} from {city} fits {fmt_money(prefs.budget, prefs.currency)} and "
                                 f"{prefs.hours:g} hours once travel is counted, so this plan stays in {city}.")
        prefs.trip = "city"
        return
    chosen, why, line = dests[:3], {}, ""
    if llm is not None and len(dests) > 1:
        table = "\n".join(" | ".join([d["id"], d["name"], str(d["km"]), str(d["drive_h"]), d["kind"],
                                      ", ".join(d.get("best_for", [])), fmt_money(d["travel"], prefs.currency),
                                      fmt_money(d["stay_cost"], prefs.currency) if weekend else "-"]) for d in dests)
        you = {"interests": prefs.interests, "budget": fmt_money(prefs.budget, prefs.currency), "hours": prefs.hours,
               "people": prefs.people, "kids": prefs.kids, "energy": prefs.energy, "mood": prefs.mood,
               "occasion": prefs.occasion}
        try:
            out = await llm.chat_contract((persona + "\n\n" if persona else "") + PICK_TASK.format(what=what, city=city),
                                          f"You: {json.dumps(you, ensure_ascii=False)}\nPlaces:\n{table}", PickOut,
                                          max_tokens=300, temperature=0.3, label="pick_places")
            index = {d["id"]: d for d in dests}
            picked = [r for r in out.picks if r.id in index]
            if picked:
                chosen = [index[r.id] for r in picked]
                why = {r.id: r.why[:200] for r in picked}
            line = out.status
        except LLMError:
            pass
    names = ", ".join(d["name"] for d in chosen)
    yield step("getaways", f"Looking at getaways from {city}", "done", f"Comparing {names}", _ms(t0), "getTripOptions")
    yield status(line, f"Checking the weather and what to do in {chosen[0]['name']}")

    day = date.fromisoformat(prefs.date)

    offset = KNOWN_CITIES.get(city, {}).get("utc_offset")

    def sunrise_first(d: dict, cands: list[Candidate]) -> tuple[Candidate | None, dict]:
        """A destination known for sunrise gets a sunrise start, worked back from home, unless the person set
        their own start time. On a weekend the sunrise is the second morning, when you're already there."""
        spot = getaways.sunrise_spot(cands)
        times = sun.times(d["lat"], d["lon"], day + timedelta(days=1) if weekend else day, offset)
        if spot is None or prefs.start_given or not times.get("sunrise"):
            return None, times
        return spot, times

    async def gather(d: dict):
        fc, found = await asyncio.gather(
            weather.saturday_forecast(d["lat"], d["lon"], day, http),
            places.osm_places(d["lat"], d["lon"], prefs.interests, prefs.vegetarian, prefs.currency, http,
                              5000, settings.places_timeout_s),
            return_exceptions=True)
        start = _add_min(prefs.start_time, d["drive_h"] * 60)
        early, _ = sunrise_first(d, getaways.candidates(d, prefs.currency))
        if early is not None and not weekend:   # be at the spot just before first light
            arrive = planning.sunrise_start(sun.times(d["lat"], d["lon"], day, offset), early)
            if planning.to_min(arrive) - int(d["drive_h"] * 60) >= 3 * 60:   # never ask anyone to leave before 3 AM
                start = arrive
        on_site = prefs.hours - (d["drive_h"] if weekend else 2 * d["drive_h"])
        wx = weather.summarise(None if isinstance(fc, Exception) else fc, int(start[:2]), on_site)
        extra = [c for c in found if c.kind == "food"][:4] if isinstance(found, list) else []
        return d, wx, planning.drop_avoided(getaways.candidates(d, prefs.currency) + extra, avoid or []), start, on_site

    yield step("trip_data", "Checking weather and places at each", "running", tool="getWeather, getActivityOptions")
    t0 = time.perf_counter()
    gathered = await asyncio.gather(*(gather(d) for d in chosen))
    yield step("trip_data", "Checking weather and places at each", "done", f"{len(gathered)} places checked",
               _ms(t0), "getWeather, getActivityOptions")
    yield status("", "Planning each option and checking the costs")

    async def build(d: dict, wx: dict, cands: list[Candidate], start: str, on_site: float) -> Plan | None:
        sub = prefs.model_copy(deep=True)
        sub.budget = prefs.budget - d["travel"] - d["stay_cost"]
        sub.hours, sub.start_time = max(2.0, on_site), start
        by_id = {c.id: c for c in cands}
        early, times = sunrise_first(d, cands)
        sunrise_now = early is not None and not weekend and start != _add_min(prefs.start_time, d["drive_h"] * 60)
        if early is not None and weekend:   # keep the sunrise for the second morning
            cands = [c for c in cands if c.id != early.id]
        plan = None
        if llm is not None:
            try:
                data = await planning.model_draft(llm, sub, cands, wx, persona=persona, max_tokens=900)
                picks, unknown = planning.picks_from_model(data, by_id)
                if picks and not unknown:
                    plan = planning.finish(planning.schedule(planning._fit_time(picks, sub, d["name"]), sub, d["name"]),
                                           data)
                    plan.composed_by = "model"
                    plan.issues = planning.validate(plan, sub, by_id, wx)
                    if any(i.severity == "error" for i in plan.issues):
                        plan = None
            except LLMError:
                plan = None
        if plan is None:
            plan = planning.rule_plan(sub, cands, wx, d["name"])
            plan.issues = planning.validate(plan, sub, by_id, wx)
            plan.title = f"{'A weekend' if weekend else 'A day'} in {d['name']}"
            plan.summary = why.get(d["id"]) or f"{d['name']} is about {d['drive_h']:g} hours away, with time for the best of it."
        if not plan.stops:
            return None
        if sunrise_now:   # the sunrise spot goes first, at first light
            order = [s for s in plan.stops if s.candidate_id == early.id] + [s for s in plan.stops if s.candidate_id != early.id]
            if order[0].candidate_id != early.id:
                spot_stop = planning.schedule([(early, early.duration_min, "")], sub, d["name"]).stops[0]
                order = [spot_stop] + order
            plan = planning._replan(plan, order, sub, d["name"])
            while plan.total_minutes > sub.hours * 60 and len(plan.stops) > 2:
                plan = planning._replan(plan, plan.stops[:-1], sub, d["name"])
            plan.issues = planning.validate(plan, sub, {**by_id, early.id: early}, wx)
        plan = planning.time_specials(plan, sub, d["name"], times if not weekend else sun.times(d["lat"], d["lon"], day, offset),
                                      {**by_id, **({early.id: early} if early else {})}, wx)
        plan.label = d["name"]
        leave = _add_min(sub.start_time, -int(d["drive_h"] * 60)) if sunrise_now else prefs.start_time
        plan.trip = getaways.trip_info(d, leave, prefs.hours)
        if sunrise_now:
            plan.trip.note = (f"{d['name']} is known for its sunrise ({times['sunrise']} that day), so this plan has "
                              f"you leave at {leave} and reach {early.name} by {sub.start_time}.")
        plan.weather_note, plan.day_label = wx["text"], prefs.day_label
        plan.tradeoffs = plan.tradeoffs or _rule_tradeoffs(sub, plan, wx)
        plan.backup = plan.backup or planning.backup_text(plan, sub, cands, wx, d["name"])
        plan.sources = ["Getaway spots from a hand-picked list (typical prices)", "Forecast from Open-Meteo"]
        if weekend:
            day2 = sub.model_copy(deep=True)
            day2.date = (day + timedelta(days=1)).isoformat()
            day2.day_label = (day + timedelta(days=1)).strftime("%A %-d %b")
            day2.start_time, day2.hours = "09:00", max(2.5, prefs.hours - d["drive_h"] - 1)
            day2.budget = max(0.0, sub.budget - plan.total_cost)
            pool = cands + ([early] if early is not None else [])
            if early is not None:   # day two starts at first light at the sunrise spot
                day2.start_time = planning.sunrise_start(times, early)
                day2.hours = max(2.5, prefs.hours - d["drive_h"] - 1 + (9 * 60 - planning.to_min(day2.start_time)) / 60)
            second = planning.rule_plan(day2, pool, wx, d["name"], exclude={s.candidate_id for s in plan.stops})
            if early is not None and second.stops and second.stops[0].candidate_id != early.id:
                order = [s for s in second.stops if s.candidate_id == early.id] or \
                    planning.schedule([(early, early.duration_min, "")], day2, d["name"]).stops
                second = planning._replan(second, order + [s for s in second.stops if s.candidate_id != early.id], day2, d["name"])
                while second.total_minutes > day2.hours * 60 and len(second.stops) > 2:
                    second = planning._replan(second, second.stops[:-1], day2, d["name"])
            if early is not None:
                second = planning.time_specials(second, day2, d["name"], times, {c.id: c for c in pool}, wx)
            if second.stops and second.total_cost <= day2.budget:
                second.title = f"{day2.day_label.split(' ')[0]} in {d['name']}, then home"
                second.day_label = day2.day_label
                second.summary = f"An easy morning, then about {d['drive_h']:g} hours back to {city}."
                plan.extra_days = [second]
        return plan

    built = await asyncio.gather(*(build(*g) for g in gathered))
    plans = [p for p in built if p is not None]
    if not plans:
        prefs.assumptions.append(f"I couldn't build a good {what} from {city}, so this plan stays in {city}.")
        prefs.trip = "city"
        return
    state["planned"] = True
    yield {"type": "plan", "plan": plans[0].model_dump(), "options": [p.model_dump() for p in plans],
           "assumptions": prefs.assumptions,
           "prefs": prefs.model_dump(exclude={"search_queries", "web_pages", "assumptions"}) | {"assumptions": prefs.assumptions},
           "budget": prefs.budget, "currency": prefs.currency, "hours": prefs.hours,
           "budget_text": fmt_money(prefs.budget, prefs.currency), "edited": False,
           "note": route.left_out if route.scope == "partial" else ""}


def _more_days(first: Plan, prefs: Preferences, candidates: list[Candidate], by_id: dict[str, Candidate],
               forecasts: dict, days: list[date], city: str, loc: dict, model_days: list[dict] | None = None,
               kept: dict[int, list[str]] | None = None) -> list[Plan]:
    """Days 2 to N of a longer stay, each with places not used on an earlier day, its own forecast and its own
    sunrise and sunset. The planner's own day plans come first when they pass the checks; the rules fill any
    day left. Stops when the places run out rather than repeating them."""
    used = {s.candidate_id for s in first.stops}
    out: list[Plan] = []
    offset = KNOWN_CITIES.get(city, {}).get("utc_offset")
    model_days = list(model_days or [])
    # a changed day never takes a place from a later day that is being kept
    reserved = {c.id for n, names in (kept or {}).items() for c in _by_names(names, candidates)}
    # every day asked for is planned: the model's days first, then the rules (a lighter day where places run thin)
    last = len(days)
    for i, d in enumerate(days[1:last], start=2):
        dp = prefs.model_copy(deep=True)
        dp.date, dp.day_label = d.isoformat(), d.strftime("%A %-d %b")
        wx = weather.summarise(forecasts.get(d.isoformat()), int(dp.start_time[:2]), dp.hours)
        plan = None
        if kept and kept.get(i):   # a day the change didn't name stays as it was
            plan = _kept_plan(kept[i], dp, candidates, by_id, wx, city)
            logger.info("day %d: %s", i, "kept as it was" if plan is not None else "could not be kept as it was")
        while model_days and plan is None:   # the planner's day, unless it repeats a place or breaks a limit
            opt = model_days.pop(0)
            picks, unknown = planning.picks_from_model(opt, by_id)
            picks = [p for p in picks if p[0].id not in used]
            if unknown or len(picks) < 2:
                logger.info("day %d: planner's day left out (%s)", i,
                            f"unknown places {unknown[:3]}" if unknown else "fewer than 2 new places")
                continue
            draft = planning.finish(planning.schedule(planning._fit_time(picks, dp, city), dp, city), opt)
            draft.composed_by = "model"
            bad = [x for x in planning.validate(draft, dp, by_id, wx)
                   if x.severity == "error" and x.code != "missing_interest"]
            if bad:
                logger.info("day %d: planner's day left out (%s)", i, "; ".join(x.message for x in bad[:3]))
            else:
                plan = draft
        if plan is not None:
            plan = planning.time_specials(plan, dp, city, sun.times(loc["lat"], loc["lon"], d, offset), by_id, wx)
            plan.issues = planning.validate(plan, dp, by_id, wx)
            used |= {s.candidate_id for s in plan.stops}
            plan.title = plan.title if plan.title and not plan.title.startswith("Day") else (
                f"Day {i}: {plan.stops[0].title} and {plan.stops[-1].title}")
            plan.title = plan.title if plan.title.startswith("Day") else f"Day {i}: {plan.title}"
            plan.day_label = dp.day_label
            plan.weather_note = wx["text"] if wx.get("known") else ""
            plan.summary = plan.summary or _day_summary(plan, dp)
            out.append(plan)
            continue
        plan = planning.rule_plan(dp, candidates, wx, city, exclude=used | reserved)
        if len(plan.stops) < 2:   # repeat a good meal before giving up on a day
            food_ids = {c.id for c in candidates if c.kind == "food" and c.source != "general idea"}
            plan = planning.rule_plan(dp, candidates, wx, city, exclude=(used | reserved) - food_ids)
        # an interest the earlier days already covered may have nothing new left; that is fine on a later day
        lighter = False
        if _day_broken(plan, dp, by_id, wx):
            # never drop a day the person asked for: make it a lighter one, with fewer new places, a good meal
            # (a meal may come back) and time to rest. A sight never comes back on a second day.
            logger.info("day %d: no full day from the places left, so a lighter day", i)
            rest = dp.model_copy(deep=True)
            rest.hours = max(2.0, round(dp.hours / 2, 1))
            again = (used | reserved) - {c.id for c in candidates if c.kind == "food" and c.source != "general idea"}
            for wants in (rest.interests, []):
                rest.interests = list(wants)
                plan = _lighten(planning.rule_plan(rest, candidates, wx, city, exclude=again), rest, by_id, city)
                if not _day_broken(plan, rest, by_id, wx, least=1):   # one new place or a good meal is enough
                    break
            rest.interests = dp.interests
            if _day_broken(plan, rest, by_id, wx, least=1):
                logger.info("day %d: still nothing that fits (%d stops; %s), so the day stays free", i, len(plan.stops),
                            "; ".join(x.code for x in planning.validate(plan, rest, by_id, wx) if x.severity == "error"))
                # the day is still shown, so the trip has every day asked for
                out.append(Plan(title=f"Day {i}: A free day", day_label=dp.day_label, composed_by="rules",
                                weather_note=wx["text"] if wx.get("known") else "",
                                summary="Nothing new is left nearby that fits, so this day is yours: rest, wander, or go"
                                        " back to a favourite from the earlier days. Ask me for ideas for it."))
                continue
            dp, lighter = rest, True
        plan = planning.time_specials(plan, dp, city, sun.times(loc["lat"], loc["lon"], d, offset), by_id, wx)
        plan.issues = planning.validate(plan, dp, by_id, wx)
        used |= {s.candidate_id for s in plan.stops}
        plan.title = f"Day {i}: {plan.stops[0].title} and {plan.stops[-1].title}" if len(plan.stops) > 1 else f"Day {i}"
        plan.day_label = dp.day_label
        plan.weather_note = wx["text"] if wx.get("known") else ""
        plan.summary = _day_summary(plan, dp)
        if lighter:
            plan.title = f"Day {i}: A lighter day"
            plan.summary = ("A slower day to rest between the busier ones: " + plan.summary[:1].lower()
                            + plan.summary[1:] + " The rest of the day is yours.") if plan.summary else (
                "A slower day to rest between the busier ones, with the rest of the day yours.")
        out.append(plan)
    return out


def _lighten(plan: Plan, dp: Preferences, by_id: dict[str, Candidate], city: str) -> Plan:
    """A lighter day keeps two stops at most: a new place if one is left, and one good meal."""
    if len(plan.stops) <= 2:
        return plan
    sights = [s for s in plan.stops if s.kind != "food"][:1]
    meals = [s for s in plan.stops if s.kind == "food"][:2 - len(sights)]
    keep = sorted(sights + meals, key=lambda s: s.start)
    picks = [(by_id[s.candidate_id], planning.to_min(s.end) - planning.to_min(s.start), s.why)
             for s in keep if s.candidate_id in by_id]
    return planning.schedule(picks, dp, city) if picks else plan


def _day_broken(plan: Plan, dp: Preferences, by_id: dict[str, Candidate], wx: dict, least: int = 2) -> bool:
    # a lighter day (least=1) may be mostly a meal and rest, so being food-heavy is fine there
    ok = ("missing_interest", "duplicate") + (("food_heavy",) if least < 2 else ())
    return len(plan.stops) < least or any(x.severity == "error" and x.code not in ok
                                      for x in planning.validate(plan, dp, by_id, wx))


def _trip_overview(plan: Plan, prefs: Preferences, days: list[date], forecasts: dict) -> list[str]:
    """The answer to "which days?" first, then every place the trip covers, so the person sees the whole
    trip before the day by day plan."""
    if not days:
        return []
    k = 1 + len(plan.extra_days)
    first, last = days[0], days[min(k, len(days)) - 1]
    span = (f"{first.strftime('%a %-d %b')} to {last.strftime('%a %-d %b')}" if k > 1
            else first.strftime("%a %-d %b"))
    month_only = any(a.startswith("You gave a month") for a in prefs.assumptions)
    if forecasts:
        why = "the forecast looks best for these days."
    elif month_only:
        why = (f"you gave {first.strftime('%B')}, not dates, and the forecast doesn't reach that far yet, so I took "
               f"the first full week from a Saturday, planned for fair weather.")
    else:
        why = "those are the dates you gave."
    lines = [f"Your {k} day{'s' if k > 1 else ''}: {span}, because {why}"]
    if k < prefs.days:
        lines.append(f"You asked for {prefs.days} days; the places worth your time fit well in {k}, "
                     f"so the rest are free.")
    names: list[str] = []
    for day in [plan] + list(plan.extra_days):
        for s in day.stops:
            if s.title not in names:
                names.append(s.title)
    if names:
        lines.append("Places across the trip: " + ", ".join(names[:30]) + ".")
    return lines


_KIND_WORDS = {"food": "a meal", "cafe": "a cafe stop", "beach": "the beach", "viewpoint": "a viewpoint",
               "park": "a park", "museum": "a museum", "market": "a market", "temple": "a temple",
               "music": "live music", "gallery": "a gallery", "walk": "a walk"}


def _day_summary(plan: Plan, prefs: Preferences) -> str:
    """A plain sentence for a later day, written from its stops: where it starts, what fills the middle and
    where it ends, instead of a bare list of names."""
    stops = plan.stops
    if not stops:
        return ""
    def where(s) -> str:
        return f" in {s.area}" if s.area and s.area.lower() not in s.title.lower() else ""
    first, last, middle = stops[0], stops[-1], stops[1:-1]
    kinds: list[str] = []
    for s in middle:
        k = s.category or s.kind
        w = _KIND_WORDS.get(k, s.title)
        if w not in kinds:
            kinds.append(w)
    veg = " vegetarian-friendly" if (prefs.vegetarian or prefs.vegan) else ""
    mid = ""
    if middle:
        mid = ", then " + (", ".join(kinds[:-1]) + " and " + kinds[-1] if len(kinds) > 1 else kinds[0])
        mid = mid.replace("a cafe stop", f"a{veg} cafe stop" if veg else "a cafe stop").replace("a meal", f"a{veg} meal" if veg else "a meal")
    end = f", and ends at {last.title}{where(last)}" if len(stops) > 1 else ""
    text = f"Starts at {first.title}{where(first)}{mid}{end}."
    paid = sum(s.cost + s.travel_cost for s in stops)
    if paid <= 0:
        text += " Everything on this day is free."
    return text[:300]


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
    # one line per answer for latency reports (P50 and P90 from the logs); never shown to the person
    logger.info("request done in %d ms, %d model calls", stats["total_ms"], stats["llm_calls"])
    return stats
