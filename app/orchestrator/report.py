"""The context report: everything the context builder did, laid out for the planner agent before it plans.

The planner reads what the user asked for (the parsed entities), every context step with what it returned,
and a list of what is still missing. Its prompt asks it to name a missing entity and the step that missed it
before it calls a tool, so each extra call has a reason.
"""

from app.contracts import Candidate, Preferences
from app.tools.planning import covers

# a must-have the user named, and how to tell whether a place covers it: (interest, categories or None)
MUST_CHECK = {
    "a temple": ("spiritual", {"worship"}), "an aarti": ("spiritual", {"ghat", "worship"}),
    "the ghats": ("spiritual", {"ghat"}), "the beach": ("beach", {"beach"}), "a movie": ("movies", {"cinema"}),
    "live music": ("music", None), "a comedy show": ("comedy", None), "a stage show": ("theatre", {"theatre"}),
    "a museum": ("art", {"museum"}), "a fort": ("history", None), "street food": ("food", None),
    "seafood": ("food", None), "tea": ("food", {"cafe"}), "a trek": ("adventure", {"adventure", "peak"}),
    "the sunrise": ("views", {"viewpoint", "peak", "beach", "ghat", "park", "lake"}),
    "the sunset": ("views", {"viewpoint", "peak", "beach", "ghat", "park", "lake"}),
}


def _has(cands: list[Candidate], interest: str, cats: set[str] | None) -> int:
    if cats:
        return sum(1 for c in cands if c.category in cats)
    return sum(1 for c in cands if covers(c, interest))


def gaps(prefs: Preferences, candidates: list[Candidate]) -> list[str]:
    """What the user asked for that no place in the list covers yet, worded for the planner."""
    out = []
    for must in prefs.must_include:
        interest, cats = MUST_CHECK.get(must, ("", None))
        if interest and not _has(candidates, interest, cats):
            out.append(f"must-have \"{must}\" (interest {interest}): no matching place found")
    for interest in prefs.interests:
        if interest in ("food", "kids") or interest in prefs.inferred:
            continue
        if not _has(candidates, interest, None) and not any(interest in g for g in out):
            out.append(f"interest \"{interest}\": no matching place found")
    return out


def build(prefs: Preferences, steps: list[tuple[str, str]], candidates: list[Candidate], place_persona: str) -> str:
    """The text block the planner reads under its context. steps: (tool, what it returned)."""
    asked = {"interests": prefs.interests, "must_include": prefs.must_include, "sun_event": prefs.sun_event or None,
             "day": prefs.day_label, "start": prefs.start_time, "end_by": prefs.end_by or None, "hours": prefs.hours,
             "mood": prefs.mood, "occasion": prefs.occasion, "people": prefs.people, "kids": prefs.kids}
    kinds: dict[str, int] = {}
    for c in candidates:
        kinds[c.category] = kinds.get(c.category, 0) + 1
    lines = ["Context report",
             "What the user asked for (parseUserPreferences): "
             + "; ".join(f"{k}={v}" for k, v in asked.items() if v not in (None, [], "", 0))]
    lines += [f"- {tool}: {what}" for tool, what in steps]
    lines.append("- Places by kind: " + (", ".join(f"{k} {n}" for k, n in sorted(kinds.items(), key=lambda x: -x[1]))
                                         or "none"))
    if place_persona:
        lines.append(f"- getPlaceSummary: {place_persona}")
    missing = gaps(prefs, candidates)
    lines.append("Missing: " + ("; ".join(missing) if missing else "nothing; every interest and must-have has a place."))
    return "\n".join(lines)
