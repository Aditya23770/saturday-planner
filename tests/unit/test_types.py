"""A type check for the one kind of bug that crashed a plan on 13 Dec: code reading or writing a field that a model
does not have (prefs.area before Preferences had it), or passing a model a keyword it does not take.

The whole app is checked with pyright, but only these two findings fail the test, and only on the app's own data
models, so loosely typed values elsewhere (a dict from a cache, a result of gather) do not add noise. Skipped when
pyright is not installed.
"""

import inspect
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from pydantic import BaseModel

from app import contracts
from app.contracts import models, tool_io

ROOT = Path(__file__).resolve().parents[2]


def _model_names() -> set[str]:
    names = set()
    for module in (contracts, models, tool_io):
        names |= {n for n, c in inspect.getmembers(module, inspect.isclass) if issubclass(c, BaseModel)}
    return names


def _pyright() -> str | None:
    return shutil.which("pyright") or (str(Path.home() / ".local/bin/pyright")
                                       if (Path.home() / ".local/bin/pyright").exists() else None)


@pytest.mark.skipif(_pyright() is None, reason="pyright is not installed")
def test_no_code_uses_a_field_or_keyword_a_model_does_not_have():
    out = subprocess.run([_pyright(), "--outputjson", "app"], cwd=ROOT, capture_output=True, text=True, timeout=300)
    report = json.loads(out.stdout)
    names = _model_names()
    bad = []
    for d in report.get("generalDiagnostics", []):
        msg = d.get("message", "")
        on_model = re.search(r'for class "(\w+)"', msg)
        unknown = re.search(r'Attribute "\w+" is unknown', msg)
        if d.get("rule") == "reportAttributeAccessIssue" and unknown and on_model and on_model.group(1) in names:
            bad.append(d)
        elif d.get("rule") == "reportCallIssue" and msg.startswith("No parameter named"):
            bad.append(d)
    assert not bad, "\n".join(f"{Path(d['file']).relative_to(ROOT)}:{d['range']['start']['line'] + 1}: "
                              f"{d['message'].splitlines()[0]}" for d in bad)
