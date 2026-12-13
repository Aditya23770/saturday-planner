"""Each model layer's prompt shows its output contract with an example, and the example fits the contract."""
import json
import re

from app import prompts
from app.agents import writer
from app.contracts.tool_io import ComposeOut, RouterOut, WriterOut


def _example(text: str, start: str, end: str) -> str:
    return text.split(start, 1)[1].split(end, 1)[0]


def test_router_prompt_example_matches_the_contract():
    text = prompts.load("router")
    assert "Output contract: RouterOut" in text
    raw = "{" + _example(text.split("Output contract: RouterOut", 1)[1], "{", "\nTypes:")
    data = json.loads(raw)
    RouterOut.model_validate(data)
    assert set(data) == set(RouterOut.model_fields)   # every key in the contract, none extra


def test_planner_prompt_example_matches_the_contract():
    text = prompts.load("planner")
    assert "Output contract: ComposeOut" in text
    data = json.loads("{" + _example(text.split("Output contract: ComposeOut", 1)[1], "<final>{", "</final>"))
    out = ComposeOut.model_validate(data)
    assert out.options[0].stops and out.dropped


def test_writer_prompt_example_reads_into_the_contract():
    text = prompts.load("writer")
    assert "Output contract: WriterOut" in text
    example = text.split("Example output", 1)[1].split("\n", 1)[1]
    stream = writer.TagStream()
    parts = {"summary": "", "why": {}, "tradeoffs": "", "backup": ""}
    for field, sid, delta in list(stream.feed(example)) + list(stream.flush()):
        if field == "why":
            parts["why"][sid] = parts["why"].get(sid, "") + delta
        else:
            parts[field] += delta
    out = WriterOut.model_validate({"summary": parts["summary"], "why": parts["why"],
                                    "tradeoffs": [t for t in parts["tradeoffs"].split("\n") if t.strip()],
                                    "backup": parts["backup"]})
    assert out.summary and len(out.why) == 2 and out.backup
    assert re.search(r'<why id="osm-n123">', example)
