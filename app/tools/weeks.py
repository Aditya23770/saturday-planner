"""A stay of 16 to 30 days, planned week by week.

The first week is planned day by day by the usual planner; this module adds one short outline per week for the
whole stay: where to base yourself, the main things to do and a rough spend on them. The model writes weeks 2
onwards from the places and pages already gathered; when it can't, or its answer doesn't hold up, the weeks come
from the places left over, grouped by kind.
"""

from __future__ import annotations

import logging
import re
from datetime import date, timedelta

from app.contracts import Candidate, Plan, Preferences
from app.contracts.models import WeekPlan
from app.core.llm import LLMClient, LLMError

logger = logging.getLogger(__name__)

SYSTEM = """You outline the later weeks of a long trip. The first week is already planned day by day.
Reply with JSON only, in this shape:
{"weeks": [{"week": 2, "title": "...", "base": "...", "highlights": ["...", "..."], "note": "...", "cost": 0}]}
Rules:
- One entry for every week listed under "Weeks to outline", in order. Never skip a week and never add one.
- base: the one town or city to stay in that week. Stay in the country or region the trip is about; move base only
  when it gives the person something week one didn't (a coast, mountains, another city's food).
- highlights: 3 to 5 real, named places, day trips or experiences for that week, best first. Prefer names from
  "Places not used in week one". Never repeat a place from week one or from an earlier week.
- Fit the person: their interests decide what fills each week.
- title: a few plain words on what the week is about, like "Lake District walks and hill climbs".
- note: one plain sentence on how the week runs (pace, a rest day, how to get to the base). No dashes.
- cost: the money for things to do that week (tickets, guides, classes, food experiences), for everyone going,
  in the currency given. Not the stay, not getting there, not daily meals. A plain number.
- A short last week (fewer than 7 days) is lighter and ends with heading home."""


def week_spans(start: date, total_days: int) -> list[tuple[date, date, int]]:
    """Each week's first day, last day and length; the last week may be short."""
    out = []
    for w in range(-(-total_days // 7)):
        first = start + timedelta(days=7 * w)
        n = min(7, total_days - 7 * w)
        out.append((first, first + timedelta(days=n - 1), n))
    return out


def _span(a: date, b: date) -> str:
    return a.strftime("%a %-d %b") if a == b else f"{a.strftime('%a %-d %b')} to {b.strftime('%a %-d %b')}"


def week_bases(prefs: Preferences, city: str, nweeks: int) -> list[str]:
    """For a trip across several cities, the city each week is based in, in the order they gave, spread evenly
    from week 1 to the last week. One city for the whole stay otherwise."""
    cities = [city] + [c for c in prefs.route if c and c.lower() != city.lower()]
    return [cities[min(len(cities) - 1, i * len(cities) // max(1, nweeks))] for i in range(nweeks)]


def _in_city(c: Candidate, base: str, city: str) -> bool:
    """A candidate tagged with another city of the route (web places carry it in their area) belongs there."""
    area = (c.area or "").lower()
    return base.lower() in area if base.lower() != city.lower() else True


def first_week(plan: Plan, city: str, start: date) -> WeekPlan:
    """Week one, from the days already planned: where it is and its main stops."""
    days = [plan] + list(plan.extra_days)
    highlights: list[str] = []
    for d in days:
        for s in d.stops:
            if s.kind != "food" and s.title not in highlights:
                highlights.append(s.title)
                break
    return WeekPlan(week=1, dates=_span(start, start + timedelta(days=len(days) - 1)), days=len(days),
                    title=f"Settling into {city}", base=city, highlights=highlights[:5],
                    note="Planned day by day below.", cost=round(sum(d.total_cost for d in days), 2),
                    planned_by=plan.composed_by)


def rule_weeks(plan: Plan, prefs: Preferences, candidates: list[Candidate], city: str, start: date,
               used: set[str] | None = None) -> list[WeekPlan]:
    """Weeks 2 onwards from the places left over: each week gets a fair share, spread across kinds, so a week
    isn't all museums. Used when the model can't outline the weeks."""
    spans = week_spans(start, prefs.total_days)[1:]
    bases = week_bases(prefs, city, len(spans) + 1)[1:]
    taken = set(used or ())
    left = [c for c in candidates if c.id not in taken and c.kind != "food" and c.name]
    by_kind: dict[str, list[Candidate]] = {}
    for c in left:
        by_kind.setdefault(c.category or c.kind or "place", []).append(c)
    order: list[Candidate] = []   # round robin over kinds, best first within each
    while any(by_kind.values()):
        for k in list(by_kind):
            if by_kind[k]:
                order.append(by_kind[k].pop(0))
    week1 = [plan] + list(plan.extra_days)
    per_day = (sum(d.total_cost for d in week1) / max(1, len(week1))) if week1 else prefs.budget
    out: list[WeekPlan] = []
    for i, ((a, b, n), base) in enumerate(zip(spans, bases), start=2):
        share = [c for c in order if _in_city(c, base, city)][:4]
        order = [c for c in order if c not in share]
        names = [c.name for c in share]
        short = n < 7
        moved = base.lower() != city.lower()
        out.append(WeekPlan(
            week=i, dates=_span(a, b), days=n,
            title=(f"A week in {base}" if moved else f"A slower last stretch in {city}" if short
                   else f"More of {city}" if names else f"Free week in {city}"),
            base=base, highlights=names,
            note=("A lighter few days with time to rest before heading home." if short else
                  "Two or three of these a day leaves room for rest and wandering." if names else
                  "Fewer new places left nearby, so keep this week loose or ask me for day trips."),
            cost=round(per_day * n * (0.6 if short else 1), 2), planned_by="rules"))
    return out


def _context(plan: Plan, prefs: Preferences, candidates: list[Candidate], city: str, start: date,
             used: set[str], persona: str, research_text: str) -> str:
    spans = week_spans(start, prefs.total_days)
    lines = [f"Trip: {prefs.total_days} days based around {city}" + (f", {prefs.country}" if prefs.country else ""),
             f"Starts: {start.strftime('%a %-d %b %Y')}",
             f"People: {max(1, prefs.people)}",
             f"Currency: {prefs.currency}",
             f"Interests: {', '.join(prefs.interests) or 'a good mix'}",
             f"Spend on things to do, about {round(prefs.budget)} {prefs.currency} a day for everyone"]
    if prefs.request:
        lines.append(f"What they asked: {prefs.request[:300]}")
    if prefs.route:
        bases = week_bases(prefs, city, len(spans))
        lines.append("Route, in order: " + ", then ".join([city] + prefs.route))
        lines.append("Base for each week (keep these): " + "; ".join(
            f"week {i} in {b}" for i, b in enumerate(bases, start=1)))
    if persona:
        lines.append(f"About {city}: {persona[:300]}")
    lines.append("Week one, already planned: " + "; ".join(
        f"{d.title or 'a day'}: " + ", ".join(s.title for s in d.stops) for d in [plan] + list(plan.extra_days))[:1500])
    spare = [c for c in candidates if c.id not in used and c.kind != "food" and c.name][:40]
    if spare:
        lines.append("Places not used in week one: " + "; ".join(
            f"{c.name} ({c.category or c.kind})" for c in spare))
    if research_text:
        lines.append("From the web: " + research_text[:1200])
    lines.append("Weeks to outline: " + "; ".join(
        f"week {i} ({_span(a, b)}, {n} days)" for i, (a, b, n) in enumerate(spans, start=1) if i > 1))
    return "\n".join(lines)


def _clean(text: object, limit: int) -> str:
    return re.sub(r"\s+", " ", str(text or "")).replace("—", ",").replace("–", ",").strip()[:limit]


def from_model(data: dict, prefs: Preferences, city: str, start: date, week1: WeekPlan) -> list[WeekPlan] | None:
    """The model's weeks, held to the rules: every week present, in order, with named highlights that don't
    repeat, and a cost that is a plain number in a sane range. None when they don't hold."""
    spans = week_spans(start, prefs.total_days)[1:]
    raw = data.get("weeks") if isinstance(data, dict) else None
    if not isinstance(raw, list) or len(raw) < len(spans):
        return None
    seen = {h.lower() for h in week1.highlights}
    bases = week_bases(prefs, city, len(spans) + 1)[1:] if prefs.route else []
    cap = max(prefs.budget, 1) * 7 * 3
    out: list[WeekPlan] = []
    for i, ((a, b, n), item) in enumerate(zip(spans, raw), start=2):
        if not isinstance(item, dict):
            return None
        highlights = []
        for h in item.get("highlights") or []:
            name = _clean(h, 90)
            if name and name.lower() not in seen:
                seen.add(name.lower())
                highlights.append(name)
        title = _clean(item.get("title"), 80)
        if not title or len(highlights) < 2:
            return None
        try:
            cost = float(item.get("cost") or 0)
        except (TypeError, ValueError):
            cost = 0.0
        cost = max(0.0, min(cost, cap * n / 7))
        out.append(WeekPlan(week=i, dates=_span(a, b), days=n, title=title, base=(bases[i - 2] if bases else _clean(item.get("base"), 60) or city),
                            highlights=highlights[:5], note=_clean(item.get("note"), 200), cost=round(cost, 2),
                            planned_by="model"))
    return out


async def build(llm: LLMClient | None, plan: Plan, prefs: Preferences, candidates: list[Candidate], city: str,
                start: date, *, persona: str = "", research_text: str = "", room: float = 0) -> list[WeekPlan]:
    """Every week of the stay: week one from the planned days, the rest from the model or the rules."""
    week1 = first_week(plan, city, start)
    used = {s.candidate_id for d in [plan] + list(plan.extra_days) for s in d.stops}
    later: list[WeekPlan] | None = None
    if llm is not None and room > 20 and prefs.total_days > 7:
        try:
            import asyncio
            data = await asyncio.wait_for(
                llm.chat_json(SYSTEM, _context(plan, prefs, candidates, city, start, used, persona, research_text),
                              max_tokens=1400, temperature=0.4, label="weeks"),
                timeout=max(10.0, room - 5))
            later = from_model(data, prefs, city, start, week1)
            if later is None:
                logger.info("weeks: the model's outline didn't hold up, so the rules outline the weeks")
        except (LLMError, TimeoutError) as exc:
            logger.info("weeks: model unavailable (%s), so the rules outline the weeks", type(exc).__name__)
    if later is None:
        later = rule_weeks(plan, prefs, candidates, city, start, used)
    return [week1] + later
