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
