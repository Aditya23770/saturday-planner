"""The planner agent: a ReAct loop over tagged text, so it works on models without native tool calling.

Each model turn is either <tool name="...">{args}</tool> or <final>{plan}</final>. Tool results go back as an
<observation>. A final plan is held to the ComposeOut contract and then to validatePlan (the code checker);
any problem goes back as an observation for the model to fix. Guard rails, borrowed from the SQL chatbot:
a step cap, a wall-clock deadline, a repeated call ends the tool phase, one retry on an empty reply, and
no figure ever comes from the model (the app computes every cost and time).

The loop yields trace events as it goes and, last, ("final", result) where result is None when the caller
should fall back to the rule-based planner.
"""

import asyncio
import inspect
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date, timedelta

from pydantic import ValidationError

from app import prompts
from app.contracts import (
    Candidate,
    ComposeOut,
    Issue,
    Plan,
    Preferences,
    errors_text,
    schema_text,
)
from app.core.llm import BadJSON, LLMClient, LLMError, extract_json
from app.core.store import trip_text
from app.tools import explore, fx, planning
from app.tools.preferences import fmt_money

PROMPT = prompts.load("planner")
SYSTEM = PROMPT + "\n\nThe JSON inside <final> must match this JSON Schema exactly:\n" + schema_text(ComposeOut)

TOOLS = {
    "getActivityOptions": "Looking at things to do",
    "getFoodOptions": "Looking at places to eat",
    "estimateCost": "Adding up cost and time",
    "validatePlan": "Checking the draft",
    "findNearby": "Searching the map wider",
    "searchWeb": "Searching the web",
    "addPlaces": "Putting found places on the map",
    "getPlaceSummary": "Reading what the place is about",
    "convertCurrency": "Converting a price to your currency",
    "recallSession": "Reading what we talked about",
    "findLocalSpecials": "Looking up what's worth eating and buying there",
}
EXPLORE = {"findNearby", "searchWeb", "addPlaces", "getPlaceSummary", "findLocalSpecials"}
_TOOL = re.compile(r"<tool\s+name\s*=\s*[\"']?([A-Za-z_]+)[\"']?\s*>(.*?)(?:</tool>|$)", re.S)
_FINAL = re.compile(r"<final>(.*?)(?:</final>|$)", re.S)
_THOUGHT = re.compile(r"<thought>(.*?)</thought>", re.S)


@dataclass
class Turn:
    kind: str                     # "tool", "final" or "empty"
    name: str = ""
    args: dict = field(default_factory=dict)
    data: dict | None = None
    thought: str = ""
    raw: str = ""


def parse_turn(text: str) -> Turn:
    """Read one model turn leniently. A bare JSON plan with no tags counts as a final answer."""
    text = (text or "").strip()
    thought = (_THOUGHT.search(text).group(1).strip() if _THOUGHT.search(text) else "")[:200]
    if not text:
        return Turn("empty")
    m = _FINAL.search(text)
    if m:
        try:
            return Turn("final", data=extract_json(m.group(1)), thought=thought, raw=text)
        except BadJSON:
            return Turn("final", data=None, thought=thought, raw=text)
    m = _TOOL.search(text)
    if m:
        try:
            args = extract_json(m.group(2)) if "{" in m.group(2) else {}
        except BadJSON:
            args = {}
        return Turn("tool", name=m.group(1), args=args, thought=thought, raw=text)
    try:
        data = extract_json(text)
        if "stops" in data or "options" in data:
            return Turn("final", data=data, thought=thought, raw=text)
    except BadJSON:
        pass
    return Turn("final", data=None, thought=thought, raw=text)


_trace = logging.getLogger("saunter.trace")
logger = logging.getLogger(__name__)


def _step(sid: str, label: str, status: str, detail: str = "", ms: int | None = None, tool: str = "") -> dict:
    event = {"type": "step", "id": sid, "label": label, "status": status, "detail": detail, "tool": tool}
    if ms is not None:
        event["ms"] = ms
    if status != "running":   # the planner's steps in the server logs too, so a fallback can be traced
        _trace.info("step %s %s %s%s", sid, status, (detail or "")[:200], f" ({ms} ms)" if ms is not None else "")
    return event


def _ms(t0: float) -> int:
    return int((time.perf_counter() - t0) * 1000)


# ---------- the tools the planner can call ----------

BATCH = 4   # most items one batched call may carry (searchWeb is also held to the plan's search credits)


def _many(one, many, cap: int = BATCH) -> list:
    """A tool's batch argument: a list under the plural name, or a single value under the old name."""
    rows = many if isinstance(many, list) else ([many] if many not in (None, "", []) else [])
    if not rows and one not in (None, "", []):
        rows = one if isinstance(one, list) else [one]
    out: list = []
    for r in rows:
        key = str(r).strip().lower() if not isinstance(r, dict) else str(sorted(r.items()))
        if key and key not in (str(x).strip().lower() if not isinstance(x, dict) else str(sorted(x.items()))
                               for x in out):
            out.append(r)
    return out[:cap]


class Toolbox:
    def __init__(self, prefs: Preferences, candidates: list[Candidate], weather: dict, city: str,
                 kit: explore.Kit | None = None, store=None):
        self.prefs, self.weather, self.city = prefs, weather, city
        self.store = store if store is not None and store.on else None   # this conversation's own memory
        self.candidates = candidates          # the orchestrator's own list: places added here reach the plan
        self.by_id = {c.id: c for c in candidates}
        self.wd = planning.weekday(prefs)
        self.kit = kit
        self.added = 0
        self.days = 1   # a stay of several days has no one outing window to check opening hours against

    def _add(self, found: list[Candidate]) -> list[Candidate]:
        # a place the checker would reject anyway (crowded on a quiet day, closed for the whole outing) is left out
        window = planning.plan_window(self.prefs) if self.days == 1 else None
        new = [c for c in found if c.id not in self.by_id and not planning.ruled_out(c, self.prefs, self.wd, window)]
        for c in new:
            self.candidates.append(c)
            self.by_id[c.id] = c
        self.added += len(new)
        return new

    def _known(self) -> set[str]:
        return set(self.by_id) | {c.name.lower() for c in self.candidates}

    # ---- tools that go back out for more context ----

    async def findNearby(self, interest: str = "", radius_km: float = 8, interests=None, **_) -> str:
        """One map search per interest, all at once: {"interests": ["temple", "lake"]}."""
        wanted = [str(i).lower().strip() for i in _many(interest, interests) if str(i).strip()]
        if not wanted:
            return "Name the interests to search for, for example {\"interests\": [\"spiritual\", \"lake\"]}."
        known = self._known()
        try:   # one map search for every interest asked, not one each
            by_kind = await explore.find_nearby_many(self.kit, wanted, radius_km, self.prefs.vegetarian, known)
        except Exception:
            return "\n".join(f"{name}: the map search failed. Try searchWeb for named places." for name in wanted)
        parts = []
        for name in wanted:
            new = self._add(by_kind.get(name, []))
            parts.append(f"{len(new)} new {name} places added:\n" + self._rows(new) if new else
                         f"No new {name} places on the map within {radius_km} km. Try searchWeb for named places.")
        return "\n".join(parts)

    async def searchWeb(self, query: str = "", queries=None, **_) -> str:
        """Several web searches in one call, run side by side: {"queries": ["...", "..."]}. Each query still
        uses one of the plan's search credits; queries past the credits left are skipped, not run."""
        asked = [str(q) for q in _many(query, queries) if str(q).strip()]
        if not asked:
            return "Give queries, written the way a person would search, for example {\"queries\": [\"...\"]}."
        room = max(0, self.kit.searches_left)
        run_now, skipped = asked[:max(1, room)], asked[max(1, room):]
        outs = await asyncio.gather(*(explore.search_web(self.kit, q) for q in run_now), return_exceptions=True)
        good = [o for o in outs if isinstance(o, dict) and "error" not in o]
        if any(fx.has_foreign(p["excerpt"]) for o in good for p in o["pages"]):
            await fx.ensure(self.kit.http)   # today's rates, so foreign prices read in rupees too
        cur = self.prefs.currency or "INR"
        parts, names = [], []
        for q, out in zip(run_now, outs):
            if isinstance(out, BaseException):
                parts.append(f"Search \"{q}\" failed ({out.__class__.__name__}).")
                continue
            if "error" in out:
                parts.append(out["error"])
                continue
            pages = "\n".join(f"- {p['title']}: {fx.annotate(p['excerpt'], cur)}" for p in out["pages"]) or "- no pages"
            parts.append(f"Searched \"{out['query']}\".\n{pages}")
            names += [n for n in out["names"] if n.lower() not in (x.lower() for x in names)]
        if skipped:
            parts.append(f"Not run, no search credits left: {'; '.join(skipped)}.")
        self.kit.found_names = names[:12]
        if good:
            parts.append(f"Place names in those pages: {', '.join(names) or 'none found'}\n"
                         "Use addPlaces with the names that fit to put them on the map.")
        return "\n".join(parts)

    async def findLocalSpecials(self, city: str = "", cities=None, **_) -> str:
        """What each city is famous to eat, buy and do, from travel pages, all at once: {"cities": ["Paris",
        "Prague"]}. One search credit per city. Use it to fill a day's meal, a paid experience, and the extras."""
        wanted = [str(c).strip()[:60] for c in _many(city, cities) if str(c).strip()] or [self.city]
        room = max(0, self.kit.searches_left)
        run_now, skipped = wanted[:room], wanted[room:]
        if not run_now:
            return "No web search is left for this plan. Use the places and pages you have."
        outs = await asyncio.gather(*(explore.local_specials(self.kit, c, self.prefs.interests) for c in run_now),
                                    return_exceptions=True)
        good = [o for o in outs if isinstance(o, dict) and "error" not in o]
        if any(fx.has_foreign(p["excerpt"]) for o in good for p in o["pages"]):
            await fx.ensure(self.kit.http)
        cur = self.prefs.currency or "INR"
        parts = []
        for c, out in zip(run_now, outs):
            if isinstance(out, BaseException):
                parts.append(f"{c}: the search failed ({out.__class__.__name__}).")
                continue
            if "error" in out:
                parts.append(f"{c}: {out['error']}")
                continue
            pages = "\n".join(f"- {p['title']} ({p['url']}): {fx.annotate(p['excerpt'], cur)}" for p in out["pages"])
            parts.append(f"{c}, what to eat, buy and do:\n{pages or '- no pages'}")
        if skipped:
            parts.append(f"Not searched, no credits left: {', '.join(skipped)}.")
        if good:
            parts.append("Put the best finds in extras (title, kind, city, why, where, price_note as the page gives it,"
                         " url of that page). A named restaurant or shop you want on a day goes in with addPlaces"
                         " and its city first.")
        return "\n".join(parts)

    async def convertCurrency(self, amount=None, items=None, **args) -> str:
        """Prices from pages in the plan's currency, at today's rate, all in one call:
        {"items": [{"amount": 27, "from": "USD"}, {"amount": 90, "from": "MYR"}]}. One rate fetch serves them all."""
        from app.contracts.tool_io import _currency
        to = _currency(str(args.get("to") or self.prefs.currency or "INR").strip())
        single = {"amount": amount, "from": args.get("from") or args.get("frm") or args.get("currency")}
        rows = [r for r in (items if isinstance(items, list) else []) if isinstance(r, dict)][:12]
        if not rows and amount is not None:
            rows = [single]
        if not rows:
            return 'Give prices, for example {"items": [{"amount": 27, "from": "USD"}]}.'
        await fx.ensure(self.kit.http if self.kit else None)
        lines = []
        for r in rows:
            frm = _currency(str(r.get("from") or r.get("currency") or "").strip())
            try:
                value = float(str(r.get("amount")).replace(",", ""))
            except (TypeError, ValueError):
                lines.append(f"{r.get('amount')!r} is not a number; skipped.")
                continue
            out = fx.convert(value, frm, to)
            lines.append(f"{value:g} {frm} = {out.amount:,.0f} {to} ({out.note or 'same currency'})." if out else
                         f"No rate for {frm or 'that currency'}. Leave that price out rather than guess it.")
        return "\n".join(lines)

    async def addPlaces(self, names=None, interest: str = "", city: str = "", **_) -> str:
        rows = names if isinstance(names, list) else ([names] if isinstance(names, str) and names else [])
        rows = rows or self.kit.found_names
        if not rows:
            return "Give names, for example {\"names\": [\"Kashi Vishwanath Temple\"], \"interest\": \"spiritual\"}."
        found = await explore.add_places(self.kit, rows, str(interest or "").lower().strip(), self._known(),
                                         city=str(city or "").strip()[:60])
        new = self._add(found)
        if not new:
            return "None of those names could be placed near the city. Plan with the places you have."
        return f"{len(new)} places added:\n" + self._rows(new)

    async def getPlaceSummary(self, name: str = "", names=None, **_) -> str:
        """Wikipedia summaries for several places at once: {"names": ["Assi Ghat", "Sarnath"]}."""
        wanted = [str(n).strip()[:80] for n in _many(name, names) if str(n).strip()] or [self.city]
        infos = await asyncio.gather(*(explore.place_summary(n, self.kit.http) for n in wanted), return_exceptions=True)
        size = 500 if len(wanted) == 1 else 260
        parts = []
        for n, info in zip(wanted, infos):
            if isinstance(info, BaseException) or not info.get("summary"):
                parts.append(f"No summary found for {n}.")
                continue
            known = ", ".join(info.get("known_for") or []) or "nothing specific"
            parts.append(f"{info['title']}: {info['summary'][:size]}\nKnown for: {known}.")
        return "\n".join(parts)

    def _rows(self, items: list[Candidate]) -> str:
        return planning.candidate_table(items[:15], self.prefs.currency, self.wd) or "none"

    def getActivityOptions(self, interest: str = "", indoor: bool | None = None, interests=None, **_) -> str:
        """Things to do for one interest, or for several in one call: {"interests": ["music", "walks"]}."""
        base = [c for c in self.candidates if c.kind in ("activity", "event")]
        if isinstance(indoor, bool):
            base = [c for c in base if c.indoor == indoor] or base
        wanted = [str(i).lower().strip() for i in _many(interest, interests) if str(i).strip()]
        if len(wanted) <= 1:
            items = [c for c in base if planning.matches(c, wanted[0])] if wanted else base
            return f"{len(items or base)} found:\n" + self._rows(items or base)
        parts = []
        for i in wanted:
            hit = [c for c in base if planning.matches(c, i)]
            parts.append(f"{i}: {len(hit)} found" + (":\n" + self._rows(hit) if hit else ". Try findNearby."))
        return "\n".join(parts)

    def getFoodOptions(self, max_price: float | None = None, **_) -> str:
        items = [c for c in self.candidates if c.kind == "food"]
        if self.prefs.vegetarian:
            items = [c for c in items if c.veg_friendly is not False]
        try:
            cap = float(max_price) if max_price is not None else None
        except (TypeError, ValueError):
            cap = None
        if cap is not None:
            items = [c for c in items if c.cost_pp <= cap] or sorted(items, key=lambda c: c.cost_pp)[:5]
        return f"{len(items)} found:\n" + self._rows(items)

    @staticmethod
    def _drafts(options) -> list:
        rows = options if isinstance(options, list) else []
        return [o.get("stops") if isinstance(o, dict) else o for o in rows[:3]
                if isinstance(o, (dict, list)) and (o.get("stops") if isinstance(o, dict) else o)]

    def _picks(self, stops) -> tuple[list, list[str]]:
        rows = stops if isinstance(stops, list) else []
        return planning.picks_from_model({"stops": rows}, self.by_id)

    def estimateCost(self, stops=None, options=None, **_) -> str:
        """One draft, or several to compare in one call: {"options": [{"stops": [...]}, {"stops": [...]}]}."""
        drafts = self._drafts(options)
        if drafts:
            return "\n".join(f"Option {n}: " + self.estimateCost(stops=d).replace("\n", " ")
                             for n, d in enumerate(drafts, 1))
        picks, unknown = self._picks(stops)
        if not picks:
            return "Give stops as [{\"id\": ..., \"minutes\": ...}] using ids from the context."
        plan = planning.schedule(picks, self.prefs, self.city)
        budget, limit = self.prefs.budget, int(self.prefs.hours * 60)
        cur = self.prefs.currency
        lines = [f"Total cost {fmt_money(plan.total_cost, cur)} of the {fmt_money(budget, cur)} budget"
                 f" ({'fits' if plan.total_cost <= budget else 'over budget'}).",
                 f"Total time {plan.total_minutes} minutes with travel, of {limit}"
                 f" ({'fits' if plan.total_minutes <= limit else 'too long'}).",
                 f"Runs {plan.stops[0].start} to {plan.stops[-1].end}."]
        if unknown:
            lines.append(f"Unknown ids left out: {', '.join(unknown)}.")
        return "\n".join(lines)

    def validatePlan(self, stops=None, options=None, **_) -> str:
        """One draft, or several checked in one call: {"options": [{"stops": [...]}, {"stops": [...]}]}."""
        drafts = self._drafts(options)
        if drafts:
            return "\n".join(f"Option {n}: " + self.validatePlan(stops=d).replace("\n", " ")
                             for n, d in enumerate(drafts, 1))
        picks, unknown = self._picks(stops)
        if not picks:
            return "Give stops as [{\"id\": ..., \"minutes\": ...}] using ids from the context."
        plan = planning.schedule(picks, self.prefs, self.city)
        issues = planning.validate(plan, self.prefs, self.by_id, self.weather)
        issues += [Issue(code="unknown_place", severity="error", message=f"'{u}' is not one of the listed places.")
                   for u in unknown]
        if not issues:
            return "OK: within budget, time and every constraint."
        return "\n".join(f"- {i.severity}: {i.message}" for i in issues)

    async def recallSession(self, key: str = "", keys=None, **_) -> str:
        """This conversation's own memory: {"keys": ["trip", "turns"]}. With no keys, lists what is saved."""
        wanted = [str(k).strip() for k in _many(key, keys) if str(k).strip()]
        if not wanted:
            names = sorted({n.split(":")[0] for n in await self.store.names()})
            return ("Saved for this conversation: " + ", ".join(names) + ". Ask for trip or turns."
                    if names else "Nothing saved for this conversation yet.")
        parts = []
        for k in wanted:
            if k == "turns":
                rows = await self.store.turns()
                parts.append("Recent turns:\n" + "\n".join(f"- {t['role']}: {t['text'][:240]}" for t in rows)
                             if rows else "No earlier turns.")
            elif k == "trip":
                trip = await self.store.get_json("trip")
                other = (trip or {}).get("city", "")
                if trip and other and other.strip().lower() != str(self.city or "").strip().lower():
                    # an earlier trip somewhere else is not this plan: keeping its days would leak it in
                    parts.append(f"The last trip was for {other}, a different place, so it does not apply. "
                                 f"Plan {self.city} fresh.")
                else:
                    parts.append(trip_text(trip) or "No trip saved yet.")
            else:
                value = await self.store.get_json(k)
                parts.append(f"{k}: " + (json.dumps(value, ensure_ascii=False, default=str)[:1500]
                                         if value is not None else "nothing saved"))
        return "\n".join(parts)[:3000]

    def _offered(self) -> list[str]:
        return [t for t in TOOLS if (t not in EXPLORE or self.kit is not None)
                and (t != "recallSession" or self.store is not None)]

    async def call(self, name: str, args: dict, seconds: float = 10.0) -> str:
        fn = getattr(self, name, None) if name in self._offered() else None
        if fn is None:
            names = self._offered()
            return f"There is no tool called {name}. Tools: {', '.join(names)}."
        args = {k: v for k, v in (args or {}).items() if isinstance(k, str)}
        known = _arguments(fn)
        unused = [k for k in args if k not in known]
        if unused:
            logger.warning("planner sent %s unknown arguments %s", name, unused)
        try:
            result = fn(**args)
            if inspect.isawaitable(result):
                result = await asyncio.wait_for(result, timeout=max(1.0, seconds))
            if unused:
                # tell the model, so it fixes the name on its next call instead of planning without that argument
                result = (f"{result}\nNote: {name} has no argument {', '.join(repr(k) for k in unused)}, so it was not "
                          f"used. {name} takes: {', '.join(sorted(known))}.")
            return result
        except asyncio.TimeoutError:
            return f"{name} took too long. Plan with what you have."
        except Exception as exc:   # a tool must never crash the loop: tell the model and go on
            return f"{name} failed ({exc.__class__.__name__}). Try other arguments or send <final>."


# arguments a tool reads by name from **args, beside the ones in its signature
_EXTRA_ARGS = {"convertCurrency": {"from", "to", "frm", "currency"}}


def _arguments(fn) -> set[str]:
    """The argument names a tool takes, from its own signature, so the list the model is told can never drift."""
    names = {p.name for p in inspect.signature(fn).parameters.values()
             if p.kind not in (p.VAR_KEYWORD, p.VAR_POSITIONAL) and p.name != "self"}
    return names | _EXTRA_ARGS.get(fn.__name__, set())


def _day_problems(data: dict, prefs: Preferences, by_id: dict, weather: dict, city: str, days: int) -> list[Issue]:
    """What is wrong with days 2 to N of a stay: a day missing, too few places, a place used twice, or a day that
    breaks a limit on its own date. Day 1 is checked by the main check."""
    opts = planning.options_of(data)
    out: list[Issue] = []
    if len(opts) < days:
        out.append(Issue(code="missing_days", severity="error",
                         message=f"You sent {len(opts)} of the {days} days. Send all {days}. If the places run thin, "
                                 "make a lighter day with rest time, or search wider for more places."))
    used: set[str] = set()
    start = date.fromisoformat(prefs.date) if prefs.date else None
    food_listed = any(c.kind == "food" for c in by_id.values())
    for k, opt in enumerate(opts[:days], start=1):
        picks, unknown = planning.picks_from_model(opt, by_id)
        repeats = [p[0].name for p in picks if p[0].id in used]
        used |= {p[0].id for p in picks}
        if food_listed and picks and not any(p[0].kind == "food" for p in picks):
            # a day away needs a proper meal; the basics only cover breakfast, water and local rides
            out.append(Issue(code="no_meal", severity="error",
                             message=f"Day {k} has no meal. Add a lunch or dinner place from the list."))
        if k == 1:
            continue
        if unknown:
            out.append(Issue(code="unknown_place", severity="error",
                             message=f"Day {k} uses places not in the list: {', '.join(unknown[:3])}."))
        if repeats:
            out.append(Issue(code="duplicate", severity="error",
                             message=f"Day {k} repeats places from an earlier day: {', '.join(repeats[:3])}."))
        fresh = [p for p in picks if p[0].name not in repeats]
        if len(fresh) < 2:
            out.append(Issue(code="too_few", severity="error", message=f"Day {k} has fewer than 2 new places."))
            continue
        dp = prefs.model_copy(deep=True)
        if start:
            d = start + timedelta(days=k - 1)
            dp.date, dp.day_label = d.isoformat(), d.strftime("%A %-d %b")
        draft = planning.schedule(planning._fit_time(fresh, dp, city), dp, city)
        out += [Issue(code=i.code, severity="error", message=f"Day {k}: {i.message}")
                for i in planning.validate(draft, dp, by_id, weather)
                if i.severity == "error" and i.code not in ("missing_interest", "rain_clash")]
    return out


def kept_day_problems(data: dict, keep: dict[int, list[str]], by_id: dict[str, Candidate]) -> list[Issue]:
    """The days a follow-up did not name keep their places: all but one of them may stay, never fewer."""
    out = []
    opts = planning.options_of(data)
    for k, names in sorted(keep.items()):
        if not names:
            continue
        got = set()
        if k - 1 < len(opts):
            picks, _ = planning.picks_from_model(opts[k - 1], by_id)
            got = {c.name.strip().lower() for c, _, _ in picks}
        kept = [n for n in names if n.strip().lower() in got]
        if len(kept) < max(1, len(names) - 1):
            out.append(Issue(code="changed_kept_day", severity="error",
                             message=f"Day {k} was not part of the change; keep its places: {', '.join(names[:5])}."))
    return out


def changed_day_problems(data: dict, changed: dict[int, list[str]], by_id: dict[str, Candidate]) -> list[Issue]:
    """A day the follow-up names has to change: at least half of its places are new, or it isn't rebuilt."""
    out = []
    opts = planning.options_of(data)
    for k, names in sorted(changed.items()):
        if not names or k - 1 >= len(opts):
            continue
        picks, _ = planning.picks_from_model(opts[k - 1], by_id)
        got = [c.name.strip().lower() for c, _, _ in picks]
        old = {n.strip().lower() for n in names}
        new = [g for g in got if g not in old]
        if got and len(new) * 2 < len(got):
            out.append(Issue(code="unchanged_named_day", severity="error",
                             message=f"Day {k} is the day they asked to change; rebuild it around the change with "
                                     f"mostly new places, not {', '.join(names[:4])}."))
    return out


def route_day_problems(data: dict, prefs: Preferences, by_id: dict, city: str, days: int) -> list[Issue]:
    """A trip through several cities: each day stays in one city, the cities come in the order asked, and every
    city that has places gets at least one day."""
    from app.tools.planning import city_of
    route = [city] + [c for c in (prefs.route or []) if c.lower() != city.lower()]
    if len(route) < 2 or days < 2:
        return []
    order = {c.lower(): n for n, c in enumerate(route)}
    out: list[Issue] = []
    seen_at: list[int] = []
    covered: set[str] = set()
    for k, opt in enumerate(planning.options_of(data)[:days], start=1):
        picks, _ = planning.picks_from_model(opt, by_id)
        here = list(dict.fromkeys(city_of(p[0], city) for p in picks))
        covered |= {h.lower() for h in here}
        if len(here) > 1:
            out.append(Issue(code="mixed_cities", severity="error",
                             message=f"Day {k} mixes {' and '.join(here)}. Keep each day in one city; the move to "
                                     "the next city is the morning of its first day."))
            continue
        if here:
            seen_at.append(order.get(here[0].lower(), 0))
    if seen_at != sorted(seen_at):
        out.append(Issue(code="route_order", severity="error",
                         message="The cities are out of order. Go " + ", then ".join(route) + ", each on days in a row."))
    have = {city_of(c, city).lower() for c in by_id.values()}
    missing = [c for c in route if c.lower() not in covered and c.lower() in have]
    if missing and days >= len(route):
        out.append(Issue(code="missing_city", severity="error",
                         message=f"{', '.join(missing)} has no day. Give every city of the route its days, using the"
                                 " places tagged with that city."))
    return out


def budget_gap(data: dict, prefs: Preferences, by_id: dict, city: str, days: int) -> tuple[float, float]:
    """What the days spend on places, for everyone, against the money set aside for the days."""
    spent = 0.0
    for opt in planning.options_of(data)[:days]:
        picks, _ = planning.picks_from_model(opt, by_id)
        spent += sum(p[0].cost_pp for p in picks) * max(1, prefs.people)
    return spent, prefs.budget * days


# ---------- the loop ----------

@dataclass
class Result:
    data: dict
    plan: Plan
    picks_count: int
    options: int


async def run(llm: LLMClient, prefs: Preferences, candidates: list[Candidate], weather: dict, city: str, *,
              persona: str = "", change: str = "", on_screen: list[str] | None = None, options: int = 1,
              max_steps: int = 5, max_tools: int = 3, retries: int = 2, deadline: float | None = None, max_tokens: int = 1800,
              label: str = "Planning with tools", kit: explore.Kit | None = None, report: str = "", days: int = 1,
              follow_up: str = "", store=None, keep: dict[int, list[str]] | None = None,
              changed: dict[int, list[str]] | None = None, effort: str | None = None, words: str = ""):
    box = Toolbox(prefs, candidates, weather, city, kit, store)
    box.days = days
    n = 1 if change else max(1, min(options, 7 if days > 1 else 3))
    context = planning.compose_input(prefs, candidates, weather, change, on_screen)
    if report:
        context = report + "\n\n" + context
    if kit is None:
        context += "\nOnly getActivityOptions, getFoodOptions, estimateCost and validatePlan are available now."
    if box.store is not None:
        context += ("\nrecallSession is available: this conversation's saved trip and recent turns, if you need"
                    " more than the context shows.")
    if days > 1 and not change:
        context += (f"\nThis is a {days}-day stay. Send one option per day, in order (option 1 is day 1), up to {days}."
                    " No place on two days. The budget and time above are for each day. You own every day: if the places run"
                    " thin, make a lighter day with rest or free time rather than leaving a day out."
                    f" Send all {days} days; search wider for more places if you need them.")
    if follow_up:
        context += (f"\nThis is a follow-up on the trip they already have. They said: \"{follow_up}\". Plan every day"
                    " again with that change made, and keep what they didn't ask to change.")
    if words.strip():
        # the user's own message beside what the first step read from it, so a misread can be caught here
        context += f"\nThe user's own words: \"{' '.join(words.split())[:500]}\""
    context += f"\nOptions to make: {n}. Tool calls you may use: {max_tools}."
    if kit is not None and kit.searches_left:
        context += f" Web searches you may use: {kit.searches_left}."
    system = (persona + "\n\n" if persona else "") + SYSTEM
    messages = [{"role": "system", "content": system}, {"role": "user", "content": context}]
    deadline = deadline or (time.perf_counter() + 30)

    yield _step("draft", label, "running", tool="planner")
    t0 = time.perf_counter()
    tools_used, seen, empties, fixes, steps = 0, set(), 0, 0, 0
    nudged = False
    budget_nudged = False   # one push to use the money the days leave over, never more
    best: Result | None = None   # a plan that already passed every check, kept if the push goes wrong
    contract_fixes = check_fixes = 0
    while True:
        if steps >= max_steps:
            yield _step("repair", f"Still not right after {fixes} fixes", "fallback",
                        "Switching to the rule-based planner, which enforces every limit.", None, "generateFinalPlan")
            yield ("final", best)
            return
        if time.perf_counter() > deadline:
            yield _step("draft", label, "fallback", "Took too long. Switching to the rule-based planner.",
                        _ms(t0), "planner")
            yield ("final", best)
            return
        try:
            text = await asyncio.wait_for(
                llm.chat_text(messages, max_tokens=max_tokens, temperature=0.4,
                              label="plan" if steps == 0 else f"plan_{steps}",
                              **({"effort": effort} if effort else {})),
                timeout=max(3.0, deadline - time.perf_counter()))
        except asyncio.TimeoutError:
            yield _step("draft", label, "fallback", "The model took too long. Switching to the rule-based planner.",
                        _ms(t0), "planner")
            yield ("final", best)
            return
        except LLMError as exc:
            yield _step("draft", label, "fallback", f"{exc} Switching to the rule-based planner.", _ms(t0), "planner")
            yield ("final", best)
            return
        steps += 1
        turn = parse_turn(text)
        if turn.kind == "empty":
            empties += 1
            if empties >= 2:
                yield _step("draft", label, "fallback", "The model went quiet. Switching to the rule-based planner.",
                            _ms(t0), "planner")
                yield ("final", best)
                return
            continue
        messages.append({"role": "assistant", "content": text[:4000]})
        short = time.perf_counter() > deadline - 8

        if turn.kind == "tool":
            key = turn.name + json.dumps(turn.args, sort_keys=True, default=str)
            if key in seen or tools_used >= max_tools or short:
                why = ("You already have that result." if key in seen else
                       "Time is short." if short else "That is the tool limit.")
                messages.append({"role": "user", "content": f"<observation>{why} Send <final> now.</observation>"})
                if nudged:   # second time without a final: give up on the model
                    yield _step("draft", label, "fallback", "The planner kept calling tools. Switching to rules.",
                                _ms(t0), "planner")
                    yield ("final", best)
                    return
                nudged = True
                continue
            seen.add(key)
            tools_used += 1
            tid = f"tool{tools_used}"
            t1 = time.perf_counter()
            yield _step(tid, TOOLS.get(turn.name, turn.name), "running", turn.thought, tool=turn.name)
            result = await box.call(turn.name, turn.args, seconds=deadline - time.perf_counter() - 6)
            first = result.splitlines()[0][:140] if result else ""
            yield _step(tid, TOOLS.get(turn.name, turn.name), "done", first, _ms(t1), turn.name)
            messages.append({"role": "user",
                             "content": f"<observation tool=\"{turn.name}\">\n{result}\n</observation>"})
            continue

        # a final answer: hold it to the contract, then to the checker
        problem = ""
        try:
            out = ComposeOut.model_validate(turn.data if turn.data is not None else {})
            data = out.model_dump()
        except ValidationError as exc:
            data, problem = None, (errors_text(exc) if turn.data is not None else "it was not a JSON plan inside <final>")
        if data is None:
            fixes += 1
            contract_fixes += 1
            if contract_fixes > retries:   # a broken answer gets the layer's retries (PLANNER_RETRIES), no more
                yield _step("draft", label, "fallback", f"The plan format was still broken ({problem}). "
                            "Switching to the rule-based planner.", _ms(t0), "planner")
                yield ("final", best)
                return
            llm.usage.contract_retries += 1
            messages.append({"role": "user", "content": f"<observation>Your final answer broke the plan format: "
                             f"{problem}. Send <final> again with the full JSON, fixed.</observation>"})
            continue

        if data.get("corrections") and words.strip():
            fixed = planning.apply_corrections(prefs, data["corrections"], words)
            if fixed:
                logger.info("planner corrected the first step: %s", ", ".join(fixed))
                yield _step("correct", "Checking what you asked for", "done",
                            "Went back to your own words for " + ", ".join(planning.said_as(f) for f in fixed),
                            None, "planner")
            data["corrections"] = []
        picks, unknown = planning.picks_from_model(data, box.by_id)
        n_opts = len(planning.options_of(data))
        yield _step("draft", label, "done", f"{len(picks)} stops proposed" + (f", {n_opts} options" if n_opts > 1 else "")
                    + (f" after {tools_used} tool call{'s' if tools_used != 1 else ''}" if tools_used else ""),
                    _ms(t0), "planner")
        picks = planning._fit_time(picks, prefs, city) if picks else picks
        plan = planning.finish(planning.schedule(picks, prefs, city), data)
        plan.composed_by = "model"
        cid = f"check{fixes}"
        clabel = "Checking the plan" if fixes == 0 else "Re-checking the plan"
        yield _step(cid, clabel, "running", tool="validatePlan")
        t1 = time.perf_counter()
        later = [c for opt in planning.options_of(data)[1:days] for c, _, _ in planning.picks_from_model(opt, box.by_id)[0]
                 ] if days > 1 else []
        issues = planning.validate(plan, prefs, box.by_id, weather, elsewhere=later)
        issues += [Issue(code="unknown_place", severity="error", message=f"'{u}' is not one of the listed places.")
                   for u in unknown]
        if not picks:
            issues.append(Issue(code="no_stops", severity="error", message="The plan has no stops from the list."))
        plan.issues = issues
        errors = [i for i in issues if i.severity == "error"]
        # a stay of several days: the planner owns every day, so its later days are held to the checks too
        day_errors = _day_problems(data, prefs, box.by_id, weather, city, days) if days > 1 and not change else []
        if keep and days > 1:   # a follow-up that names some days leaves the other days as they were
            day_errors = day_errors + kept_day_problems(data, keep, box.by_id)
        if changed and days > 1:   # and the days it names are rebuilt, not handed back as they were
            day_errors = day_errors + changed_day_problems(data, changed, box.by_id)
        if prefs.route and days > 1 and not change and not prefs.weeks:   # several cities: one a day, in order
            day_errors = day_errors + route_day_problems(data, prefs, box.by_id, city, days)
        if not errors and day_errors and (check_fixes >= retries or steps >= max_steps
                                          or time.perf_counter() > deadline - 20):
            # day 1 is good and there's no room for another fix: keep the planner's days; each later day that
            # still fails is checked again on its own and rebuilt from the places left, not the whole trip
            day_errors = []
        if not errors and day_errors:
            errors = day_errors
        elif not errors and not budget_nudged and days > 1 and not change and not prefs.budget_assumed and (
                steps < max_steps - 2 and check_fixes < retries and time.perf_counter() < deadline - 30):
            # every check passes; a trip that leaves much of its money for the days unused is sent back once to
            # look up what the place is famous to eat, buy and do, and to use it
            spent, room_left = budget_gap(data, prefs, box.by_id, city, days)
            extras = (data or {}).get("extras") or []
            if room_left > 0 and (spent < 0.6 * room_left or (not extras and spent < 0.85 * room_left)):
                budget_nudged = True
                best = Result(data=data, plan=plan, picks_count=len(picks), options=n_opts)
                cur = prefs.currency or "INR"
                cities = ", ".join([city] + [c for c in (prefs.route or []) if c.lower() != city.lower()])
                search = (f" Call findLocalSpecials for {cities} first." if kit is not None and kit.searches_left > 0
                          else "")
                yield _step(cid, clabel, "done", "Within budget, time and your constraints", _ms(t1), "validatePlan")
                yield _step(f"budget{fixes}", "Making the most of the budget", "running",
                            f"{fmt_money(room_left - spent, cur)} left for the days", tool="planner")
                messages.append({"role": "user", "content": (
                    f"<observation tool=\"validatePlan\">Every check passes, but the days spend "
                    f"{fmt_money(spent, cur)} of the {fmt_money(room_left, cur)} set aside for them, so "
                    f"{fmt_money(room_left - spent, cur)} sits unused. They want to explore and try new things with "
                    f"it.{search} Then rebuild the days: a proper lunch or dinner at a good local place every day, a "
                    "paid experience where it fits (a guided tour, a class, a show, a food walk, a famous museum) "
                    "over another free stop, and put the best things to eat, buy and try in extras: famous dishes, "
                    "what the place is known to sell (gadgets, books, antiques, auctions, crafts, fashion), matched "
                    "to their interests. Keep every limit and send <final> again with every day.</observation>")})
                continue
            yield _step(cid, clabel, "done", "Within budget, time and your constraints" + (
                f" ({len(issues)} note{'s' if len(issues) != 1 else ''})" if issues else ""), _ms(t1), "validatePlan")
            yield ("final", Result(data=data, plan=plan, picks_count=len(picks), options=n_opts))
            return
        elif not errors:
            yield _step(cid, clabel, "done", "Within budget, time and your constraints" + (
                f" ({len(issues)} note{'s' if len(issues) != 1 else ''})" if issues else ""), _ms(t1), "validatePlan")
            yield ("final", Result(data=data, plan=plan, picks_count=len(picks), options=n_opts))
            return
        yield _step(cid, clabel, "failed", "; ".join(e.message for e in errors[:3]), _ms(t1), "validatePlan")
        fixes += 1
        check_fixes += 1
        if check_fixes > retries:   # a planner that can't pass the checks after its retries hands over in time
            yield _step("draft", label, "fallback", f"The plan still broke the checks after {retries} "
                        f"retr{'y' if retries == 1 else 'ies'}. Switching to the rule-based planner.", _ms(t0), "planner")
            yield ("final", best)
            return
        if steps >= max_steps:
            continue   # the cap check at the top reports the fallback
        yield _step(f"revise{fixes}", "Fixing the plan", "running",
                    f"Asking the planner to fix {len(errors)} problem{'s' if len(errors) != 1 else ''}", tool="planner")
        feedback = "\n".join(f"- {e.message}" for e in errors)
        which = "These days broke the checks" if errors is day_errors else "Option 1 broke these checks"
        messages.append({"role": "user", "content": f"<observation tool=\"validatePlan\">{which}:\n"
                         f"{feedback}\nFix exactly these and send <final> again with every option.</observation>"})
