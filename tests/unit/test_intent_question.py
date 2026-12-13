import asyncio
from datetime import date

from app.contracts import PlanRequest
from app.tools.preferences import understand

TODAY = date(2026, 12, 13)


def ask(**kw):
    _, questions, _, _ = asyncio.run(understand(PlanRequest(**kw), None, TODAY))
    return [q.id for q in questions]


def test_location_alone_asks_what_kind_of_day():
    ids = ask(lat=12.97, lon=77.59)
    assert ids[0] == "mood" and "city" not in ids


def test_budget_alone_asks_city_then_mood():
    assert ask(budget=2000)[:2] == ["city", "mood"]


def test_a_mood_occasion_or_words_skip_the_mood_question():
    for kw in ({"moods": ["slow_reset"]}, {"occasion": "date"}, {"interests": ["food"]},
               {"text": "Bangalore Saturday 4 hours 2000 food"}):
        assert "mood" not in ask(**kw), kw


def test_answered_mood_is_not_asked_again():
    ids = ask(lat=12.97, lon=77.59, answers={"budget": "₹2000", "hours": "4 hours", "mood": "Food trail"})
    assert "mood" not in ids


def test_everything_from_the_form_plans_without_questions():
    ids = ask(city="Bangalore", day="Saturday", budget=3000, available_time="Full day", start_time="10:00",
              moods=["food_trail", "slow_reset", "books_coffee"], occasion="friends", interests=["food", "music"],
              constraints=["vegetarian", "avoid crowds"], lat=12.97, lon=77.59)
    assert ids == []


def test_missing_time_alone_is_asked():
    assert ask(city="Pune", budget=1500, moods=["food_trail"]) == ["hours"]
