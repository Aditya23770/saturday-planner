"""Opening hours from OpenStreetMap, for the common forms only.

The full opening_hours grammar is large. Most tags on the map use a small part of it, so this reads
that part and calls anything else unknown. Unknown hours never block a place: they only stop us from
promising it is open.
"""

import re

DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
_TIME = re.compile(r"^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})\+?$")
_DAYSEL = re.compile(r"^(Mo|Tu|We|Th|Fr|Sa|Su)(?:-(Mo|Tu|We|Th|Fr|Sa|Su))?$")

Week = dict[int, list[tuple[int, int]]]


def _days(sel: str) -> list[int] | None:
    out: list[int] = []
    for part in sel.split(","):
        m = _DAYSEL.match(part.strip())
        if not m:
            return None
        a = DAYS.index(m.group(1))
        b = DAYS.index(m.group(2)) if m.group(2) else a
        out += list(range(a, b + 1)) if a <= b else list(range(a, 7)) + list(range(0, b + 1))
    return out


def _times(sel: str) -> list[tuple[int, int]] | None:
    if sel.lower() in ("off", "closed"):
        return []
    out = []
    for part in sel.split(","):
        m = _TIME.match(part.strip())
        if not m:
            return None
        h1, m1, h2, m2 = map(int, m.groups())
        start, end = h1 * 60 + m1, h2 * 60 + m2
        if end <= start:  # runs past midnight
            end += 24 * 60
        out.append((start, end))
    return out


def parse(spec: str) -> Week | None:
    """Weekday (0 = Monday) to open intervals in minutes. None when the form is not understood."""
    spec = (spec or "").strip()
    if not spec:
        return None
    if spec == "24/7":
        return {d: [(0, 24 * 60)] for d in range(7)}
    week: Week = {}
    for rule in [r.strip() for r in spec.split(";") if r.strip()]:
        if rule.split(" ")[0].split(",")[0] in ("PH", "SH"):  # holiday rules: not about an ordinary Saturday
            continue
        head, _, rest = rule.partition(" ")
        days = _days(head)
        if days is None:            # no weekday part: the times apply to every day
            days, rest = list(range(7)), rule
        times = _times(rest.strip()) if rest.strip() else [(0, 24 * 60)]
        if times is None:
            return None
        for d in days:              # a later rule replaces an earlier one for the days it names
            week[d] = times
    return week or None


def open_at(spec: str, weekday: int, start: int, end: int, slack: int = 10) -> bool | None:
    """True if open for the whole visit, False if not, None if the hours are unknown."""
    week = parse(spec)
    if week is None:
        return None
    spans = list(week.get(weekday, []))  # days a spec leaves out are closed, as OSM defines it
    spans += [(s - 1440, e - 1440) for s, e in week.get((weekday - 1) % 7, []) if e > 1440]  # yesterday's late hours
    return any(s <= start and end <= e + slack for s, e in spans)


def open_minutes(spec: str, weekday: int, start: int, end: int) -> int | None:
    """How many minutes between start and end the place is open; None if the hours are unknown."""
    week = parse(spec)
    if week is None:
        return None
    spans = list(week.get(weekday, []))
    spans += [(s - 1440, e - 1440) for s, e in week.get((weekday - 1) % 7, []) if e > 1440]
    return sum(max(0, min(end, e) - max(start, s)) for s, e in spans)


def day_text(spec: str, weekday: int) -> str:
    """'open 10:00-22:00' or 'closed that day' for the place table; empty when unknown."""
    week = parse(spec)
    if week is None:
        return ""
    spans = week.get(weekday, [])
    if not spans:
        return "closed that day"
    return "open " + ", ".join(f"{s // 60:02d}:{s % 60:02d}-{(e % 1440) // 60:02d}:{e % 60:02d}" for s, e in spans)


def closes(spec: str, weekday: int, at: int) -> str:
    """Closing time of the interval that covers a moment, like '22:00'."""
    week = parse(spec)
    if not week:
        return ""
    for s, e in week.get(weekday, []):
        if s <= at < e:
            return "" if e - s >= 24 * 60 else f"{(e % 1440) // 60:02d}:{e % 60:02d}"
    return ""
