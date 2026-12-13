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
from app.contracts.tool_io import _currency
from app.core.llm import LLMClient, LLMError
from app.tools import fx
from app.tools.preferences import fmt_money

SYSTEM = prompts.load("writer")
_ATTR = re.compile(r"(\w+)\s*=\s*[\"']?([^\"'\s/>]+)")
_TAG = "<convert"
# "₹10,800 (120 USD)", "₹11,090–₹14,695 (120–159 USD)", "$27 (about ₹2,295)": a foreign price already paired with rupees
_DONE = re.compile(r"₹\s?[\d,.]+(?:\s?[–-]\s?₹?\s?[\d,.]+)?\s*\([^()]*\)|[^\s()]+(?:\s[A-Za-z]{3})?\s?\(about ₹[^()]*\)")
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


class CurrencyTool:
    """The writer's convertCurrency tool. The model writes <convert amount="20" from="USD"/> where a price goes;
    the tag is resolved as the text streams, so the page shows today's figure in the user's currency and the
    writer never does the arithmetic itself. A final check (sweep) converts any foreign price the model wrote
    without the tool, so a figure missed by the earlier steps still reaches the page in rupees."""

    def __init__(self, to: str = "INR", limit: int = 10) -> None:
        self.to = (to or "INR").upper()
        self.limit = max(0, limit)
        self.calls: list[dict] = []
        self.swept = 0
        self.buf = ""

    def call(self, attrs: str) -> str:
        args = {k.lower(): v for k, v in _ATTR.findall(attrs)}
        frm = str(_currency(args.get("from") or args.get("currency") or "") or "").upper()
        try:
            amount = float(str(args.get("amount", "")).replace(",", ""))
        except ValueError:
            return ""
        if amount <= 0 or len(frm) != 3:
            return ""
        plain = f"{amount:,.0f} {frm}" if amount >= 100 else f"{amount:g} {frm}"
        if len(self.calls) >= self.limit:
            return plain
        out = fx.convert(amount, frm, self.to)
        self.calls.append({"amount": amount, "from": frm, "to": self.to,
                           "result": round(out.amount, 2) if out else None, "note": out.note if out else "no rate"})
        if out is None:
            return plain
        if frm == self.to:
            return fmt_money(amount, self.to)
        return f"{fmt_money(out.amount, self.to)} ({plain})"

    def feed(self, piece: str) -> str:
        """Text with every finished tag resolved; a tag still arriving is held back until it closes."""
        self.buf += piece
        out: list[str] = []
        while self.buf:
            i = self.buf.lower().find(_TAG)
            if i == -1:
                keep = 0   # hold a tail that could be the start of a tag
                for k in range(min(len(_TAG) - 1, len(self.buf)), 0, -1):
                    if _TAG.startswith(self.buf[-k:].lower()):
                        keep = k
                        break
                out.append(self.buf[:len(self.buf) - keep])
                self.buf = self.buf[len(self.buf) - keep:]
                break
            out.append(self.buf[:i])
            rest = self.buf[i:]
            j = rest.find(">")
            if j == -1:
                if len(rest) > 160:   # not a real tag: let it through as text
                    out.append(rest)
                    rest = ""
                self.buf = rest
                break
            out.append(self.call(rest[len(_TAG):j]))
            self.buf = re.sub(r"^\s*</convert>", "", rest[j + 1:], flags=re.I)
        return re.sub(r"</convert>", "", "".join(out), flags=re.I)

    def flush(self) -> str:
        text, self.buf = self.buf, ""
        return "" if text.lower().startswith(_TAG) else text

    def sweep(self, text: str) -> str:
        if not text or self.to != "INR" or not fx.has_foreign(text):
            return text
        kept: list[str] = []

        def hide(m: re.Match) -> str:   # figures already shown in rupees stay as they are
            kept.append(m.group(0))
            return f"\x00{len(kept) - 1}\x00"

        masked = _DONE.sub(hide, text)
        fixed = fx.annotate(masked, self.to)
        self.swept += fixed.count("(about ₹") - masked.count("(about ₹")
        return re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], fixed)

    def sweep_out(self, out: WriterOut) -> WriterOut:
        return out.model_copy(update={"summary": self.sweep(out.summary), "backup": self.sweep(out.backup),
                                      "why": {k: self.sweep(v) for k, v in out.why.items()},
                                      "tradeoffs": [self.sweep(t) for t in out.tradeoffs]})

    def step(self) -> dict | None:
        if not self.calls and not self.swept:
            return None
        bits = []
        if self.calls:
            bits.append(f"{len(self.calls)} price{'s' if len(self.calls) != 1 else ''} converted by the writer")
        if self.swept:
            bits.append(f"{self.swept} more caught in the final check")
        live = fx.status()
        rate = f"European Central Bank rate of {live['date']}" if live["live"] else "a typical rate"
        return {"type": "step", "id": "write-fx", "label": "Converting prices in the write-up", "status": "done",
                "detail": f"{', '.join(bits)}, to {self.to} at {rate}.", "tool": "convertCurrency",
                "calls": self.calls[:10]}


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
              deadline: float, max_tokens: int = 700, notes: str = "", max_tools: int = 10):
    """Yields write events, then ("final", WriterOut | None)."""
    t0 = time.perf_counter()
    yield {"type": "step", "id": "write", "label": "Writing why each stop fits you", "status": "running",
           "detail": "", "tool": "generateFinalPlan"}
    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": context(prefs, plan, weather, request, notes)}]
    stream = TagStream()
    money = CurrencyTool(prefs.currency, max_tools)
    late = False
    wrote = False
    try:
        async for piece in llm.stream_text(messages, max_tokens=max_tokens, temperature=0.5, label="write"):
            for field, sid, delta in stream.feed(money.feed(piece)):
                wrote = True
                yield {"type": "write", "field": field, "id": sid, "delta": delta}
            if time.perf_counter() > deadline:
                late = True
                break
        for field, sid, delta in [*stream.feed(money.flush()), *stream.flush()]:
            yield {"type": "write", "field": field, "id": sid, "delta": delta}
    except LLMError as exc:
        yield {"type": "step", "id": "write", "label": "Writing why each stop fits you", "status": "fallback",
               "detail": f"{exc} Keeping the planner's own words.", "tool": "generateFinalPlan",
               "ms": int((time.perf_counter() - t0) * 1000)}
        kept = restore(plan) if wrote else None
        yield ("final", money.sweep_out(kept) if kept else None)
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
    if out is not None:
        out = money.sweep_out(out)
    fx_step = money.step()
    if fx_step:
        yield fx_step
    yield ("final", out)
