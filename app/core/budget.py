"""How much time and effort one request gets, from how complex it is.

The first model call (the router) already reads the whole request, so it also says how much planning it needs:
"simple", "standard" or "complex". No extra model call. The code then checks that reading against what the request
plainly is (a stay of several days, a route across cities or a trip away is always complex) and picks a budget:

- simple: a quick outing or a small edit. Low reasoning effort, two tool calls, one web search, under ~45 s.
- standard: a day or an evening with several interests or hard limits. The configured effort, four tool calls,
  one web search, under ~58 s in all.
- complex: trips across days or cities. The full limits from the environment (PLANNER_SECONDS, TOTAL_SECONDS and
  the rest), because a good week-long plan can take longer than a minute.

A budget only ever tightens the environment's limits; it never raises one. The redrafts allowed after a failed
check (PLANNER_RETRIES) stay as set for every level: the deadline already bounds them, and a broken answer is
cheaper to fix than to replace with the rule-based plan.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.contracts import Preferences

LEVELS = ("simple", "standard", "complex")


@dataclass(frozen=True)
class Budget:
    level: str
    total_s: float          # the whole request, from the first byte to the last
    planner_s: float        # the planner's own time, also capped by what is left of total_s
    writer_s: float         # time kept back for the writer at the end
    max_tools: int          # tool calls the planner may make
    searches: int           # web searches the planner may run (each one can take up to 8 s)
    retries: int            # redrafts after a failed check before the rules take over (PLANNER_RETRIES)
    effort: str | None      # the planner's reasoning effort; None keeps PLANNER_REASONING_EFFORT


def classify(prefs: Preferences, *, said: str = "", is_edit: bool = False, long_stay: bool = False) -> str:
    """The level for this request: the router's reading, raised where the request plainly needs more."""
    multi_city = bool(prefs.route)   # the cities after the first
    if long_stay or multi_city or prefs.days > 1 or prefs.plan_type == "trip_away":
        return "complex"
    limits = any((prefs.vegetarian, prefs.avoid_crowds, prefs.indoor_only, prefs.step_free, prefs.kids,
                  prefs.must_include, prefs.other_constraints))
    if said == "simple" and limits:
        return "standard"   # a hard limit rules places out, so the planner keeps its usual effort
    if said in LEVELS:
        return said
    if is_edit:
        return "simple"
    if limits or len(prefs.interests) > 2 or prefs.hours > 6:
        return "standard"
    return "simple"


def for_level(level: str, settings) -> Budget:
    """The budget for a level, never looser than the environment's own limits."""
    total, planner, writer = settings.total_seconds, settings.planner_seconds, settings.writer_seconds
    tools, retries, searches = settings.planner_max_tools, settings.planner_retries, settings.web_searches_per_plan
    if level == "simple":
        return Budget(level, min(total, 45), min(planner, 25), min(writer, 10), min(tools, 2), min(searches, 1),
                      retries, "low")
    if level == "standard":
        return Budget(level, min(total, 58), min(planner, 38), min(writer, 12), min(tools, 4), min(searches, 1),
                      retries, None)
    return Budget("complex", total, planner, writer, tools, searches, retries, None)
