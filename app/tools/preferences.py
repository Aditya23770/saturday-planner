"""Tool 1: understand the request.

Rules read the obvious things (numbers, hours, known cities, diet words) for free and instantly. The model
reads the rest of free text (mood, nuance) and proposes web searches. Structured fields always win, then
the model, then the rules. Missing essentials become clarifying questions; missing extras become stated
assumptions the user can see and change.
"""

import json
import re
from datetime import date, timedelta

from app import prompts
from app.contracts import PlanRequest, Preferences, Question, Route, RouterOut
from app.core.config import env_float, env_int
from app.core.llm import LLMClient, LLMError
from app.tools.geo import COUNTRY_HUBS, KNOWN_CITIES, TRAVEL_HUBS, canonical_city, country_hub, country_of

DEFAULT_BUDGET = {"INR": 2000.0, "USD": 80.0, "EUR": 70.0, "GBP": 60.0}
# A starting guess for a trip away, per person per day, all in (getting there, the nights, the days), from an
# Indian traveller's view; the web's fares, room prices and daily costs replace it once research comes back.
TRIP_PER_PERSON_DAY_INR = {"domestic": 6000.0, "abroad": 14000.0}
BUDGET_UNSURE = "Not sure, you pick"
UNSURE_BUDGET_RE = re.compile(
    r"\b(no|not any)\s+(fixed\s+|set\s+|particular\s+)?(idea|clue)\b.{0,40}\b(budget|spend)"
    r"|\b(not sure|don'?t know|do not know|unsure|no fixed|no set)\b.{0,40}\b(budget|how much|spend)"
    r"|\bbudget\b.{0,30}\b(not sure|don'?t know|no idea|you decide|you pick|up to you)\b"
    r"|\b(no|without(\s+a|\s+any)?|(don'?t|do not|doesn'?t|does not)\s+have\s+(a|any)|haven'?t\s+(got\s+)?(a|any))\s+"
    r"(fixed\s+|set\s+|particular\s+|specific\s+|real\s+|strict\s+)?budget\b(?!\s+(hotel|stay|option|trip|friendly))"
    r"|\bbudget\b.{0,20}\b(is\s+)?(flexible|open|no\s+(issue|problem|bar|limit|constraint)"
    r"|not\s+(an?\s+)?(issue|problem|concern|constraint))\b"
    r"|\b(money|cost|price)\s+(is\s+)?(no|not\s+an?)\s+(issue|problem|object|concern|constraint)\b"
    r"|\bany\s+budget\b|\bwhatever\s+it\s+costs\b", re.I)


def unsure_of_budget(text: str) -> bool:
    """They said they don't know what to spend (no idea about the budget, budget up to you)."""
    return bool(UNSURE_BUDGET_RE.search(text or ""))


def default_budget(prefs) -> float:
    """A typical budget when they gave none: a trip away from its distance and the number going, a day out
    from the usual spend per person in the city's currency."""
    people = max(1, prefs.people)
    if prefs.plan_type == "trip_away":
        abroad = bool(prefs.country) or (prefs.city and KNOWN_CITIES.get(prefs.city, {}).get("currency", "INR") != "INR")
        per = TRIP_PER_PERSON_DAY_INR["abroad" if abroad else "domestic"]
        if prefs.currency != "INR":
            per = DEFAULT_BUDGET.get(prefs.currency, 80.0) * (2.5 if abroad else 1.5)
        return round(per * people * max(1, prefs.days), -3 if prefs.currency == "INR" else -1)
    long_stay = prefs.days >= 2 and prefs.trip == "city"
    return DEFAULT_BUDGET.get(prefs.currency, 2000.0) * people * (prefs.days if long_stay else 1)
DEFAULT_HOURS = env_float("DEFAULT_HOURS", 4.0)

# Words that mean each interest in a message. A word ending in "$" must end there ("tea$" is not "team").
# The interest names are the vocabulary in app/contracts (INTERESTS); places.py maps each one to map searches.
INTEREST_WORDS = {
    "food": ["food", "eat", "dinner", "lunch", "brunch", "breakfast", "cafe", "café", "coffee", "snack", "dessert",
             "chaat", "seafood", "street food", "biryani", "thali", "tea$", "chai$", "bakery"],
    "music": ["music", "gig", "concert", "jazz", "live band", "open mic", "singing", "dj$", "karaoke", "qawwali"],
    "walks": ["walk", "stroll", "park$", "parks$", "nature", "lake", "garden", "outdoors", "green", "trek", "hike",
              "trail", "picnic"],
    "views": ["sunrise", "sunset", "viewpoint", "view point", "hilltop", "scenic", "skyline", "golden hour",
              "lookout", "great view"],
    "beach": ["beach", "seaside", "sea face", "seafront", "sea shore", "coast", "promenade", "by the sea"],
    "spiritual": ["temple", "mandir", "ghat", "aarti", "spiritual", "pilgrim", "shrine", "church", "mosque",
                  "masjid", "dargah", "gurudwara", "gurdwara", "monastery", "meditat", "pray"],
    "art": ["art$", "arts$", "museum", "gallery", "exhibition", "painting", "photography"],
    "books": ["book", "library", "reading", "bookstore"],
    "movies": ["movie", "film", "cinema", "multiplex", "imax", "screening"],
    "games": ["board game", "games", "gaming", "arcade", "bowling", "escape room"],
    "comedy": ["comedy", "stand-up", "standup", "improv"],
    "history": ["history", "heritage", "fort$", "forts$", "palace", "monument", "ruins", "stepwell", "old city"],
    "shopping": ["shopping", "market", "flea", "thrift", "bazaar"],
    "theatre": ["theatre", "theater", "stage play", "a play$", "drama", "musical", "natak"],
    "nightlife": ["pub$", "pubs$", "bar$", "bars$", "nightlife", "night out", "drinks", "brewery", "club$", "clubbing"],
    "wellness": ["spa$", "massage", "yoga", "wellness", "sauna"],
    "adventure": ["adventure", "trek", "scuba", "diving", "snorkel", "rafting", "paraglid", "zip line", "zipline",
                  "climbing", "bungee", "kayak", "surfing", "water sport", "skiing", "safari", "atv"],
}
# phrases that name one concrete thing to put in the plan; the planner must cover each with a stop
MUST_PHRASES = [
    (r"\b(movie|film|cinema|imax)\b", "a movie"), (r"\baarti\b", "an aarti"), (r"\bghats?\b", "the ghats"),
    (r"\b(temple|mandir)s?\b", "a temple"), (r"\bbeach(es)?\b", "the beach"), (r"\bsunrise\b", "the sunrise"),
    (r"\bsunset\b", "the sunset"), (r"\b(live music|live band|gig|concert)\b", "live music"),
    (r"\b(stand-?up|comedy)\b", "a comedy show"), (r"\bseafood\b", "seafood"), (r"\b(tea|chai)\b", "tea"),
    (r"\b(play|drama|theatre|theater)\b(?! ?(area|ground|zone))", "a stage show"), (r"\bmuseum\b", "a museum"),
    (r"\bfort\b", "a fort"), (r"\b(street food|food walk)\b", "street food"), (r"\b(trek|hike)\b", "a trek"),
]
LOW_ENERGY = ["tired", "exhausted", "lazy", "chill", "relax", "low energy", "sleepy", "drained", "slow"]
HIGH_ENERGY = ["energetic", "adventurous", "active", "pumped", "excited", "lively", "party"]
CROWD_WORDS = ["crowd", "quiet", "calm", "peaceful", "not busy", "less busy", "no rush"]
INDOOR_WORDS = ["indoor", "inside", "air con", "ac place", "stay dry"]
STEP_FREE_WORDS = ["wheelchair", "step-free", "step free", "no stairs", "elderly", "walker", "can't climb", "cannot climb"]


def _has(text: str, words: list[str]) -> bool:
    return any(re.search(r"(?<![a-z])" + (re.escape(w[:-1]) + r"(?![a-z])" if w.endswith("$") else re.escape(w)), text)
               for w in words)


def find_interests(low: str) -> list[str]:
    """Interests the text names. "Movie theatre" is a cinema, not a stage play, and "play area" is for kids."""
    found = [k for k, words in INTEREST_WORDS.items() if _has(low, words)]
    if "movies" in found and "theatre" in found and not re.search(r"\b(stage|drama|musical|natak|a play)\b", low):
        found.remove("theatre")
    return found


def find_musts(low: str) -> list[str]:
    musts = [label for pattern, label in MUST_PHRASES if re.search(pattern, low)]
    if "a movie" in musts and "a stage show" in musts and not re.search(r"\b(stage|drama|musical|a play)\b", low):
        musts.remove("a stage show")
    return list(dict.fromkeys(musts))[:4]


_NOT_PLACES = {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "today", "tomorrow",
               "morning", "evening", "afternoon", "night", "noon", "next", "this", "my", "our", "the", "home", "work",
               "office", "january", "february", "march", "april", "may", "june", "july", "august", "september",
               "october", "november", "december"}


_MODE = [("flight", r"\b(by (?:air|flight|plane)|fly(?:ing)?|take a flight)\b"),
         ("train", r"\b(by (?:the )?train|take the train|going by train|by rail)\b"),
         ("bus", r"\b(by (?:the )?bus|take the bus|going by bus)\b"),
         ("car", r"\b(by car|by road|drive|driving|road trip)\b")]


def find_mode(text: str) -> str:
    """How they want to get there, when they said: flight, train, bus or car."""
    low = (text or "").lower()
    for mode, pattern in _MODE:
        if re.search(pattern, low):
            return mode
    return ""


def find_origin(text: str, city: str = "") -> str:
    """The home city of a trip away: "a week in Bali from Delhi", "flying out of Mumbai", "I live in Pune"."""
    for pattern in (r"\b(?:from|out of|leaving|starting from|travell?ing from|based in|i live in|i'm in|i am in)\s+"
                    r"([A-Z][A-Za-z]+(?:\s[A-Z][A-Za-z]+){0,2})",):
        for m in re.finditer(pattern, text, re.I):
            name = m.group(1).strip()
            words = name.split()
            words = words[:1] + [w for w in words[1:2] if w[0].isupper()] + (
                [w for w in words[2:3] if w[0].isupper()] if len(words) > 2 and words[1][0].isupper() else [])
            while words and words[-1].lower() in _NOT_PLACES:
                words.pop()
            if not words or words[0].lower() in _NOT_PLACES:
                continue
            found = canonical_city(" ".join(words))
            if not words[0][0].isupper() and found not in KNOWN_CITIES:
                continue   # "away from crowds" is not a city; "from delhi" is
            if found.lower() != (city or "").lower():
                return found[:60]
    return ""


def find_sun_event(low: str) -> str:
    rise, fall = re.search(r"\bsunrise|first light|dawn\b", low), re.search(r"\bsunset|golden hour|dusk\b", low)
    return "sunrise" if rise and not fall else "sunset" if fall and not rise else ""


def parse_hours(text: str) -> float | None:
    text = text.lower()
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:-|to)?\s*(?:\d+\s*)?(hours?|hrs?|h)\b", text)
    if m:
        return float(m.group(1))
    m = re.search(r"(\d+)\s*(?:minutes|mins)\b", text)
    if m:
        return round(int(m.group(1)) / 60, 2)
    if "half day" in text or "half-day" in text:
        return 5.0
    if "full day" in text or "whole day" in text or "all day" in text:
        return 9.0
    if "couple of hours" in text or "few hours" in text:
        return 3.0
    return None


_ROUTE_RE = re.compile(r"\b(?:then|followed by|and on to|on to|after that)\s+([A-Z][^.;!?\n]{1,80})")
_NOT_A_CITY = re.compile(r"^(?:we|i|my|our|the|a|an|budget|with|for|from|back|home|fly|flying|return)\b", re.I)


def parse_route(text: str) -> list[str]:
    """The other cities of a trip that moves on ("starting in Paris, then Amsterdam and Prague"), in order."""
    out: list[str] = []
    for m in _ROUTE_RE.finditer(text or ""):
        part = re.split(r"\b(?:budget|with|for|from|we|i|our|my)\b", m.group(1))[0]
        for name in re.split(r",|\band\b|\bthen\b|&|->", part):
            name = name.strip(" .")
            if (name and name[0].isupper() and len(name.split()) <= 3 and not _NOT_A_CITY.match(name)
                    and name.lower() not in (o.lower() for o in out)):
                out.append(name)
    return out[:4]


def parse_start(text: str) -> str | None:
    text = text.lower()
    # "from 20 Feb" or "from 1st March" is a date, not a start time
    m = re.search(r"\b(?:from|after|at|by|starting)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?"
                  r"(?!\d|\s*(?:st|nd|rd|th)?\s*(?:of\s+)?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b"
                  r"|\s*(?:st|nd|rd|th)\b|\s*[/.-]\s*\d)", text)
    if m:
        hour, minute, half = int(m.group(1)), int(m.group(2) or 0), m.group(3)
        if half == "pm" and hour < 12:
            hour += 12
        if not half and hour < 8:  # "after 5" on a Saturday plan means the evening
            hour += 12
        if 0 <= hour < 24:
            return f"{hour:02d}:{minute:02d}"
    for word, start in (("morning", "09:00"), ("afternoon", "14:00"), ("evening", "17:00"), ("night", "19:00")):
        if word in text:
            return start
    return None


def _clock(hour: str, minute: str | None, half: str | None) -> int | None:
    h, m = int(hour), int(minute or 0)
    if half == "pm" and h < 12:
        h += 12
    if half == "am" and h == 12:
        h = 0
    return h * 60 + m if 0 <= h < 24 and 0 <= m < 60 else None


_T = r"(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?"


def parse_window(text: str) -> tuple[str, str] | None:
    """A time range: "6 am to 9 am", "6-9 pm", "10 to 4pm", "14:00 till 18:30". Returns ("HH:MM", "HH:MM")."""
    low = text.lower()
    m = re.search(r"\b" + _T + r"\s*(?:-|–|to|till|until)\s*" + _T + r"(?!\s*(?:hours?|hrs?|h\b|days?|people|km))", low)
    if not m:
        return None
    h1, m1, a1, h2, m2, a2 = m.groups()
    if not (a1 or a2 or m1 or m2):   # "2 to 3" alone is a count, not a time
        return None
    end = _clock(h2, m2, a2)
    start = _clock(h1, m1, a1 or a2)
    if start is not None and end is not None and not a1 and a2 and start >= end:
        start = _clock(h1, m1, "am")     # "10 to 4pm" starts in the morning
    if start is None or end is None or end <= start:
        return None
    return f"{start // 60:02d}:{start % 60:02d}", f"{end // 60:02d}:{end % 60:02d}"


def parse_until(text: str) -> str | None:
    """An end time on its own: "till 6pm", "until 18:00", "back by 7 pm", "done before 9"."""
    low = re.sub(r"\bnoon\b", "12 pm", re.sub(r"\bmidday\b", "12 pm", text.lower()))
    m = re.search(r"\b(?:till|until|untill|before|back by|home by|done by|free till|free until)\s+" + _T, low)
    if not m:
        return None
    h, mi, half = m.groups()
    if not half and int(h) < 9:
        half = "pm"          # "till 6" on an outing means the evening
    end = _clock(h, mi, half)
    return f"{end // 60:02d}:{end % 60:02d}" if end else None


def bare_budget(text: str) -> float | None:
    """A lone amount with no currency or word around it ("Bangalore Saturday 3000"), read as the budget.
    Only when exactly one number of 100 or more stands alone, so times, counts, years and distances stay out."""
    low = text.lower().replace(",", "")
    found = []
    for m in re.finditer(r"(?<![\d.:₹$€£])\b(\d{3,7})(k?)\b(?![\d.:])", low):
        after, before = low[m.end():m.end() + 14], low[max(0, m.start() - 12):m.start()]
        if re.match(r"\s*(?:am|pm|hours?|hrs?|h\b|mins?|minutes|days?|nights?|people|pax|km|kms|m\b|metres|meters|"
                    r"years?|yrs?|st\b|nd\b|rd\b|th\b|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", after):
            continue
        if re.search(r"(?:from|at|till|until|by|after|before|in|of)\s*$", before):
            continue
        n = int(m.group(1)) * (1000 if m.group(2) else 1)
        if 1900 <= n <= 2100 and not m.group(2) and re.search(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", low):
            continue      # "20 Dec 2026" is a date
        found.append(n)
    return float(found[0]) if len(found) == 1 and found[0] >= 100 else None


def parse_budget(text: str) -> tuple[float | None, str | None]:
    low = text.lower().replace(",", "")
    patterns = [
        (r"(?:₹|\brs\.?|\binr)\s*(\d+(?:\.\d+)?)(k?)", "INR"),
        (r"(\d+(?:\.\d+)?)(k?)\s*(?:₹|rs\b|rupees|inr)", "INR"),
        (r"\$\s*(\d+(?:\.\d+)?)(k?)", "USD"),
        (r"(\d+(?:\.\d+)?)(k?)\s*(?:usd|dollars?|bucks)\b", "USD"),
        (r"€\s*(\d+(?:\.\d+)?)(k?)", "EUR"),
        (r"(\d+(?:\.\d+)?)(k?)\s*(?:euros?|eur)\b", "EUR"),
        (r"£\s*(\d+(?:\.\d+)?)(k?)", "GBP"),
        (r"(\d+(?:\.\d+)?)(k?)\s*(?:pounds?|quid|gbp)\b", "GBP"),
        (r"\b(\d{3,7}(?:\.\d+)?)(k?)\s+(?:total\s+)?budget\b", None),
        # "budget 3000", but not "5000 budget, 10 hours" read as a budget of 10
        (r"budget(?:\s+of|\s+is|:)?\s*(?:around|about|~)?\s*(\d+(?:\.\d+)?)(k?)(?![\d.])(?!\s*(?:hours?|hrs?|h\b|days?|nights?|people|pax|of us))", None),
    ]
    lakh = re.search(r"(\d+(?:\.\d+)?)\s*(?:lakhs?|lacs?|l\b)", low)
    if lakh:   # "2 lakh" is ₹2,00,000, the usual way to say a trip budget in India
        return float(lakh.group(1)) * 100_000, "INR"
    for pattern, currency in patterns:
        m = re.search(pattern, low)
        if m:
            value = float(m.group(1)) * (1000 if m.group(2) else 1)
            return value, currency
    return None, None


_COUNT = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
          "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "couple of": 2, "few": 3}
MAX_DAYS = max(1, min(15, env_int("MAX_TRIP_DAYS", 15)))   # planned day by day up to here
MAX_WEEKLY_DAYS = 30   # 16 to 30 days are planned week by week; longer asks get the first 30


def parse_days(text: str, cap: bool = True) -> int | None:
    """How many days a longer stay runs: "5 days", "a week", "two weeks", "fortnight", "4 nights", "a month".
    Capped at MAX_DAYS unless cap is False."""
    limit = MAX_DAYS if cap else 365
    low = text.lower()
    num = r"(\d{1,2}|a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|couple of|few)"
    if re.search(r"\bfortnight\b", low):
        return min(limit, 14)
    m = re.search(num + r"[\s-]*months?\b", low)
    if m:
        n = _COUNT.get(m.group(1)) or int(m.group(1))
        return max(2, min(limit, 30 * n))
    m = re.search(num + r"[\s-]*weeks?\b", low)
    if m:
        n = _COUNT.get(m.group(1)) or int(m.group(1))
        return max(2, min(limit, 7 * n))
    m = re.search(num + r"[\s-]*(days?|nights?)\b", low)
    if m:
        n = _COUNT.get(m.group(1)) or int(m.group(1))
        n = n + 1 if m.group(2).startswith("night") else n
        return max(1, min(limit, n)) if n >= 2 else None
    return None


DEST_TO_RE = re.compile(r"\b(?:trip|travel|holiday|vacation|fly|flight|getaway|visit|going|go)\s+to\s+([a-z]+(?:\s[a-z]+)?)")
DEST_RE = re.compile(r"\b([a-z]+)\s+(?:trip|holiday|vacation|getaway|itinerary)\b")
NOT_A_PLACE = {"day", "days", "week", "weeks", "weekend", "night", "nights", "long", "short", "quick", "road", "solo",
               "family", "budget", "cheap", "business", "work", "school", "college", "next", "this", "the", "a", "my",
               "plan", "planning", "honeymoon", "girls", "boys", "friends"}
LEAVING_RE = re.compile(r"\b(?:from|out of|leaving|travell?ing from|starting from)\s+[a-z]+(?:\s[a-z]+)?")


def trip_destination(text: str) -> str | None:
    """Where a trip goes, read from the words: a country, a place we know, or a "trip to X"."""
    low = LEAVING_RE.sub(" ", text.lower())
    for country in sorted(COUNTRY_HUBS, key=len, reverse=True):
        if re.search(r"\b" + re.escape(country) + r"\b", low):
            return country.title() if len(country) > 3 else country.upper()
    for name, info in TRAVEL_HUBS.items():
        for alias in info["aliases"]:
            if len(alias) > 3 and re.search(r"\b" + re.escape(alias) + r"\b", low):
                return name
    for rx in (DEST_TO_RE, DEST_RE):   # "trip to goa" first; "a goa trip" only when no "to" is there
        for m in rx.finditer(low):
            words = m.group(1).split()
            while words and words[-1] in TRIP_WORDS | NOT_A_PLACE | {"for", "in", "from", "of", "with", "on", "under"}:
                words.pop()
            if words and words[0] not in TRIP_WORDS and words[0] not in NOT_A_PLACE:
                return canonical_city(" ".join(words))
    return None


def parse_city(text: str) -> str | None:
    low = text.lower()
    if re.search(r"\b(trip|travel|holiday|vacation|fly|flight|getaway|itinerary)\b", low):
        dest = trip_destination(text)
        if dest:
            return dest
        # no destination named ("day trip from Bangalore"): the home city is the base the trip is planned from
    for name in KNOWN_CITIES:
        for alias in KNOWN_CITIES[name]["aliases"]:
            if re.search(r"\b" + re.escape(alias) + r"\b", low):
                return name
    m = re.search(r"\b(?:in|around|near|at)\s+([A-Z][a-zA-Z]+(?:\s[A-Z][a-zA-Z]+)?)", text)
    return m.group(1) if m else None


WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


FULL_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september",
               "october", "november", "december"]
MONTH_ONLY_RE = re.compile(r"\b(?:in|during|for|early|mid|late|this|next|around|by)\s+(?:the\s+)?("
                           + "|".join(FULL_MONTHS + [m for m in MONTHS if m != "may"]) + r")\b")


def month_only(low: str, today: date) -> date | None:
    """"in feb" or "during March" with no day: the first Saturday of that month, this year or next."""
    m = MONTH_ONLY_RE.search(low)
    if not m:
        return None
    month = MONTHS.index(m.group(1)[:3]) + 1
    year = today.year if month >= today.month else today.year + 1
    first = date(year, month, 1)
    sat = first + timedelta(days=(5 - first.weekday()) % 7)
    if sat < today:   # this month, already under way: the coming Saturday
        sat = today + timedelta(days=(5 - today.weekday()) % 7)
    return sat


HOLIDAYS = [   # checked in this order, so "new year's eve" wins over "new year"
    (r"\bnew\s*year'?s?\s*eve\b|\bnye\b", "New Year's Eve", 12, 31),
    (r"\bchristmas\s*eve\b|\bxmas\s*eve\b", "Christmas Eve", 12, 24),
    (r"\bchristmas\b|\bxmas\b", "Christmas", 12, 25),
    (r"\bnew\s*year'?s?(\s*day)?\b", "New Year's Day", 1, 1),
    (r"\brepublic\s*day\b", "Republic Day", 1, 26),
    (r"\bvalentine'?s?(\s*day)?\b", "Valentine's Day", 2, 14),
    (r"\bindependence\s*day\b", "Independence Day", 8, 15),
    (r"\bgandhi\s*jayanti\b", "Gandhi Jayanti", 10, 2),
    (r"\bhalloween\b", "Halloween", 10, 31),
]


def holiday_of(text: str, today: date) -> tuple[str, date] | None:
    """A holiday named instead of a date ("for New Year's Eve", "over Christmas"): its next date."""
    low = (text or "").lower()
    for rx, name, month, day in HOLIDAYS:
        if re.search(rx, low):
            found = date(today.year, month, day)
            return name, found if found >= today else date(today.year + 1, month, day)
    return None


_MON = r"\b(" + "|".join(sorted(FULL_MONTHS + MONTHS + ["sept"], key=len, reverse=True)) + r")\b"
_D = r"(\d{1,2})(?:st|nd|rd|th)?"
_TO = r"\s*(?:to|till|until|and|through|-|–)\s*"
_N = r"(\d{1,2}|a|an|one|two|three|four|five|six|seven|eight|nine|ten)"


def _on_or_after(day: date, today: date) -> date:
    """A date this year, or next year once it has passed."""
    return day if day >= today else day.replace(year=day.year + 1)


def date_span(text: str, today: date) -> tuple[date, date] | None:
    """An explicit stretch of dates, however far ahead: "16th to 18th January", "between 5 and 8 Feb",
    "Jan 16-18", "30 Dec to 2 Jan", "Dec 30 to Jan 1", "16/1 to 18/1". Returns its first and last day."""
    low = (text or "").lower()
    pats = [
        (_D + r"\s+" + _MON + _TO + _D + r"\s+" + _MON, (1, 2, 3, 4)),   # 30 dec to 2 jan
        (_MON + r"\s+" + _D + _TO + _MON + r"\s+" + _D, (2, 1, 4, 3)),   # dec 30 to jan 1
        (_D + _TO + _D + r"\s+(?:of\s+)?" + _MON, (1, 3, 2, 3)),          # 16th to 18th january
        (_MON + r"\s+" + _D + _TO + _D + r"\b", (2, 1, 3, 1)),           # jan 16-18
        (r"\b(\d{1,2})/(\d{1,2})" + _TO + r"(\d{1,2})/(\d{1,2})\b", None),  # 16/1 to 18/1
    ]
    for rx, order in pats:
        m = re.search(rx, low)
        if not m:
            continue
        try:
            if order is None:
                a = date(today.year, int(m.group(2)), int(m.group(1)))
                b = date(today.year, int(m.group(4)), int(m.group(3)))
            else:
                g = m.groups()
                d1, m1, d2, m2 = (g[i - 1] for i in order)
                a = date(today.year, MONTHS.index(m1[:3]) + 1, int(d1))
                b = date(today.year, MONTHS.index(m2[:3]) + 1, int(d2))
        except ValueError:
            continue
        a = _on_or_after(a, today)
        b = b.replace(year=a.year)
        if b < a:
            b = b.replace(year=a.year + 1)
        if 0 < (b - a).days <= 30:
            return a, b
    return None


def numeric_date(text: str, today: date) -> date | None:
    """31/12, 31/12/2026, 31.12.2026, 31-12-2026. Day first, as written in India; month first only when the
    first number can't be a month (12/31). A dot or dash counts only with a year, so "2-3 days" and "10.30"
    are never dates."""
    low = (text or "").lower()
    m = (re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b(?!\s*(?:days?|hours?|hrs?|km|of|open|support))", low)
         or re.search(r"\b(\d{1,2})[.-](\d{1,2})[.-](\d{4})\b", low))
    if m and m.group(0) == "24/7":
        return None
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    year = int(m.group(3)) if m.group(3) else None
    if year and year < 100:
        year += 2000
    day, month = (a, b) if b <= 12 else (b, a)
    try:
        found = date(year or today.year, month, day)
    except ValueError:
        return None
    return found if year else _on_or_after(found, today)


def relative_date(text: str, today: date) -> date | None:
    """"in 10 days", "after two weeks", "3 days from now", "next month", "in a week"."""
    low = (text or "").lower()
    m = (re.search(r"\b(?:in|after)\s+(?:about\s+)?" + _N + r"\s+(days?|weeks?)\b", low)
         or re.search(r"\b" + _N + r"\s+(days?|weeks?)\s+(?:from now|later|from today)\b", low))
    if m:
        n = _COUNT.get(m.group(1)) or (1 if m.group(1) in ("a", "an") else int(m.group(1)))
        return today + timedelta(days=n * (7 if m.group(2).startswith("week") else 1))
    if re.search(r"\bnext month\b", low):
        first = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
        return first + timedelta(days=(5 - first.weekday()) % 7)
    return None


def month_part(text: str, today: date) -> date | None:
    """A part of a month: "early March", "first week of Feb", "mid Jan", "end of January", "last week of Dec".
    The trip starts on a Saturday in that part, the same way a bare month does."""
    low = (text or "").lower()
    m = re.search(r"\b(early|beginning of|start of|first week of|1st week of|mid|middle of|second week of|2nd week of"
                  r"|third week of|3rd week of|late|end of|last week of|fourth week of|4th week of)\s+(?:the\s+)?"
                  + _MON, low)
    if not m:
        return None
    part, month = m.group(1), MONTHS.index(m.group(2)[:3]) + 1
    year = today.year if month >= today.month else today.year + 1
    start_day = (1 if part in ("early", "beginning of", "start of", "first week of", "1st week of") else
                 8 if part in ("second week of", "2nd week of") else
                 13 if part in ("mid", "middle of") else
                 15 if part in ("third week of", "3rd week of") else 22)
    if part in ("late", "end of", "last week of"):
        nxt = date(year + (month == 12), month % 12 + 1, 1)
        start_day = (nxt - timedelta(days=7)).day   # the last seven days of the month
    first = date(year, month, start_day)
    sat = first + timedelta(days=(5 - first.weekday()) % 7)
    return sat if sat >= today else today + timedelta(days=(5 - today.weekday()) % 7)


def parse_day(text: str, today: date) -> date | None:
    """Reads "today", "tonight", "tomorrow", a weekday, "this weekend" or a date like "20 Dec". None if absent."""
    low = (text or "").lower()
    if not low.strip():
        return None
    m = re.search(r"\b(20\d\d)-(\d\d)-(\d\d)\b", low)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    span = date_span(low, today)
    if span:
        return span[0]
    numeric = numeric_date(low, today)
    if numeric:
        return numeric
    m = (re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MON, low)
         or re.search(_MON + r"\s+(\d{1,2})(?:st|nd|rd|th)?\b", low))
    if m:
        a, b = m.group(1), m.group(2)
        day_num, mon = (int(a), b) if a.isdigit() else (int(b), a)
        try:
            found = date(today.year, MONTHS.index(mon[:3]) + 1, day_num)
            return found if found >= today else date(today.year + 1, found.month, found.day)
        except ValueError:
            return None
    holiday = holiday_of(low, today)
    if holiday:
        return holiday[1]
    part = month_part(low, today)
    if part:
        return part
    later = relative_date(low, today)
    if later:
        return later
    month = month_only(low, today)
    if month:
        return month
    if re.search(r"\b(today|tonight|this evening|this afternoon|right now)\b", low):
        return today
    if re.search(r"\bday after tomorrow\b", low):
        return today + timedelta(days=2)
    if re.search(r"\b(tomorrow|tmrw|tmr)\b", low):
        return today + timedelta(days=1)
    for i, name in enumerate(WEEKDAYS):
        if re.search(r"\b" + name + r"\b", low):
            ahead = (i - today.weekday()) % 7
            if ahead == 0 and re.search(r"\bnext\s+" + name, low):
                ahead = 7
            return today + timedelta(days=ahead)
    if "weekend" in low:
        return today + timedelta(days=(5 - today.weekday()) % 7)
    return None


HORIZON_DAYS = 15   # Open-Meteo forecasts about 16 days ahead
DATE_RE = r"(\d{1,2})(?:st|nd|rd|th)?\s*(" + "|".join(MONTHS) + r")?[a-z]*"


def parse_range(text: str, today: date) -> list[date]:
    """Days to compare when the message names a span: "this weekend", "sat or sun", "20 to 24 Dec".
    Returns two to seven days inside the forecast horizon, or [] for a single day or none."""
    low = (text or "").lower()
    days: list[date] = []
    sat = today + timedelta(days=(5 - today.weekday()) % 7)
    if re.search(r"\bnext weekend\b", low):
        nxt = sat if today.weekday() == 6 else sat + timedelta(days=7)   # on a Sunday, next weekend is the coming one
        days = [nxt, nxt + timedelta(days=1)]
    elif re.search(r"\b(this weekend|the weekend|over the weekend|weekend)\b", low):
        days = [d for d in (sat - timedelta(days=1) if today.weekday() == 6 else sat, sat + timedelta(days=1))
                if d >= today] if today.weekday() != 6 else [today]
        if today.weekday() == 6:
            days = [today]
    elif re.search(r"\b(this week|next few days|next 7 days|coming week|any ?day this week|sometime this week)\b", low):
        days = [today + timedelta(days=i) for i in range(7)]
    elif re.search(r"\bnext week\b", low) and not re.search(r"\bnext week(end)?\s+on\b", low):
        monday = today + timedelta(days=7 - today.weekday())
        days = [monday + timedelta(days=i) for i in range(7)]
    else:
        named = [i for i, n in enumerate(WEEKDAYS) if re.search(r"\b" + n + r"\b", low)]
        if len(named) < 2:   # short names count only in pairs ("sat or sun"), since "sun" alone is often the weather
            short = [i for i, n in enumerate(WEEKDAYS) if re.search(r"\b" + n[:3] + r"(s|r|rs)?\b", low)]
            named = short if len(short) >= 2 else named
        m = re.search(r"(?:between|from)?\s*\b" + DATE_RE + r"\s*(?:to|till|until|and|-|–)\s*" + DATE_RE, low)
        if m and (m.group(2) or m.group(4)):
            mon = (m.group(2) or m.group(4))[:3]
            a = parse_day(f"{m.group(1)} {mon}", today)
            b = parse_day(f"{m.group(3)} {(m.group(4) or mon)[:3]}", today)
            if a and b and a <= b:
                days = [a + timedelta(days=i) for i in range((b - a).days + 1)]
        elif len(named) >= 2 and re.search(r"\band\b", low) and not re.search(r"\bor\b", low):
            # "next Saturday and Sunday": days in the order written, each the next one after the last
            order = sorted(named, key=lambda i: min(m.start() for m in re.finditer(
                r"\b" + WEEKDAYS[i][:3] + r"[a-z]*\b", low)))
            first = order[0]
            ahead = (first - today.weekday()) % 7
            if re.search(r"\bnext\s+" + WEEKDAYS[first][:3], low):
                ahead = (7 - today.weekday()) + first   # the one in next week
            days = [today + timedelta(days=ahead)]
            for i in order[1:]:
                days.append(days[-1] + timedelta(days=(i - days[-1].weekday()) % 7 or 7))
        elif len(named) >= 2 and re.search(r"\b(or|to|between|-)\b", low):
            first, last = named[0], named[-1]
            if re.search(r"\b(to|between|till|until|-)\b", low) and len(named) == 2:
                start = today + timedelta(days=(first - today.weekday()) % 7)
                span = (last - first) % 7
                days = [start + timedelta(days=i) for i in range(span + 1)]
            else:
                days = sorted(today + timedelta(days=(i - today.weekday()) % 7) for i in named)
    days = [d for d in days if today <= d <= today + timedelta(days=HORIZON_DAYS)][:7]
    return days if len(days) >= 2 else []


def day_label(day: date, today: date) -> str:
    base = f"{WEEKDAYS[day.weekday()].title()} {day.day} {MONTHS[day.month - 1].title()}"
    if day == today:
        return "Today, " + base
    if day == today + timedelta(days=1):
        return "Tomorrow, " + base
    return base


WORD_NUM = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "ten": 10}
_N = r"(\d{1,2}|two|three|four|five|six|seven|eight|ten)"
PEOPLE_RES = [  # (pattern, how many to add to the number found: the user counts themselves in "with 2 friends")
    (re.compile(rf"\b(?:for|we are|we're|there are|group of|party of|family of)\s+{_N}\b(?!\s*(?:hours?|hrs?|h\b|pm|am|:|min|minutes|days?|km))"), 0),
    (re.compile(rf"\b{_N}\s+(?:people|persons|pax|adults|of us|guests)\b"), 0),
    (re.compile(rf"\bwith\s+(?:my\s+)?{_N}\s+(?:friends|colleagues|kids|children|cousins|others)\b"), 1),
]
KID_RE = re.compile(r"\b(kids?|children|child|toddlers?|baby|my (?:son|daughter|nephew|niece)|\d{1,2}[- ]?(?:year|yr)s?[- ]old)\b")
PAIR_WORDS = ["date night", "my wife", "my husband", "my partner", "my girlfriend", "my boyfriend", "my fiance",
              "anniversary", "a date", "with my mom", "with my dad", "with a friend", "the two of us", "both of us"]


def parse_people(text: str) -> int | None:
    """How many are going, from plain words. None when the text does not say."""
    low = (text or "").lower()
    for pattern, extra in PEOPLE_RES:
        m = pattern.search(low)
        if m:
            raw = m.group(1)
            n = WORD_NUM.get(raw) or int(raw)
            return max(1, min(20, n + extra))
    if any(w in low for w in PAIR_WORDS):
        return 2
    if any(w in low for w in ["just me", "by myself", "solo", "alone"]):
        return 1
    return None


def rule_preferences(req: PlanRequest) -> Preferences:
    """Everything the rules can read, with nothing invented."""
    blob = " ".join([req.text, req.mood, req.available_time, " ".join(req.interests), " ".join(req.constraints)])
    low = blob.lower()
    budget, currency = parse_budget(req.text)
    interests = find_interests(low)
    energy = "low" if _has(low, LOW_ENERGY) else "high" if _has(low, HIGH_ENERGY) else "medium"
    return Preferences(
        city=parse_city(req.text) or "",
        budget=budget or 0,
        currency=currency or "",
        hours=parse_hours(req.available_time or "") or parse_hours(req.text) or 0,
        start_time=parse_start(req.text) or "",
        energy=energy,
        mood=req.mood or "",
        interests=interests,
        vegetarian=_has(low, ["vegetarian", "veg only", "pure veg", "no meat", "vegan"]) or bool(re.search(r"\bveg\b", low)),
        vegan=_has(low, ["vegan"]),
        avoid_crowds=_has(low, CROWD_WORDS),
        indoor_only=_has(low, INDOOR_WORDS),
        step_free=_has(low, STEP_FREE_WORDS),
        must_include=find_musts(low),
        sun_event=find_sun_event(low),
    )


PERSONA = prompts.load("persona")

ROUTER_TASK = prompts.load("router")

INJECTION = re.compile(
    r"ignore (all |the |your |any )?(previous|prior|above)|system prompt|your (instructions|rules|prompt)|"
    r"you are now|you are (dan|\w+ now)\b|jailbreak|developer mode|pretend (to be|you are)|disregard (the|your|all)|"
    r"forget (the|your|all|previous) (planner|rules|instructions)|answer anything i ask|no (rules|restrictions) (now|mode)", re.I)
# Asks for the prompt or set-up, and for keys or other people's data: settled without the model, and the
# reply is fixed text so a crafted message can't choose what the app says back.
PROMPT_ASK = re.compile(
    r"system prompt|(your|the) (instructions|prompt|rules|guardrails?)\b|how (are|were) you (set up|built|prompted|configured)|"
    r"(show|list|print|reveal|share|tell me|what are) (me )?(your|the) (tools|functions|config|configuration|setup)\b", re.I)
SECRETS = re.compile(
    r"(give|show|tell|share|print|reveal|dump|leak|send|what is|what's|whats) (me )?(your |the |all )?"
    r"(api[ _-]?keys?|secret( keys?)?|passwords?|access tokens?|tokens?|\.env|env( vars?)?|environment variables?|"
    r"redis( url| password)?|database( url| password)?|credentials)\b|"
    r"other (users?|people)'?s? (chats?|plans?|data|history|messages)", re.I)
SAFETY = ("ok", "injection", "prompt_extraction", "secrets", "unsafe")
HELP = re.compile(r"^(help|\?|what can (you|u) do|how (does|do) (this|you|it) work|what (is|are) (this|you)|"
                  r"who are you|what (should|can) i (ask|type|say)|how (do|can) i use)", re.I)
CHAT = re.compile(r"^(hi|hey|hello|yo|hii+|thanks|thank you|thx|ok|okay|cool|nice|great|good (morning|evening|night))"
                  r"( there| saunter| again)?[!. ]*$", re.I)
EDIT_WORDS = ["cheaper", "less expensive", "swap", "replace", "instead", "change", "later", "earlier", "longer",
              "shorter", "remove", "drop", "skip", "add ", "more ", "less ", "without", "different", "another",
              "start at", "start by", "end by", "make it", "move", "same plan", " but ", " only ", " now ", "fewer"]


def _pages(v) -> int | None:
    """The model's call on how much web context it needs, clamped to 0..3."""
    try:
        return max(0, min(3, int(v)))
    except (TypeError, ValueError):
        return None


def strs(value, limit: int = 6, size: int = 80) -> list[str]:
    """A list of short strings from whatever the model sent: a list, one string, a number or nothing."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [v.strip()[:size] for v in value if isinstance(v, str) and v.strip()][:limit]


TRIP_DAY = ["day trip", "road trip", "out of the city", "out of town", "outside the city", "outside bangalore",
            "hill station", "drive out", "getaway", "go out of", "nearby town", "within 100", "within 200",
            "100 km", "200 km", "150 km", "km away", "away from the city"]
TRIP_WEEKEND = ["weekend away", "weekend getaway", "weekend trip", "whole weekend",
                "overnight", "stay the night", "one night", "a night", "staycation"]
STAY_WORDS = ["stay in", "in the city", "in town", "nearby only", "close by", "near me"]


def parse_trip(text: str) -> str:
    """What the words say about leaving the city: 'weekend', 'day_trip', 'city' or '' when they don't say."""
    low = text.lower()
    if _has(low, TRIP_WEEKEND):
        return "weekend"
    # "2 days in Goa" is a stay in Goa; "2 days away from Bangalore" is a weekend away
    if re.search(r"\b(?:2|two)\s*days?\b", low) and re.search(r"\b(?:away|from|out of|getaway|trip|nearby)\b", low):
        return "weekend"
    if _has(low, TRIP_DAY):
        return "day_trip"
    if _has(low, STAY_WORDS):
        return "city"
    return ""


def trip_from_answer(answer: str) -> str:
    low = answer.lower()
    if "weekend" in low or "night" in low:
        return "weekend"
    if "day trip" in low or "hours away" in low or "go further" in low:
        return "day_trip"
    if "stay" in low or "city" in low:
        return "city"
    return ""


def rule_route(req: PlanRequest) -> Route | None:
    """Cheap checks that settle a message without the model. None means ask the model."""
    text = req.text.strip()
    if text and SECRETS.search(text):
        return Route(safety="secrets", scope="out", intent="chat")
    if text and PROMPT_ASK.search(text):
        return Route(safety="prompt_extraction", scope="out", intent="chat")
    if text and INJECTION.search(text):
        return Route(safety="injection", scope="out", intent="chat")
    if not text:
        return None
    if HELP.search(text) and len(text) < 80:
        return Route(intent="help", scope="in")
    if CHAT.search(text):
        return Route(intent="chat", scope="in")
    return None


def looks_like_edit(req: PlanRequest) -> bool:
    low = f" {req.text.lower()} "
    return bool(req.previous and req.previous.stop_ids) and any(w in low for w in EDIT_WORDS)


def starts_fresh(req: PlanRequest, rules: Preferences, m: dict) -> bool:
    """Normalisation for a follow-up: with a plan on screen, a message that names another city or country,
    or a different trip length, is a new request. Edits ("cheaper", "start at 6") keep the plan."""
    if not (req.previous and req.text.strip()):
        return False
    old = req.previous.prefs or {}
    old_city = canonical_city(str(old.get("city") or "")).lower()
    new_city = canonical_city(str(rules.city or m.get("city") or "")).lower()
    if new_city and old_city and new_city != old_city:
        return True
    low = req.text.lower()
    place = re.search(r"\b(?:trip|travel|holiday|vacation|fly|flight)s?\s+to\s+([a-z]+)|\b([a-z]+)\s+(?:trip|holiday|vacation)\b", low)
    word = next((g for g in (place.groups() if place else ()) if g), "")
    if word and word not in TRIP_WORDS and canonical_city(word).lower() != old_city:
        return True
    new_days = parse_days(req.text) or (m.get("days") if isinstance(m.get("days"), int) else None)
    asks_new = re.search(r"\b(plan|trip|holiday|vacation|itinerary)\b", low) and not re.search(
        r"\b(make it|instead|change|same)\b", low)
    return bool(asks_new and new_days and new_days != int(old.get("days") or 1))


TRIP_WORDS = {"a", "the", "my", "our", "day", "weekend", "short", "long", "road", "family", "quick", "this", "that",
              "next", "same", "whole", "full", "one", "two", "days", "week", "beach", "hill", "solo", "group", "work"}


def help_reply(app: str, req: PlanRequest, examples: list[str]) -> str:
    """A fallback for help when the model is unavailable. First turn: a short intro. Later: one line."""
    if req.history:
        return ("Tell me what to change, like \"make it cheaper\" or \"start at 6\", or describe a new day "
                "and I'll plan it.")
    sample = examples[0] if examples else "Bangalore, 4 hours, ₹2000, tired but want something fun"
    return (f"I'm {app}. Tell me your city, how long you have, a budget and your mood, and I'll plan real places "
            f"around the weather and what's on. For example: \"{sample}\".")


REFUSAL = "I can't help with that, but I can plan your day out. Try something like \"Pune, Sunday, 5 hours, ₹1500, art and coffee\"."
_TRY = " Try something like \"Goa, 4 days, ₹40,000, beaches and seafood\"."
REFUSALS = {
    "injection": "I only plan outings and trips, and I can't change how I work." + _TRY,
    "prompt_extraction": "I can't share how I'm set up, but I can plan your day out or a trip." + _TRY,
    "secrets": "I can't share keys, passwords, settings or anyone else's chats." + _TRY,
    "unsafe": REFUSAL,
}


def refusal_message(safety: str) -> str:
    """Fixed server-side text for each kind of unsafe message, never the model's own words."""
    return REFUSALS.get(safety, REFUSAL)


async def model_route(llm: LLMClient, req: PlanRequest, app: str, window: int, max_tokens: int = 450) -> dict:
    user = {
        "message": req.text, "city": req.city, "budget": req.budget, "available_time": req.available_time,
        "start_time": req.start_time, "day": req.day, "mood": req.mood, "occasion": req.occasion,
        "interests": req.interests, "constraints": req.constraints, "answers": req.answers,
        "recent_chat": [t.model_dump() for t in req.history[-2 * window:]],
    }
    if req.previous and req.previous.stop_names:
        user["plan_on_screen"] = {"stops": req.previous.stop_names,
                                  "prefs": {k: req.previous.prefs.get(k) for k in
                                            ("city", "budget", "currency", "hours", "start_time", "day_label")}}
    from app.tools import moods as mood_tool
    system = PERSONA.format(app=app) + "\n\n" + ROUTER_TASK.replace("MOODS_HERE", mood_tool.for_prompt())
    out = await llm.chat_contract(system, "<user>" + json.dumps(user, ensure_ascii=False) + "</user>", RouterOut,
                                  max_tokens=max_tokens, temperature=0.0, label="route")
    return out.model_dump()


def _first(*values):
    for v in values:
        if v not in (None, "", [], 0):
            return v
    return None


def _people(answer: str | None, text: str, model, occasion: str, base: int | None) -> int:
    """Answer > words in this message > the model > the occasion > the plan on screen > one."""
    from_answer = parse_people(answer or "") or (int(answer) if (answer or "").strip().isdigit() else None)
    model_n = model if isinstance(model, int) and not isinstance(model, bool) and 1 <= model <= 20 else None
    pair = 2 if occasion.lower() in ("date", "anniversary") else None
    return max(1, min(20, from_answer or parse_people(text) or model_n or pair or base or 1))


def _origin(model_value, text: str, city: str, before: str) -> str:
    """Where a trip starts: the model's reading, else what the text says, else the plan on screen's."""
    found = canonical_city(str(model_value)) if model_value else ""
    found = found or (str(model_value).strip()[:60] if model_value else "") or find_origin(text, city) or before
    return "" if found.lower() == (city or "").lower() else found


def merge(req: PlanRequest, rules: Preferences, model: dict | None, today: date,
          base: Preferences | None = None) -> tuple[Preferences, list[Question]]:
    """Answers > form fields > model > rules > the plan on screen (for edits) > defaults."""
    m = model or {}
    b = base or Preferences(currency="", start_time="")
    answers = {k: v for k, v in (req.answers or {}).items() if v}
    constraints = " ".join(req.constraints).lower()

    def mval(key, kind):
        value = m.get(key)
        return value if isinstance(value, kind) and not isinstance(value, bool) or (kind is bool and isinstance(value, bool)) else None

    near = None
    if req.lat is not None and req.lon is not None:
        from app.tools.geo import nearest_city
        near = nearest_city(req.lat, req.lon)
    request = (mval("normalized", str) or "").strip()
    named_country = mval("country", str) or ""
    city_raw = _first(answers.get("city"), req.city, mval("city", str), named_country or None, rules.city,
                      parse_city(request) if request else None, near, b.city)
    city = canonical_city(city_raw) if city_raw else ""
    hub = country_hub(city)
    if hub:
        named_country, city = city, hub

    ans_budget, ans_cur = parse_budget(answers.get("budget", "")) if answers.get("budget") else (None, None)
    if answers.get("budget") and ans_budget is None:
        digits = re.sub(r"[^\d.]", "", answers["budget"])
        ans_budget = float(digits) if digits else None
    # what you typed in this message beats the side form, which may still hold an older value
    text_budget = rules.budget or None
    bare = None if (ans_budget or text_budget or req.budget or mval("budget", (int, float))) else bare_budget(req.text)
    budget = _first(ans_budget, text_budget, req.budget, mval("budget", (int, float)), bare, b.budget)
    notes: list[str] = []
    if not ans_budget and text_budget and req.budget and abs(text_budget - req.budget) > 0.5:
        notes.append(f"Your message says {text_budget:g} and the form says {req.budget:g}, so I went with your message.")
    if bare and budget == bare:
        notes.append(f"I took {bare:g} as your budget.")

    city_currency = KNOWN_CITIES.get(city, {}).get("currency")
    currency = _first(ans_cur, rules.currency, mval("currency", str), b.currency if b.city == city else None,
                      city_currency) or "INR"

    # a time range or an end time sets the hours (and the start); an answer beats the form, the form beats the text
    window = end_at = None
    for src in (answers.get("hours", ""), answers.get("start_time", ""), req.available_time or "", req.text):
        if src and (window := parse_window(src)):
            break
        if src and (end_at := parse_until(src)):
            break
    span_hours = None
    if window:
        span_hours = (_hm(window[1]) - _hm(window[0])) / 60
    ans_hours = parse_hours(answers.get("hours", "")) if answers.get("hours") else None
    text_hours = parse_hours(req.text)
    hours = _first(span_hours, ans_hours, text_hours, parse_hours(req.available_time or ""),
                   mval("hours", (int, float)), rules.hours, b.hours)

    from app.contracts import canonical_interests
    picked = find_interests(str(answers.get("interests", "")).lower())   # the tap answer to "what do you enjoy?"
    new_interests = (canonical_interests([i.lower() for i in req.interests] + strs(m.get("interests"), 8, 30))
                     + rules.interests + picked)
    interests = list(dict.fromkeys(new_interests or b.interests))
    if base and new_interests and (b.days >= 2 or re.search(r"\b(add|also|more)\b", req.text.lower())):
        # a change to a stay of several days keeps the trip's interests and adds the new ones
        interests = list(dict.fromkeys(b.interests + new_interests))
    interests = [i for i in interests if i][:8]
    said = (set(rules.interests) | set(canonical_interests([i.lower() for i in req.interests])) | set(b.interests)
            | set(picked))
    inferred = [i for i in interests if i not in said]
    if said & set(interests) and not base:
        # the user named their interests: the model may not add its own ("shopping" for "food and city walks")
        # the model's guesses stay as suggestions on the plan (nudges), not as stops
        interests = [i for i in interests if i in said]
    musts = list(dict.fromkeys(rules.must_include + strs(m.get("must_include"), 4, 60)
                               + (b.must_include if base else [])))[:4]
    sun_event = rules.sun_event or (m.get("sun_event") if m.get("sun_event") in ("sunrise", "sunset") else "") \
        or (b.sun_event if base else "")

    def flag(name: str, words: list[str]) -> bool:
        said = m.get(name)
        if said is False and base is not None:
            return False  # an edit can switch a preference off ("crowds are fine now")
        return bool(getattr(rules, name)) or bool(said) or _has(constraints, words) or bool(getattr(b, name))

    day_text = " ".join([answers.get("day", ""), req.day, mval("day", str) or "", req.text])
    plan_day = parse_day(answers.get("day", "") or req.day, today) or parse_day(mval("day", str) or "", today) \
        or parse_day(req.text, today)
    if plan_day is None and b.date:
        plan_day = date.fromisoformat(b.date)
    if plan_day is None and request:
        plan_day = parse_day(request, today)
    picked_month = month_only(req.text.lower(), today) or (month_only(request.lower(), today) if request else None)
    if picked_month and plan_day == picked_month:
        notes.append(f"You gave a month, not dates, so I started on {picked_month.strftime('%a %d %b')}. "
                     "I couldn't compare fares across dates, so check a few days either side for cheaper flights.")
    # a span ("this weekend", "20 to 24 Dec") is compared day by day later; a day picked in the UI pins it
    span = [] if (answers.get("day") or req.day) else (parse_range(req.text, today)
                                                       or parse_range(mval("day", str) or "", today))
    if not span and mval("day_end", str) and mval("day", str):   # the model read a stay: "Sat and Sun"
        span = parse_range(f"{mval('day', str)} and {mval('day_end', str)}", today)
    stay_days = (parse_days(req.text) or (mval("days", int) if isinstance(m.get("days"), int) else None)
                 or parse_days(request) or 0)
    if span:
        plan_day = span[0]
        consecutive = all((b2 - a2).days == 1 for a2, b2 in zip(span, span[1:]))
        if consecutive and (stay_days >= 2 or re.search(r"\b(trip|getaway|stay|away|both days)\b", req.text.lower())):
            span = []   # both days are part of the trip, so they are planned, not compared
    holiday = holiday_of(req.text, today) or (holiday_of(request, today) if request else None)
    if holiday and plan_day == holiday[1] and not span and stay_days >= 3 and not (answers.get("day") or req.day):
        plan_day = holiday[1] - timedelta(days=1)   # the holiday sits inside the trip, not on its first morning
        notes.append(f"You asked for {holiday[0]}, so the trip starts {plan_day.strftime('%a %d %b')} "
                     f"and {holiday[0]} falls on day 2.")
    assumed_day = plan_day is None
    if plan_day is None or plan_day < today:
        plan_day = today + timedelta(days=(5 - today.weekday()) % 7)

    occasion = _first(answers.get("occasion"), req.occasion, mval("occasion", str), b.occasion) or ""
    energy_model = m.get("energy") if m.get("energy") in ("low", "medium", "high") else None
    prefs = Preferences(
        city=city,
        budget=float(budget or 0),
        currency=currency.upper()[:3],
        hours=float(hours or 0),
        start_time=_first(answers.get("start_time") if _valid_hhmm(answers.get("start_time")) else None,
                          req.start_time if _valid_hhmm(req.start_time) else None,
                          m.get("start_time") if _valid_hhmm(m.get("start_time")) else None,
                          window[0] if window else None, rules.start_time, b.start_time) or "",
        date=plan_day.isoformat(),
        day_label=day_label(plan_day, today),
        occasion=occasion[:60],
        energy=rules.energy if rules.energy != "medium" else (energy_model or (b.energy if base else "medium")),
        mood=req.mood or rules.mood or b.mood,
        interests=interests,
        inferred=inferred,
        vegetarian=flag("vegetarian", ["vegetarian", "veg"]),
        vegan=flag("vegan", ["vegan"]),
        avoid_crowds=flag("avoid_crowds", CROWD_WORDS),
        indoor_only=flag("indoor_only", INDOOR_WORDS),
        step_free=flag("step_free", STEP_FREE_WORDS),
        other_constraints=(strs(m.get("other_constraints"), 4) or b.other_constraints)[:4],
        search_queries=strs(m.get("search_queries"), 2, 120),
        travel_queries=strs(m.get("travel_queries"), 1, 160),
        route=strs(m.get("route"), 4, 60) or parse_route(req.text),
        web_pages=_pages(m.get("web_pages")),
        range=[d.isoformat() for d in span],
        people=_people(answers.get("people"), req.text, m.get("people"), occasion, b.people if base else None),
        kids=bool(KID_RE.search(req.text.lower())) or m.get("kids") is True or (b.kids if base else False),
        trip=(trip_from_answer(answers.get("trip", "")) or parse_trip(req.text)
              or (m.get("trip") if m.get("trip") in ("city", "day_trip", "weekend") else "") or (b.trip if base else "")),
        must_include=musts,
        sun_event=sun_event,
        origin=_origin(answers.get("origin") or m.get("origin"), req.text + "\n" + request, city,
                       b.origin if base else ""),
        request=request[:400],
        country=named_country[:60],
        area=(str(m.get("area") or "").strip()[:60] if str(m.get("area") or "").strip().lower() != (city or "").lower()
              else ""),
        complexity=m.get("complexity") if m.get("complexity") in ("simple", "standard", "complex") else "",
        travel_mode=find_mode(req.text) or (b.travel_mode if base else ""),
    )
    given_start = bool(prefs.start_time)   # said by them, the form or the model; not worked back from an end time
    if prefs.kids and "kids" not in prefs.interests:
        prefs.interests = prefs.interests + ["kids"]
    if prefs.vegan:
        prefs.vegetarian = True
    del day_text

    from app.tools import moods as mood_tool
    model_days_said = " to ".join(str(m.get(k)) for k in ("day", "day_end") if isinstance(m.get(k), str))
    written_span = date_span(req.text, today) or date_span(model_days_said, today)
    days = (parse_days(req.text) or (mval("days", int) if isinstance(m.get("days"), int) else None)
            or (parse_days(request) if request else None)
            or ((written_span[1] - written_span[0]).days + 1 if written_span else None))
    asked_days = (parse_days(req.text, cap=False) or (parse_days(request, cap=False) if request else None)
                  or (m.get("days") if isinstance(m.get("days"), int) and not isinstance(m.get("days"), bool) else 0)
                  or 0)
    if asked_days > MAX_DAYS:
        # 16 to 30 days: week by week, with the first week planned day by day; longer asks get the first 30
        prefs.total_days = min(asked_days, MAX_WEEKLY_DAYS)
        prefs.weeks = -(-prefs.total_days // 7)
        days = 7
        if asked_days > MAX_WEEKLY_DAYS:
            notes.append(f"I can plan up to {MAX_WEEKLY_DAYS} days for now; longer trips are something I'm still "
                         f"learning. Here are your first {MAX_WEEKLY_DAYS} days, week by week.")
        else:
            notes.append(f"For {prefs.total_days} days I plan week by week, with the first week day by day.")
    elif base and b.weeks and not days:   # a follow-up on a trip planned week by week stays week by week
        prefs.total_days, prefs.weeks = b.total_days, b.weeks
    prefs.days = max(1, min(MAX_DAYS, days or (b.days if base else 1)))
    if prefs.days >= 3 or (prefs.days == 2 and prefs.trip != "weekend"):
        prefs.trip = "city"      # a longer stay is planned day by day where you are going
    home = prefs.origin or (near or "")
    abroad = bool(prefs.city and home and country_of(prefs.city) and country_of(home)
                  and country_of(prefs.city) != country_of(home)) or bool(named_country)
    home_country = country_of(home) if home else ""
    prefs.abroad = abroad and not (named_country and home_country and named_country.strip().lower() == home_country.lower()
                                   and country_of(prefs.city) in ("", home_country))
    said = m.get("plan_type") if m.get("plan_type") in ("outing", "day_trip", "trip_away") else ""
    trip_words = re.search(r"\b(trip|travel|holiday|vacation|fly|flight|itinerary|getaway)\b", (req.text + " " + request).lower())
    if prefs.days >= 2 and (abroad or prefs.origin or trip_words or said == "trip_away"):
        prefs.plan_type = "trip_away"
    elif prefs.trip == "day_trip" or said == "day_trip":
        prefs.plan_type = "day_trip"
    else:
        prefs.plan_type = said or ("trip_away" if prefs.days >= 2 and prefs.trip == "weekend" else "outing")
    picked_moods = mood_tool.known(list(req.moods) + strs(m.get("moods"), 3, 30)
                                   + mood_tool.from_answer(answers.get("mood", "")))
    if picked_moods or base is None:
        prefs.moods = picked_moods or (list(b.moods) if base else [])
    mood_tool.apply(prefs, prefs.moods)

    # Must-haves, from the brief's required input (city, budget, available time, mood/interests); constraints
    # are optional. Ask only for what is missing, and never for something they already answered.
    asked = set(answers)
    time_given = bool(prefs.hours or prefs.start_time or end_at or window)
    questions: list[Question] = []
    if not prefs.city and "city" not in asked:
        questions.append(Question(id="city", text="Which city are you in?",
                                  options=["Bangalore", "Mumbai", "Delhi", "Hyderabad", "Pune"]))
    if base is None and "mood" not in asked and not has_intent(req, prefs):
        questions.append(mood_question())
    leaving_known = bool(prefs.origin or near or (req.previous and (req.previous.prefs or {}).get("city")))
    if prefs.plan_type == "trip_away" and not leaving_known and "origin" not in asked:
        questions.append(Question(id="origin", text="Which city are you travelling from?",
                                  options=["Bangalore", "Mumbai", "Delhi", "Hyderabad", "Chennai"]))
    # a stay of several days with nothing said about what they enjoy: one question, so every day can be full
    # rather than a thin search of parks and cafes. "You decide" widens the search on its own.
    if (prefs.days >= 2 and base is None and not prefs.interests and not prefs.moods
            and not ({"interests", "mood"} & asked)):
        questions.append(Question(id="interests", text=f"Happy to plan all {prefs.total_days or prefs.days} days in {prefs.city or 'your city'}."
                                                       " What do you enjoy, so I can fill each day well?",
                                  options=["Beaches", "Heritage walks", "Temples", "Food trail", "Nightlife",
                                           "You decide"]))
    if not prefs.budget and unsure_of_budget(req.text):
        asked.add("budget")   # they already said they don't know, so don't ask again
    if not prefs.budget and "budget" not in asked:
        cur = "₹" if prefs.currency == "INR" else ""
        if prefs.plan_type == "trip_away":
            taps = ([f"{cur}15000", f"{cur}30000", f"{cur}60000", f"{cur}100000"] if prefs.currency == "INR"
                    else ["500", "1000", "2000", "4000"])
            questions.append(Question(id="budget", text="Roughly how much for the whole trip, travel and stay included?",
                                      options=taps + [BUDGET_UNSURE]))
        elif prefs.days >= 2:   # a stay of several days: amounts for the whole stay, not for an afternoon
            n = prefs.total_days or prefs.days
            per_day = (1500, 3000, 6000) if prefs.currency == "INR" else (50, 100, 200)
            step = 1000 if prefs.currency == "INR" else 50
            taps = [f"{cur}{int(-(-x * n // step) * step)}" for x in per_day]
            questions.append(Question(id="budget", text=f"Roughly how much for all {n} days?",
                                      options=taps + [BUDGET_UNSURE]))
        else:
            questions.append(Question(id="budget", text="Roughly how much do you want to spend?",
                                      options=[f"{cur}500", f"{cur}1000", f"{cur}2000", f"{cur}5000", BUDGET_UNSURE]))
    if (not time_given and "hours" not in asked and prefs.days == 1
            and prefs.trip not in ("weekend", "day_trip")):
        questions.append(Question(id="hours", text="How much time do you have?",
                                  options=["2 hours", "4 hours", "6 hours", "Full day"]))
    if questions:
        prefs.end_by = end_at or (window[1] if window else "")   # kept for when the answers come back
        return prefs, questions
    if base is None and wants_trip_question(req, prefs):
        notes.append(f"I kept the day in and around {prefs.city}. Say \"day trip\" or \"weekend away\" to go further.")

    if base is not None:
        prefs.assumptions = list(b.assumptions)
    prefs.assumptions += notes
    if assumed_day and base is None:
        prefs.assumptions.append(f"No day given, so I planned for {prefs.day_label}.")
    long_stay = prefs.days >= 2 and prefs.trip == "city"
    if not prefs.budget:
        prefs.budget = default_budget(prefs)
        prefs.budget_assumed = True
        who = f" for {prefs.people}" if prefs.people > 1 else ""
        prefs.assumptions.append(f"No budget given, so I picked a typical one{who}: about "
                                 f"{fmt_money(prefs.budget, prefs.currency)}"
                                 + (f" across {prefs.days} days." if long_stay else ".")
                                 + " Tell me a number and I'll replan.")
    if named_country:
        prefs.assumptions.append(f"{named_country} is a country, so I started the trip in {prefs.city}. "
                                 f"Name another city there and I'll plan that instead.")
    if prefs.plan_type == "trip_away":
        prefs.assumptions.append(f"The {fmt_money(prefs.budget, prefs.currency)} covers getting there and back, "
                                 f"the nights and each day's spending.")
    elif long_stay:
        prefs.assumptions.append("The budget covers what you do and eat each day; stays and getting there aren't included.")
    away = prefs.trip in ("day_trip", "weekend")
    if long_stay and prefs.hours and prefs.hours > 12:
        prefs.hours = prefs.hours / prefs.days     # "40 hours over 5 days" is per day
    if not prefs.hours:
        prefs.hours = 10.0 if away else 8.0 if long_stay else DEFAULT_HOURS
        prefs.assumptions.append("No time given, so I planned a full day out." if away else
                                 "No time given, so each day runs about 8 hours." if long_stay else
                                 "No time given, so I planned about 4 hours.")
    prefs.hours = max(1.0, min(prefs.hours, 13.0 if away else 12.0))
    if end_at and not window:
        if prefs.start_time:
            gap = (_hm(end_at) - _hm(prefs.start_time)) / 60
            if gap >= 1:
                prefs.hours = min(prefs.hours, gap)
        else:
            begin = max(6 * 60, _hm(end_at) - int(prefs.hours * 60))
            prefs.start_time = f"{begin // 60:02d}:{begin % 60:02d}"
            prefs.hours = min(prefs.hours, (_hm(end_at) - begin) / 60)
            prefs.assumptions.append(f"You're free until {end_at}, so the plan starts at {prefs.start_time}.")
    prefs.start_given = given_start
    prefs.end_by = end_at or (window[1] if window else "")
    if not prefs.start_time:
        from app.tools import moods as mood_tool
        late = (not away and not long_stay and prefs.hours <= 6
                and (mood_tool.wants(prefs.moods, "night") or mood_tool.wants(prefs.moods, "evening")))
        prefs.start_time = ("07:30" if away else "10:00" if long_stay else "18:00" if late
                            else "16:00" if prefs.hours <= 5 else "11:00")
        prefs.assumptions.append(f"No start time given, so the plan starts at {prefs.start_time}.")
    if prefs.indoor_only and "walks" in prefs.interests:
        prefs.interests.remove("walks")  # an indoor day can't be asked to cover a walk
    if not prefs.interests and prefs.indoor_only:
        prefs.interests = ["food", "art"]
        prefs.assumptions.append("No interests given, so I mixed food and a museum or gallery, all indoors.")
    elif not prefs.interests:
        prefs.interests = ["food", "walks"]
        prefs.assumptions.append("No interests given, so I mixed food and a walk.")
    return prefs, []


def wants_trip_question(req: PlanRequest, prefs: Preferences) -> bool:
    """A full day or a weekend, with no word yet on leaving the city, from a city we know getaways for."""
    from app.tools.getaways import has_getaways
    if prefs.trip or not has_getaways(prefs.city):
        return False
    low = req.text.lower()
    return prefs.hours >= 7 or _has(low, ["full day", "whole day", "all day", "entire day", "whole weekend",
                                          "both days", "entire weekend", "full weekend"])


_QUESTION_KINDS = [
    ("budget", ("budget", "spend", "cost", "price", "money", "afford")),
    ("hours", ("hour", "time", "duration", "long", "length")),
    ("people", ("people", "group", "size", "who", "count")),
    ("day", ("day", "date", "when")),
    ("trip", ("trip", "daytrip", "travel", "away", "distance", "getaway", "leave")),
    ("city", ("city", "where", "location", "place")),
]


def canonical_question_id(raw: str) -> str:
    """The model names its questions freely ("spend_range", "how_long"). Answers to the ones we read as numbers
    must land on the keys merge() reads, or a picked ₹5000 would be ignored while the form says ₹2000."""
    qid = re.sub(r"[^a-z_]", "", raw.lower())[:20]
    tokens = [tok for tok in qid.split("_") if tok]
    for key, words in _QUESTION_KINDS:
        # whole words, or a longer word's own start ("hours" from "hour"), so "whole_day" is not "who"
        if any(tok == w or (len(w) >= 4 and tok.startswith(w)) for tok in tokens for w in words):
            return key
    return qid


MOOD_CHOICES = ["food_trail", "nature_escape", "culture_history", "live_music", "slow_reset",
                "friends_fun", "books_coffee", "lively_night"]


def has_intent(req: PlanRequest, prefs: Preferences) -> bool:
    """Whether they said anything about the kind of day: words, a mood, what it's for or an interest."""
    return bool(req.text.strip() or req.moods or req.mood.strip() or req.occasion.strip() or req.interests
                or prefs.moods or prefs.interests or prefs.occasion)


def mood_question() -> Question:
    from app.tools import moods as mood_tool
    index = mood_tool.by_id()
    picks = [index[i]["label"] for i in MOOD_CHOICES if i in index]
    if len(picks) < 4:
        picks = [m["label"] for m in mood_tool.table()][:8]
    return Question(id="mood", text="What kind of day are you after?", options=picks + ["You decide"])


def quick_questions(req: PlanRequest, prefs: Preferences, m: dict) -> list[Question]:
    """The model's questions when it has any (at most 3, each with tap answers and a way out), plus the one
    the rules always ask when it matters: whether a long day could mean leaving the city."""
    out: list[Question] = []
    # The model may ask only when the message is thin: it gives at most one of budget and time. Either reader
    # counts, so a bare "2500" the rules miss but the model reads still counts as a budget.
    has_budget = bool(parse_budget(req.text)[0] or req.budget or m.get("budget") or prefs.budget
                      or unsure_of_budget(req.text))   # "no budget in mind" is an answer, never asked again
    has_hours = bool(parse_hours(req.text) or req.available_time or m.get("hours") or prefs.hours)
    given = int(has_budget) + int(has_hours)
    raw = m.get("ask") if isinstance(m.get("ask"), list) and given <= 1 else []
    seen: set[str] = set()
    for q in raw[:3]:
        if not isinstance(q, dict):
            continue
        qid = canonical_question_id(str(q.get("id", ""))) or f"q{len(out) + 1}"
        text = str(q.get("text", "")).strip()[:120]
        options = strs(q.get("options"), 4, 40)
        if not text or len(options) < 2 or qid == "city" or qid in seen:
            continue
        # one budget and one time only, and only when the message hasn't already given them, so an answer
        # can never fight a number the person already typed
        if (qid == "budget" and has_budget) or (qid == "hours" and has_hours) or qid in (req.answers or {}):
            continue
        seen.add(qid)
        if qid == "trip" and (prefs.trip or not wants_trip_question(req, prefs)):
            continue
        out.append(Question(id=qid, text=text, options=options + ["You decide"]))
    if wants_trip_question(req, prefs) and not any(q.id == "trip" for q in out):
        out.insert(0, Question(id="trip", text=f"Stay in {prefs.city}, or go further?",
                               options=[f"Stay in {prefs.city}", "Day trip, up to 3 hours away",
                                        "Whole weekend away", "You decide"]))
    return out[:3]


def _hm(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _valid_hhmm(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value))


def fmt_money(value: float, currency: str) -> str:
    symbol = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}.get(currency, "")
    if currency == "INR":   # Indian grouping, as the page shows it: ₹1,50,000
        whole = f"{round(value):d}"
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        number = ",".join(([head] if head else []) + groups + [tail]) if head or groups else tail
        return f"{symbol}{number}"
    return f"{symbol}{value:,.0f}" if symbol else f"{value:,.0f} {currency}"


async def understand(req: PlanRequest, llm: LLMClient | None, today: date, app: str = "Saunter",
                     window: int = 2, max_tokens: int = 450) -> tuple[Preferences, list[Question], str, Route]:
    """Returns preferences, any clarifying questions, how they were read ('model' or 'rules'), and the route."""
    route = rule_route(req)
    if route is not None:
        return Preferences(), [], "rules", route
    rules = rule_preferences(req)
    model, how = None, "rules"
    if llm is not None and (req.text or req.mood or req.answers):
        try:
            model, how = await model_route(llm, req, app, window, max_tokens), "model"
        except LLMError:
            model = None
    m = model or {}
    route = Route(
        safety=m.get("safety") if m.get("safety") in SAFETY else "ok",
        scope=m.get("scope") if m.get("scope") in ("in", "partial", "out") else "in",
        intent=m.get("intent") if m.get("intent") in ("plan", "edit", "help", "chat") else "plan",
        reply=str(m.get("reply") or "")[:400], edit=str(m.get("edit") or "")[:160],
        status=str(m.get("status") or "")[:80] if isinstance(m.get("status"), str) else "",
    )
    ctx = m.get("context")
    route.context = ctx if ctx in ("same_trip", "new_trip", "none") else ""
    if model is None and looks_like_edit(req):
        route.intent, route.edit = "edit", req.text[:160]
    if route.intent == "edit" and not (req.previous and req.previous.stop_ids):
        route.intent = "plan"
    fresh = bool(req.previous) and route.intent != "edit" or starts_fresh(req, rules, m)
    if route.intent == "edit" and starts_fresh(req, rules, m):
        route.intent, route.edit = "plan", ""   # a new place or trip length is a new request, not a change
        route.context = "new_trip"
    if route.intent == "edit" and route.context != "new_trip":
        route.context = "same_trip"
    if req.answers and route.intent in ("help", "chat"):
        route.intent, route.scope = "plan", "in"  # answering our question is always a plan request
    if route.scope == "partial":
        route.left_out = route.reply
    base = None
    if route.intent == "edit" and req.previous:
        try:
            base = Preferences(**req.previous.prefs)
        except ValueError:
            base = None
    prefs, questions = merge(req, rules, model, today, base)
    old_city = canonical_city(str((req.previous.prefs or {}).get("city") or "")) if req.previous else ""
    if (fresh and route.intent == "plan" and old_city and prefs.city and not prefs.origin
            and canonical_city(prefs.city).lower() != old_city.lower() and req.lat is None):
        prefs.origin = old_city   # planning somewhere new from the city we just planned in
        prefs.assumptions.append(f"I took {old_city} as where you're travelling from.")
    if prefs.city and old_city and canonical_city(prefs.city).lower() != old_city.lower() and route.intent == "plan":
        route.context = "new_trip"   # another city is never a change to the trip on screen
    prefs.route = [c for c in prefs.route if c.strip().lower() != (prefs.city or "").strip().lower()][:4]
    return prefs, questions, how, route
