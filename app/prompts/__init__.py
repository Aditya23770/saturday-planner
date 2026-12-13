"""Every model prompt, one .txt file each. They never change between requests, so providers can cache them.

persona.txt   - who the assistant is (shared by every call)
router.txt    - parseUserPreferences: safety, scope, intent and the preference fields
pick.txt      - choosing places for a quick question
compose.txt   - the one-call planner used when the agent loop is off
planner.txt   - the planner agent's ReAct loop
writer.txt    - generateFinalPlan, the streamed write-up
"""

from functools import cache
from pathlib import Path

HERE = Path(__file__).resolve().parent


@cache
def load(name: str) -> str:
    return (HERE / f"{name}.txt").read_text(encoding="utf-8")
