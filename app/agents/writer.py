"""The writer agent (generateFinalPlan): once the plan is chosen and checked, it explains it, streamed.

The model writes tagged parts (<summary>, one <why id=...> per stop, <tradeoffs>, <backup>). As text arrives,
the parser below turns it into "write" events so the page fills in word by word; at the end the parts are
held to the WriterOut contract and sent as one "story" event. Every figure on the page still comes from the
app: the writer only writes words, and if it fails or runs late the planner's own words stay.
"""

import re
import time

from pydantic import ValidationError

from app import prompts
from app.contracts import Plan, Preferences, WriterOut
from app.core.llm import LLMClient, LLMError
from app.tools.preferences import fmt_money

SYSTEM = prompts.load("writer")
_OPEN = re.compile(r"<(summary|tradeoffs|backup)>|<why\s+id\s*=\s*[\"']?([^\"'>\s]+)[\"']?\s*>")


def context(prefs: Preferences, plan: Plan, weather: dict, request: str, notes: str = "") -> str:
    you = {"mood": prefs.mood, "energy": prefs.energy, "interests": prefs.interests, "occasion": prefs.occasion,
           "budget": fmt_money(prefs.budget, prefs.currency), "hours": prefs.hours, "vegetarian": prefs.vegetarian,
           "avoid_crowds": prefs.avoid_crowds, "other": prefs.other_constraints, "people": prefs.people,
           "kids": prefs.kids}
    lines = [f"The user wrote: <user>{request[:600]}</user>" if request else "The user filled in the form.",
             f"About them: {you}", f"Weather: {weather.get('text', '')}",
             f"Plan total: {fmt_money(plan.total_cost, prefs.currency)} of {fmt_money(prefs.budget, prefs.currency)},"
             f" {plan.total_minutes} of {int(prefs.hours * 60)} minutes.", "Stops in order:"]
    for s in plan.stops:
        notes = "; ".join(x for x in (s.speciality, s.timing_note, s.open_note,
                                     (s.place.note[:80] if s.place and s.place.note else "")) if x)
        lines.append(f"- [{s.candidate_id}] {s.title} ({s.kind}, {s.category}, {s.area or 'nearby'}),"
                     f" {fmt_money(s.cost, prefs.currency)}"
                     f"{' per person' if prefs.people > 1 else ''}. Notes: {notes or 'none'}."
                     f" Planner's reason: {s.why or 'none'}")
    if plan.tradeoffs:
        lines.append("Planner's trade-offs: " + " | ".join(plan.tradeoffs))
    if plan.backup:
        lines.append("Planner's plan B: " + plan.backup)
    if prefs.request:
        lines.insert(1, f"Standalone request: {prefs.request}")
    if notes:
        lines.append(notes[:3000])
    return "\n".join(lines)


class TagStream:
    """Turns streamed tagged text into (field, id, delta) pieces without waiting for a tag to close."""

    def __init__(self) -> None:
        self.buf = ""
        self.field = ""
        self.sid = ""
        self.parts: dict = {"summary": "", "why": {}, "tradeoffs": "", "backup": ""}
        self.closed: set[tuple[str, str]] = set()   # (field, id) of every part whose closing tag arrived

    def _emit(self, text: str):
        if not text or not self.field:
            return
        if self.field == "why":
            self.parts["why"][self.sid] = self.parts["why"].get(self.sid, "") + text
        else:
            self.parts[self.field] += text
        yield (self.field, self.sid, text)

    def feed(self, piece: str):
        self.buf += piece
        while self.buf:
            if not self.field:
                m = _OPEN.search(self.buf)
                if not m:
                    # keep a possible half tag; drop anything else outside tags
                    cut = self.buf.rfind("<")
                    self.buf = self.buf[cut:] if cut != -1 else ""
                    return
                self.field, self.sid = ("why", m.group(2)) if m.group(2) else (m.group(1), "")
                self.buf = self.buf[m.end():]
                continue
            close = f"</{self.field}>"
            i = self.buf.find(close)
            if i != -1:
                yield from self._emit(self.buf[:i])
                self.buf = self.buf[i + len(close):]
                self.closed.add((self.field, self.sid))
                self.field, self.sid = "", ""
                continue
            # hold back a tail that could be the start of the closing tag
            j = self.buf.rfind("<")
            safe = self.buf if j == -1 or len(self.buf) - j >= len(close) else self.buf[:j]
            yield from self._emit(safe)
            self.buf = self.buf[len(safe):]
            return

    def flush(self):
        if self.field and self.buf and not self.buf.startswith("</"):
            yield from self._emit(self.buf)
        self.buf = ""


def finish(parts: dict, plan: Plan, closed: set[tuple[str, str]] | None = None) -> WriterOut | None:
    """The finished write-up. A part counts only when its closing tag arrived; any part the model left half
    written (it ran out of time or tokens) goes back to the planner's own words, so the page never keeps a
    sentence cut off mid-way. Returns None only when the writer finished nothing at all."""
    closed = closed if closed is not None else {("summary", ""), ("tradeoffs", ""), ("backup", "")} | {
        ("why", k) for k in parts["why"]}
    ids = {s.candidate_id for s in plan.stops}

    def done(field: str, sid: str = "") -> bool:
        text = parts["why"].get(sid, "") if field == "why" else parts[field]
        return (field, sid) in closed and bool(text.strip())

    finished = done("summary") or any(done("why", i) for i in ids)
    split = re.split(r"\n+|(?<=[.!?])\s+(?=[A-Z])", parts["tradeoffs"])
    try:
        out = WriterOut.model_validate({
            "summary": parts["summary"].strip() if done("summary") else plan.summary,
            "why": {s.candidate_id: (parts["why"][s.candidate_id].strip() if done("why", s.candidate_id) else s.why)
                    for s in plan.stops if s.candidate_id in ids and (done("why", s.candidate_id) or s.why)},
            "tradeoffs": [t.strip(" -•") for t in split if t.strip(" -•")] if done("tradeoffs") else plan.tradeoffs,
            "backup": parts["backup"].strip() if done("backup") else plan.backup,
        })
    except ValidationError:
        return None
    return out if finished else None


def restore(plan: Plan) -> WriterOut | None:
    """The planner's own words, sent when the writer fails after some text already reached the page."""
    try:
        return WriterOut.model_validate({"summary": plan.summary, "why": {s.candidate_id: s.why for s in plan.stops if s.why},
                                         "tradeoffs": plan.tradeoffs, "backup": plan.backup})
    except ValidationError:
        return None


async def run(llm: LLMClient, prefs: Preferences, plan: Plan, weather: dict, request: str, *,
              deadline: float, max_tokens: int = 700, notes: str = ""):
    """Yields write events, then ("final", WriterOut | None)."""
    t0 = time.perf_counter()
    yield {"type": "step", "id": "write", "label": "Writing why each stop fits you", "status": "running",
           "detail": "", "tool": "generateFinalPlan"}
    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": context(prefs, plan, weather, request, notes)}]
    stream = TagStream()
    late = False
    wrote = False
    try:
        async for piece in llm.stream_text(messages, max_tokens=max_tokens, temperature=0.5, label="write"):
            for field, sid, delta in stream.feed(piece):
                wrote = True
                yield {"type": "write", "field": field, "id": sid, "delta": delta}
            if time.perf_counter() > deadline:
                late = True
                break
        for field, sid, delta in stream.flush():
            yield {"type": "write", "field": field, "id": sid, "delta": delta}
    except LLMError as exc:
        yield {"type": "step", "id": "write", "label": "Writing why each stop fits you", "status": "fallback",
               "detail": f"{exc} Keeping the planner's own words.", "tool": "generateFinalPlan",
               "ms": int((time.perf_counter() - t0) * 1000)}
        yield ("final", restore(plan) if wrote else None)
        return
    out = finish(stream.parts, plan, stream.closed)
    ms = int((time.perf_counter() - t0) * 1000)
    if out is None:
        yield {"type": "step", "id": "write", "label": "Writing why each stop fits you", "status": "fallback",
               "detail": "The write-up was unusable, so the planner's own words stay.", "tool": "generateFinalPlan",
               "ms": ms}
        out = restore(plan) if wrote else None
    else:
        yield {"type": "step", "id": "write", "label": "Writing why each stop fits you", "status": "done",
               "detail": ("Cut short to stay quick" if late else f"Reasons for {len(out.why)} of {len(plan.stops)} stops"),
               "tool": "generateFinalPlan", "ms": ms}
    yield ("final", out)
