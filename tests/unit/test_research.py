"""Web research: Firecrawl search and scrape, then a model summary that keeps only facts with a page behind them."""

import asyncio
import json

import httpx

from app.contracts.models import Preferences
from app.contracts.tool_io import ResearchBand, ResearchOut
from app.core.llm import LLMClient
from app.tools import events, research

PAGE = ("# Malaysia trip cost\n![logo](https://x.test/a.png)\nFlights from Bangalore to Kuala Lumpur cost "
        "[from Rs 16,000](https://x.test/f) return.\nHostels Rs 1,500 a night.\n---\nhttps://tracker.test/x\n")


def test_clean_drops_images_and_links_but_keeps_words():
    out = research.clean(PAGE)
    assert "from Rs 16,000" in out and "logo" not in out and "https://" not in out and "---" not in out


def test_trip_queries_need_a_trip_away():
    p = Preferences(city="Kuala Lumpur", plan_type="trip_away", days=7, date="2027-02-06", request="x")
    q = research.trip_queries(p, "Bangalore", "Kuala Lumpur")
    assert len(q) == 3 and "Bangalore to Kuala Lumpur" in q[0] and "February 2027" in q[0]
    assert "per night" in q[1] and "Kuala Lumpur" in q[1]
    assert research.is_itinerary(q[2]) and "7 day" in q[2]   # one itinerary query per city
    p2 = Preferences(city="Paris", route=["Amsterdam", "Prague", "Vienna", "Berlin"], plan_type="trip_away", days=14)
    q2 = research.trip_queries(p2, "Delhi", "Paris")
    assert len(q2) == research.MAX_QUERIES and sum(map(research.is_itinerary, q2)) == research.MAX_QUERIES - 2
    assert research.trip_queries(Preferences(city="Bangalore", plan_type="outing"), "", "Bangalore") == []
    p.travel_queries = ["bangalore to kuala lumpur flights february"]
    q = research.trip_queries(p, "Bangalore", "Kuala Lumpur")
    assert q[0] == p.travel_queries[0] and "per night" in q[1]


def test_scrape_search_asks_firecrawl_to_scrape_every_result():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"data": {"web": [
            {"title": "Trip cost", "url": "https://a.test/cost", "markdown": PAGE},
            {"title": "Empty", "url": "https://b.test/x", "markdown": ""}]}})
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pages = asyncio.run(research.scrape_search("kl trip cost unique-1", "k", http))
    assert seen["scrapeOptions"]["formats"] == ["markdown"]
    assert [p["url"] for p in pages] == ["https://a.test/cost"]


def test_summary_keeps_only_facts_from_pages_it_was_given():
    answer = {"summary": "About 50k for a week.",
              "facts": [{"text": "Return flights from 16,000", "url": "https://a.test/cost"},
                        {"text": "Made up", "url": "https://elsewhere.test/"}],
              "fares": [{"mode": "flight", "low": 16000, "currency": "INR", "one_way": False, "url": "https://a.test/cost"}],
              "stay_per_night": {"low": 1500, "high": 2000, "currency": "INR", "url": "https://nowhere.test/"}}

    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})
    llm = LLMClient("https://llm.test/v1", "m", "k", transport=httpx.MockTransport(handler))
    pages = [{"title": "Trip cost", "url": "https://a.test/cost", "markdown": PAGE}]
    out = asyncio.run(research.summarise(llm, Preferences(city="Kuala Lumpur", request="unique-2"), pages, "Bangalore",
                                         "Kuala Lumpur"))
    assert [f.url for f in out.facts] == ["https://a.test/cost"]
    assert out.stay_per_night is None and out.sources == ["https://a.test/cost"]
    text = research.as_context(out)
    assert "16,000 INR" in text and "https://a.test/cost" in text


def test_fares_from_pages_are_used_only_near_the_estimate():
    out = ResearchOut(fares=[{"mode": "flight", "low": 16000, "high": 22000, "currency": "INR", "one_way": False,
                              "url": "https://a.test/"}])
    assert research.fare_check(out, "flight", "INR", 7000, 13000) == (8000, 11000, "https://a.test/")
    assert research.fare_check(out, "flight", "INR", 30000, 40000) is None      # far off: keep our estimate
    assert research.fare_check(out, "train", "INR", 7000, 13000) is None
    assert research.band_check(ResearchBand(low=1500, high=2000, currency="INR"), "INR", 1800) == 1750
    assert research.band_check(ResearchBand(low=1500, high=2000, currency="USD"), "INR", 1800) is None


def test_travel_pages_are_never_event_stops():
    assert events.is_travel_page("Cheap Flights from Bangalore to Kuala Lumpur", "https://www.ixigo.com/x")
    assert events.is_travel_page("Kuala Lumpur Hotels", "https://example.test/")
    assert not events.is_travel_page("Jazz night at the Humming Tree", "https://district.in/x")


def test_web_itinerary_places_become_candidates_for_their_city():
    from app.contracts.tool_io import WebPlacesOut
    out = WebPlacesOut.model_validate({"summary": "Paris in two days: Louvre, Marais, Montmartre.", "places": [
        {"name": "Louvre Museum", "city": "Paris", "kind": "museum", "url": "https://example.com/paris"},
        {"name": "Hamptons Trek", "city": "Paris", "kind": "trek", "url": "https://example.com/paris"},
        {"name": "Rijksmuseum", "city": "Amsterdam", "kind": "museum", "url": "https://example.com/ams"}]})
    rows = research.web_place_candidates(out, "Paris", "EUR", set())
    assert [r.name for r in rows] == ["Louvre Museum", "Hamptons Trek"]
    assert all(r.source == "web" and r.lat is None and r.url for r in rows)
    assert rows[1].duration_min >= 300 and rows[0].category == "museum"
    assert research.places_by_city(out, ["Amsterdam"]) == {"Amsterdam": ["Rijksmuseum"]}
    text = research.itinerary_context(out)
    assert "Louvre Museum" in text and "Montmartre" in text
