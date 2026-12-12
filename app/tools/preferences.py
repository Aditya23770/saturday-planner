"""Tool 1: understand the request.

Rules read the obvious things (numbers, hours, known cities, diet words) for free and instantly. The model
reads the rest of free text (mood, nuance) and proposes web searches. Structured fields always win, then
the model, then the rules. Missing essentials become clarifying questions; missing extras become stated
assumptions the user can see and change.
"""

import json
import re

from app.llm import LLMClient, LLMError
from app.schemas import PlanRequest, Preferences, Question
from app.tools.geo import KNOWN_CITIES, canonical_city

DEFAULT_BUDGET = {"INR": 2000.0, "USD": 80.0, "EUR": 70.0, "GBP": 60.0}
DEFAULT_HOURS = 4.0

INTEREST_WORDS = {
    "food": ["food", "eat", "dinner", "lunch", "brunch", "cafe", "café", "coffee", "snack", "dessert", "chaat"],
    "music": ["music", "gig", "concert", "jazz", "live band", "open mic", "singing", "dj"],
    "walks": ["walk", "stroll", "park", "nature", "lake", "garden", "outdoors", "green"],
    "art": ["art", "museum", "gallery", "exhibition", "painting", "photography"],
    "books": ["book", "library", "reading", "bookstore"],
    "movies": ["movie", "film", "cinema"],
    "games": ["board game", "games", "gaming", "arcade", "bowling"],
    "comedy": ["comedy", "stand-up", "standup", "improv"],
    "history": ["history", "heritage", "temple", "fort", "palace", "monument"],
    "shopping": ["shopping", "market", "flea", "thrift"],
    "theatre": ["theatre", "theater", "play", "drama"],
}
LOW_ENERGY = ["tired", "exhausted", "lazy", "chill", "relax", "low energy", "sleepy", "drained", "slow"]
HIGH_ENERGY = ["energetic", "adventurous", "active", "pumped", "excited", "lively", "party"]
CROWD_WORDS = ["crowd", "quiet", "calm", "peaceful", "not busy", "less busy", "no rush"]
INDOOR_WORDS = ["indoor", "inside", "air con", "ac place", "stay dry"]


def _has(text: str, words: list[str]) -> bool:
    return any(re.search(r"(?<![a-z])" + re.escape(w), text) for w in words)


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


def parse_start(text: str) -> str | None:
    text = text.lower()
    m = re.search(r"\b(?:from|after|at|by|starting)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", text)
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


def parse_budget(text: str) -> tuple[float | None, str | None]:
    low = text.lower().replace(",", "")
    patterns = [
        (r"(?:₹|rs\.?|inr)\s*(\d+(?:\.\d+)?)(k?)", "INR"),
        (r"(\d+(?:\.\d+)?)(k?)\s*(?:₹|rs\b|rupees|inr)", "INR"),
        (r"\$\s*(\d+(?:\.\d+)?)(k?)", "USD"),
        (r"(\d+(?:\.\d+)?)(k?)\s*(?:usd|dollars)", "USD"),
        (r"€\s*(\d+(?:\.\d+)?)(k?)", "EUR"),
        (r"£\s*(\d+(?:\.\d+)?)(k?)", "GBP"),
        (r"budget(?:\s+of|\s+is|:)?\s*(?:around|about|~)?\s*(\d+(?:\.\d+)?)(k?)", None),
    ]
    for pattern, currency in patterns:
        m = re.search(pattern, low)
        if m:
            value = float(m.group(1)) * (1000 if m.group(2) else 1)
            return value, currency
    return None, None


def parse_city(text: str) -> str | None:
    low = text.lower()
    for name in KNOWN_CITIES:
        for alias in KNOWN_CITIES[name]["aliases"]:
            if re.search(r"\b" + re.escape(alias) + r"\b", low):
                return name
    m = re.search(r"\b(?:in|around|near|at)\s+([A-Z][a-zA-Z]+(?:\s[A-Z][a-zA-Z]+)?)", text)
    return m.group(1) if m else None


def rule_preferences(req: PlanRequest) -> Preferences:
    """Everything the rules can read, with nothing invented."""
    blob = " ".join([req.text, req.mood, req.available_time, " ".join(req.interests), " ".join(req.constraints)])
    low = blob.lower()
    budget, currency = parse_budget(req.text)
    interests = [k for k, words in INTEREST_WORDS.items() if _has(low, words)]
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
    )


PARSE_SYSTEM = """You turn a person's description of their Saturday into JSON for a planner.
Return only a JSON object with these keys:
"city" (string or null), "budget" (number or null, total for the outing), "currency" (ISO code or null),
"hours" (number or null), "start_time" ("HH:MM" 24h or null), "energy" ("low"|"medium"|"high"),
"interests" (list of short words from: food, music, walks, art, books, movies, games, comedy, history,
shopping, theatre, or another single word), "vegetarian" (bool), "vegan" (bool), "avoid_crowds" (bool),
"indoor_only" (bool), "other_constraints" (list of short phrases), "search_queries" (0 to 2 web searches
that would find events happening this weekend that fit; empty if nothing time-sensitive helps).
Use null when the text does not say. Never guess a city or a budget."""


async def model_preferences(llm: LLMClient, req: PlanRequest) -> dict:
    user = {
        "text": req.text, "city": req.city, "budget": req.budget, "available_time": req.available_time,
        "mood": req.mood, "interests": req.interests, "constraints": req.constraints, "answers": req.answers,
    }
    return await llm.chat_json(PARSE_SYSTEM, json.dumps(user, ensure_ascii=False), max_tokens=350,
                               temperature=0.0, label="parse")


def _first(*values):
    for v in values:
        if v not in (None, "", [], 0):
            return v
    return None


def merge(req: PlanRequest, rules: Preferences, model: dict | None) -> tuple[Preferences, list[Question]]:
    m = model or {}
    answers = {k: v for k, v in (req.answers or {}).items() if v}
    constraints = " ".join(req.constraints).lower()

    city_raw = _first(answers.get("city"), req.city, m.get("city") if isinstance(m.get("city"), str) else None, rules.city)
    city = canonical_city(city_raw) if city_raw else ""

    ans_budget, ans_cur = parse_budget(answers.get("budget", "")) if answers.get("budget") else (None, None)
    if answers.get("budget") and ans_budget is None:
        digits = re.sub(r"[^\d.]", "", answers["budget"])
        ans_budget = float(digits) if digits else None
    model_budget = m.get("budget") if isinstance(m.get("budget"), (int, float)) else None
    budget = _first(ans_budget, req.budget, model_budget, rules.budget)

    city_currency = KNOWN_CITIES.get(city, {}).get("currency")
    currency = _first(ans_cur, rules.currency, m.get("currency") if isinstance(m.get("currency"), str) else None,
                      city_currency) or "INR"

    ans_hours = parse_hours(answers.get("hours", "")) if answers.get("hours") else None
    model_hours = m.get("hours") if isinstance(m.get("hours"), (int, float)) else None
    hours = _first(ans_hours, parse_hours(req.available_time or ""), model_hours, rules.hours)

    interests = list(dict.fromkeys([i.lower() for i in req.interests] + list(m.get("interests") or []) + rules.interests))
    interests = [i for i in interests if isinstance(i, str) and i][:6]

    def flag(name: str, words: list[str]) -> bool:
        return bool(getattr(rules, name)) or bool(m.get(name)) or _has(constraints, words)

    prefs = Preferences(
        city=city,
        budget=float(budget or 0),
        currency=currency.upper()[:3],
        hours=float(hours or 0),
        start_time=_first(req.start_time, m.get("start_time") if _valid_hhmm(m.get("start_time")) else None,
                          rules.start_time) or "",
        energy=m.get("energy") if m.get("energy") in ("low", "medium", "high") and rules.energy == "medium" else rules.energy,
        mood=req.mood or rules.mood,
        interests=interests,
        vegetarian=flag("vegetarian", ["vegetarian", "veg"]),
        vegan=flag("vegan", ["vegan"]),
        avoid_crowds=flag("avoid_crowds", CROWD_WORDS),
        indoor_only=flag("indoor_only", INDOOR_WORDS),
        other_constraints=[c for c in (m.get("other_constraints") or []) if isinstance(c, str)][:4],
        search_queries=[q for q in (m.get("search_queries") or []) if isinstance(q, str)][:2],
    )
    if prefs.vegan:
        prefs.vegetarian = True

    questions: list[Question] = []
    if not prefs.city:
        questions.append(Question(id="city", text="Which city are you in?",
                                  options=["Bangalore", "Mumbai", "Delhi", "Hyderabad", "Pune"]))
    if not prefs.budget and not prefs.hours:
        cur = "₹" if prefs.currency == "INR" else ""
        questions.append(Question(id="budget", text="Roughly how much do you want to spend?",
                                  options=[f"{cur}500", f"{cur}1000", f"{cur}2000", f"{cur}5000"]))
        questions.append(Question(id="hours", text="How much time do you have?",
                                  options=["2 hours", "4 hours", "6 hours", "Full day"]))
    if questions:
        return prefs, questions[:2]

    if not prefs.budget:
        prefs.budget = DEFAULT_BUDGET.get(prefs.currency, 2000.0)
        prefs.assumptions.append(f"No budget given, so I planned for about {fmt_money(prefs.budget, prefs.currency)}.")
    if not prefs.hours:
        prefs.hours = DEFAULT_HOURS
        prefs.assumptions.append("No time given, so I planned about 4 hours.")
    prefs.hours = max(1.0, min(prefs.hours, 12.0))
    if not prefs.start_time:
        prefs.start_time = "16:00" if prefs.hours <= 5 else "11:00"
        prefs.assumptions.append(f"No start time given, so the plan starts at {prefs.start_time}.")
    if not prefs.interests:
        prefs.interests = ["food", "walks"]
        prefs.assumptions.append("No interests given, so I mixed food and a walk.")
    return prefs, []


def _valid_hhmm(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value))


def fmt_money(value: float, currency: str) -> str:
    symbol = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}.get(currency, "")
    return f"{symbol}{value:,.0f}" if symbol else f"{value:,.0f} {currency}"


async def understand(req: PlanRequest, llm: LLMClient | None) -> tuple[Preferences, list[Question], str]:
    """Returns preferences, any clarifying questions, and how they were read ('model' or 'rules')."""
    rules = rule_preferences(req)
    model, how = None, "rules"
    if llm is not None and (req.text or req.mood):
        try:
            model, how = await model_preferences(llm, req), "model"
        except LLMError:
            model = None
    prefs, questions = merge(req, rules, model)
    return prefs, questions, how
