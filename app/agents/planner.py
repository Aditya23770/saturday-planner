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
import re
import time
from dataclasses import dataclass, field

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
}
EXPLORE = {"findNearby", "searchWeb", "addPlaces", "getPlaceSummary"}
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


def _step(sid: str, label: str, status: str, detail: str = "", ms: int | None = None, tool: str = "") -> dict:
    event = {"type": "step", "id": sid, "label": label, "status": status, "detail": detail, "tool": tool}
    if ms is not None:
        event["ms"] = ms
    return event


def _ms(t0: float) -> int:
    return int((time.perf_counter() - t0) * 1000)


# ---------- the tools the planner can call ----------

class Toolbox:
    def __init__(self, prefs: Preferences, candidates: list[Candidate], weather: dict, city: str,
                 kit: explore.Kit | None = None):
        self.prefs, self.weather, self.city = prefs, weather, city
        self.candidates = candidates          # the orchestrator's own list: places added here reach the plan
        self.by_id = {c.id: c for c in candidates}
        self.wd = planning.weekday(prefs)
        self.kit = kit
        self.added = 0

    def _add(self, found: list[Candidate]) -> list[Candidate]:
        new = [c for c in found if c.id not in self.by_id]
        for c in new:
            self.candidates.append(c)
            self.by_id[c.id] = c
        self.added += len(new)
        return new

    def _known(self) -> set[str]:
        return set(self.by_id) | {c.name.lower() for c in self.candidates}

    # ---- tools that go back out for more context ----

    async def findNearby(self, interest: str = "", radius_km: float = 8, **_) -> str:
        interest = str(interest or "").lower().strip()
        if not interest:
            return "Name the interest to search for, for example {\"interest\": \"spiritual\"}."
        new = self._add(await explore.find_nearby(self.kit, interest, radius_km, self.prefs.vegetarian, self._known()))
        if not new:
            return f"No new {interest} places on the map within {radius_km} km. Try searchWeb for named places."
        return f"{len(new)} new {interest} places added:\n" + self._rows(new)

    async def searchWeb(self, query: str = "", **_) -> str:
        out = await explore.search_web(self.kit, query)
        if "error" in out:
            return out["error"]
        if any(fx.has_foreign(p["excerpt"]) for p in out["pages"]):
            await fx.ensure(self.kit.http)   # today's rates, so foreign prices read in rupees too
        cur = self.prefs.currency or "INR"
        pages = "\n".join(f"- {p['title']}: {fx.annotate(p['excerpt'], cur)}" for p in out["pages"]) or "- no pages"
        names = ", ".join(out["names"]) or "none found"
        return (f"Searched \"{out['query']}\".\n{pages}\nPlace names in those pages: {names}\n"
                "Use addPlaces with the names that fit to put them on the map.")

    async def convertCurrency(self, amount=None, **args) -> str:
        """A price from a page in the plan's currency, at today's rate."""
        frm = str(args.get("from") or args.get("frm") or args.get("currency") or "").strip()
        to = str(args.get("to") or self.prefs.currency or "INR").strip()
        try:
            value = float(str(amount).replace(",", ""))
        except (TypeError, ValueError):
            return 'Give a number and its currency, for example {"amount": 27, "from": "USD"}.'
        from app.contracts.tool_io import _currency
        frm, to = _currency(frm), _currency(to)
        await fx.ensure(self.kit.http if self.kit else None)
        out = fx.convert(value, frm, to)
        if out is None:
            return f"No rate for {frm or 'that currency'}. Leave the price out rather than guess it."
        return f"{value:g} {frm} = {out.amount:,.0f} {to} ({out.note or 'same currency'})."

    async def addPlaces(self, names=None, interest: str = "", **_) -> str:
        rows = names if isinstance(names, list) else ([names] if isinstance(names, str) and names else [])
        rows = rows or self.kit.found_names
        if not rows:
            return "Give names, for example {\"names\": [\"Kashi Vishwanath Temple\"], \"interest\": \"spiritual\"}."
        found = await explore.add_places(self.kit, rows, str(interest or "").lower().strip(), self._known())
        new = self._add(found)
        if not new:
            return "None of those names could be placed near the city. Plan with the places you have."
        return f"{len(new)} places added:\n" + self._rows(new)

    async def getPlaceSummary(self, name: str = "", **_) -> str:
        name = str(name or self.city).strip()[:80]
        info = await explore.place_summary(name, self.kit.http)
        if not info.get("summary"):
            return f"No summary found for {name}."
        known = ", ".join(info.get("known_for") or []) or "nothing specific"
        return f"{info['title']}: {info['summary'][:500]}\nKnown for: {known}."

    def _rows(self, items: list[Candidate]) -> str:
        return planning.candidate_table(items[:15], self.prefs.currency, self.wd) or "none"

    def getActivityOptions(self, interest: str = "", indoor: bool | None = None, **_) -> str:
        items = [c for c in self.candidates if c.kind in ("activity", "event")]
        if interest:
            hit = [c for c in items if planning.matches(c, str(interest).lower().strip())]
            items = hit or items
        if isinstance(indoor, bool):
            items = [c for c in items if c.indoor == indoor] or items
        return f"{len(items)} found:\n" + self._rows(items)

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

    def _picks(self, stops) -> tuple[list, list[str]]:
        rows = stops if isinstance(stops, list) else []
        return planning.picks_from_model({"stops": rows}, self.by_id)

    def estimateCost(self, stops=None, **_) -> str:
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

    def validatePlan(self, stops=None, **_) -> str:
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

    async def call(self, name: str, args: dict, seconds: float = 10.0) -> str:
        fn = getattr(self, name, None) if name in TOOLS else None
        if name in EXPLORE and self.kit is None:
            fn = None
        if fn is None:
            names = [t for t in TOOLS if t not in EXPLORE or self.kit is not None]
            return f"There is no tool called {name}. Tools: {', '.join(names)}."
        try:
            result = fn(**{k: v for k, v in (args or {}).items() if isinstance(k, str)})
            if inspect.isawaitable(result):
                result = await asyncio.wait_for(result, timeout=max(1.0, seconds))
            return result
        except asyncio.TimeoutError:
            return f"{name} took too long. Plan with what you have."
        except Exception as exc:   # a tool must never crash the loop: tell the model and go on
            return f"{name} failed ({exc.__class__.__name__}). Try other arguments or send <final>."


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
              label: str = "Planning with tools", kit: explore.Kit | None = None, report: str = ""):
    box = Toolbox(prefs, candidates, weather, city, kit)
    n = 1 if change else max(1, min(options, 3))
    context = planning.compose_input(prefs, candidates, weather, change, on_screen)
    if report:
        context = report + "\n\n" + context
    if kit is None:
        context += "\nOnly getActivityOptions, getFoodOptions, estimateCost and validatePlan are available now."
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
    contract_fixes = check_fixes = 0
    while True:
        if steps >= max_steps:
            yield _step("repair", f"Still not right after {fixes} fixes", "fallback",
                        "Switching to the rule-based planner, which enforces every limit.", None, "generateFinalPlan")
            yield ("final", None)
            return
        if time.perf_counter() > deadline:
            yield _step("draft", label, "fallback", "Took too long. Switching to the rule-based planner.",
                        _ms(t0), "planner")
            yield ("final", None)
            return
        try:
            text = await llm.chat_text(messages, max_tokens=max_tokens, temperature=0.4,
                                       label="plan" if steps == 0 else f"plan_{steps}")
        except LLMError as exc:
            yield _step("draft", label, "fallback", f"{exc} Switching to the rule-based planner.", _ms(t0), "planner")
            yield ("final", None)
            return
        steps += 1
        turn = parse_turn(text)
        if turn.kind == "empty":
            empties += 1
            if empties >= 2:
                yield _step("draft", label, "fallback", "The model went quiet. Switching to the rule-based planner.",
                            _ms(t0), "planner")
                yield ("final", None)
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
                    yield ("final", None)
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
                yield ("final", None)
                return
            llm.usage.contract_retries += 1
            messages.append({"role": "user", "content": f"<observation>Your final answer broke the plan format: "
                             f"{problem}. Send <final> again with the full JSON, fixed.</observation>"})
            continue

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
        issues = planning.validate(plan, prefs, box.by_id, weather)
        issues += [Issue(code="unknown_place", severity="error", message=f"'{u}' is not one of the listed places.")
                   for u in unknown]
        if not picks:
            issues.append(Issue(code="no_stops", severity="error", message="The plan has no stops from the list."))
        plan.issues = issues
        errors = [i for i in issues if i.severity == "error"]
        if not errors:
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
            yield ("final", None)
            return
        if steps >= max_steps:
            continue   # the cap check at the top reports the fallback
        yield _step(f"revise{fixes}", "Fixing the plan", "running",
                    f"Asking the planner to fix {len(errors)} problem{'s' if len(errors) != 1 else ''}", tool="planner")
        feedback = "\n".join(f"- {e.message}" for e in errors)
        messages.append({"role": "user", "content": f"<observation tool=\"validatePlan\">Option 1 broke these checks:\n"
                         f"{feedback}\nFix exactly these and send <final> again with every option.</observation>"})
