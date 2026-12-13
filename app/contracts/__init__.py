"""Every data shape in one place.

models.py   - the domain objects the pipeline passes around (request, preferences, candidates, stops, plan).
tool_io.py  - contracts at each boundary: model outputs, tool inputs and outputs, external API rows, stream events.

Import from here: `from app.contracts import Plan, ComposeOut`.
"""

from app.contracts.models import *  # noqa: F401,F403
from app.contracts.tool_io import *  # noqa: F401,F403
