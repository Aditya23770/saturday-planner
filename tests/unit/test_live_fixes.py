"""Fixes found while testing on production: a summary that writes facts as strings, and later days of a trip."""
from app.contracts.models import Plan, Preferences, Stop
from app.contracts.tool_io import ResearchOut
from app.orchestrator.agent import _day_summary


def test_research_facts_written_as_strings_are_kept_with_their_page():
    out = ResearchOut.model_validate({
        "summary": "Trains are the cheapest way.",
        "facts": ["Sleeper train Bangalore to Goa about 800 INR (https://example.com/train)",
                  "A line with no page", {"text": "Guest houses from 1500 a night", "url": "https://example.com/stay"}],
        "fares": [{"mode": "train", "low": 800, "currency": "INR", "url": "https://example.com/train"}, "odd"],
    })
    assert [f.url for f in out.facts] == ["https://example.com/train", "https://example.com/stay"]
    assert out.facts[0].text.startswith("Sleeper train")
    assert len(out.fares) == 1


def test_later_day_summary_reads_as_a_sentence():
    stops = [Stop(candidate_id="a", start="10:00", end="11:00", title="Panjim view point", category="viewpoint", area="Altinho"),
             Stop(candidate_id="b", start="11:10", end="12:10", title="Aunty Maria", category="cafe", area="Fontainhas", cost=350),
             Stop(candidate_id="c", start="12:20", end="13:20", title="Kegdole Beach", category="beach", area="Reis Magos")]
    text = _day_summary(Plan(stops=stops), Preferences(vegetarian=True))
    assert text == ("Starts at Panjim view point in Altinho, then a vegetarian-friendly cafe stop, "
                    "and ends at Kegdole Beach in Reis Magos.")
    assert " then ".join(s.title for s in stops) not in text


def test_rupee_signs_and_mode_words_are_normalised():
    out = ResearchOut.model_validate({
        "fares": [{"mode": "Sleeper train", "low": 800, "high": 1600, "currency": "Rs.", "url": "https://example.com/t"},
                  {"mode": "Flights", "low": 3500, "currency": "₹", "url": "https://example.com/f"}],
        "stay_per_night": {"low": 1200, "high": 2500, "currency": "₹", "url": "https://example.com/s"},
    })
    assert [(f.mode, f.currency) for f in out.fares] == [("train", "INR"), ("flight", "INR")]
    assert out.stay_per_night.currency == "INR"


def test_several_from_prices_for_one_mode_make_a_range():
    from app.tools import research
    out = ResearchOut.model_validate({"fares": [
        {"mode": "flight", "low": 4999, "currency": "INR", "url": "https://example.com/a"},
        {"mode": "flight", "low": 3486, "currency": "INR", "url": "https://example.com/a"},
        {"mode": "flight", "low": 2500, "currency": "INR", "url": "https://example.com/b"}]})
    assert research.fare_check(out, "flight", "INR", 4210, 7020)[:2] == (2500, 4999)
    assert research.fare_check(out, "train", "INR", 1640, 2220) is None


def test_a_stay_band_in_dollars_is_converted_for_a_rupee_trip():
    from app.tools import research
    out = ResearchOut.model_validate({"stay_per_night": {"low": 27, "high": 75, "currency": "USD",
                                                         "url": "https://example.com/s"}})
    assert research.band_check(out.stay_per_night, "INR", 2200, prefer_low=True) == 27 * 85
    assert research.band_check(out.stay_per_night, "INR", 2200) == 51 * 85
    assert research.band_check(out.stay_per_night, "XXX", 2200) is None
