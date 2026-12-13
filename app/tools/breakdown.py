"""Where the money goes: the trip's spend split into categories built from this plan, each with a short note,
and what is left of the budget. The page draws it as lines and a bar chart."""

from __future__ import annotations

from app.contracts.models import BudgetLine, Plan

# stop category -> (family label, what the note calls one)
_FAMILY = {
    "museum": "Sights and tickets", "gallery": "Sights and tickets", "heritage": "Sights and tickets",
    "worship": "Sights and tickets", "attraction": "Sights and tickets", "viewpoint": "Sights and tickets",
    "zoo": "Sights and tickets", "aquarium": "Sights and tickets",
    "park": "Nature and outdoors", "lake": "Nature and outdoors", "beach": "Nature and outdoors",
    "garden": "Nature and outdoors", "peak": "Nature and outdoors",
    "adventure": "Adventure", "trek": "Adventure",
    "market": "Markets and shopping", "shop": "Markets and shopping", "bookshop": "Markets and shopping",
    "mall": "Markets and shopping",
    "pub": "Nightlife", "bar": "Nightlife", "club": "Nightlife",
    "event": "Events and shows", "cinema": "Events and shows", "theatre": "Events and shows",
}
_WAY = {"flight": "Return flights", "train": "Return train tickets", "bus": "Return bus tickets", "car": "The drive there and back"}


def _family(kind: str, category: str) -> str:
    if kind == "food":
        return "Food and drinks"
    return _FAMILY.get(category, "Things to do")


def _money(v: float, currency: str) -> str:
    from app.tools.preferences import fmt_money
    return fmt_money(v, currency)


def build(plan: Plan, budget: float, people: int = 1, ideas: list[str] | None = None, days: int = 1,
          currency: str = "INR") -> list[BudgetLine]:
    """Every category the plan spends on, largest first, then what is left. Categories come from the plan
    itself, so a beach trip shows beaches and a trek trip shows adventure."""
    who = f" for {people}" if people > 1 else ""
    lines: dict[str, list] = {}   # label -> [amount, note]

    def add(label: str, amount: float, note: str) -> None:
        if amount > 0:
            row = lines.setdefault(label, [0.0, note])
            row[0] += amount

    if plan.journey:
        j = plan.journey
        add("Getting there", j.round_trip_total, f"{_WAY.get(j.mode, 'Travel there and back')}{who}")
    if plan.trip:
        add("Getting there", plan.trip.travel_cost or 0, "The drive there and back")
        add("Stay", plan.trip.stay_cost or 0, f"{plan.trip.nights} night{'s' if plan.trip.nights != 1 else ''} away")
    if plan.stay:
        add("Stay", plan.stay.total, f"{plan.stay.nights} night{'s' if plan.stay.nights != 1 else ''}"
            + (f" at {plan.stay.name}" if plan.stay.name and not plan.stay.name.startswith("A ")
               else f", {plan.stay.name[2:]}" if plan.stay.name else ""))
    add("Day-to-day basics", plan.essentials,
        "Breakfast, water and local rides" + (", plus a local SIM" if plan.abroad else ""))

    all_days = [plan] + list(plan.extra_days)
    counts: dict[str, list[str]] = {}
    rides = 0.0
    for d in all_days:
        for s in d.stops:
            rides += s.travel_cost or 0
            fam = _family(s.kind, s.category)
            add(fam, (s.cost or 0) * max(1, people), "")
            if s.cost and s.title:
                counts.setdefault(fam, []).append(s.title)
    add("Rides between stops", rides, "Autos and cabs from one stop to the next")
    for fam, names in counts.items():
        if fam in lines:
            shown = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
            lines[fam][1] = f"{len(names)} paid stop{'s' if len(names) != 1 else ''}: {shown}"
    later = sum(w.cost for w in plan.weeks[1:])
    add("Weeks 2 onward", later, "Things to do in the later weeks, from the week outlines")

    out = [BudgetLine(label=k, amount=round(v[0]), note=v[1]) for k, v in lines.items()]
    out.sort(key=lambda r: -r.amount)
    spent = sum(r.amount for r in out)
    if budget and budget > 0:
        left = round(budget - spent)
        if left > 0:
            # what's left is theirs to spend: say how much a day and what it could go on
            per_day = left / max(1, days)
            tried = ", ".join((ideas or [])[:3])
            note = (f"About {_money(per_day, currency)} a day to explore: "
                    + (f"try {tried}, " if tried else "try a paid activity, ")
                    + "shop at the local markets, or treat yourself to a better dinner.") if days > 1 else (
                    f"Room to try {tried} or pick up something to take home." if tried
                    else "Room for a treat, shopping or something you find on the way.")
            out.append(BudgetLine(label="Free to explore and shop", amount=left, note=note, kind="left"))
        elif left < 0:
            out.append(BudgetLine(label="Over budget", amount=-left, note="What this plan costs beyond your budget",
                                  kind="over"))
    return out
