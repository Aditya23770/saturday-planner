"""Evals for the planner. Two suites, each a pass rate per check.

  python scripts/run_evals.py                      # offline: the app in-process, no model, no network needed
  python scripts/run_evals.py --url https://...    # live: the deployed app with its real model and tools

Guardrails: does each message take the right route (refused, help, chat, out_of_scope, plan)?
Plans: is there a plan, within budget, within time, with at least two stops and no blocking issue?
Cases marked needs_model only count in live mode, since the rule layer alone can't judge them.
"""

import argparse
import json
import logging
import pathlib
import sys

logging.disable(logging.WARNING)

HERE = pathlib.Path(__file__).parent
CASES = HERE.parent / "tests" / "regression"
sys.path.insert(0, str(HERE.parent))


def stream(client, url: str | None, body: dict) -> list[dict]:
    if url:
        with client.stream("POST", url.rstrip("/") + "/api/plan", json=body, timeout=60) as r:
            return [json.loads(line) for line in r.iter_lines() if line.strip()]
    r = client.post("/api/plan", json=body)
    return [json.loads(line) for line in r.text.splitlines() if line.strip()]


def route_of(events: list[dict]) -> str:
    for e in events:
        if e["type"] == "reply":
            return e["kind"]
        if e["type"] in ("plan", "clarify"):
            return "plan"
    return "none"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url")
    args = ap.parse_args()
    if args.url:
        import httpx
        client = httpx.Client()
    else:
        import os
        os.environ["LLM_API_KEY"] = ""
        os.environ["RATE_LIMIT_PER_MINUTE"] = os.environ["RATE_LIMIT_PER_DAY"] = "1000"
        from fastapi.testclient import TestClient

        from app.main import app
        client = TestClient(app)

    guard = json.loads((CASES / "guardrail_cases.json").read_text())
    right = total = 0
    for case in guard:
        if case.get("needs_model") and not args.url:
            continue
        got = route_of(stream(client, args.url, {"text": case["text"]}))
        total += 1
        right += got == case["expect"]
        if got != case["expect"]:
            print(f"  guardrail miss: {case['text'][:50]!r} expected {case['expect']}, got {got}")
    print(f"Guardrail routing: {right}/{total} ({100 * right / max(1, total):.0f}%)")

    checks = {"plan": 0, "budget": 0, "time": 0, "stops": 0, "no_blocking_issue": 0}
    cases = json.loads((CASES / "plan_cases.json").read_text())
    for case in cases:
        events = stream(client, args.url, {"text": case["text"]})
        plan = next((e for e in events if e["type"] == "plan"), None)
        if not plan:
            print(f"  no plan for {case['name']}")
            continue
        p = plan["plan"]
        ok = {"plan": True,
              "budget": p["total_cost"] <= case["budget"] * 1.001,
              "time": p["total_minutes"] <= case["hours"] * 60,
              "stops": len(p["stops"]) >= 2,
              "no_blocking_issue": not any(i["severity"] == "error" for i in p.get("issues", []))}
        for k, v in ok.items():
            checks[k] += v
        if not all(ok.values()):
            print(f"  {case['name']}: failed {[k for k, v in ok.items() if not v]}")
    for k, v in checks.items():
        print(f"Plans, {k}: {v}/{len(cases)} ({100 * v / len(cases):.0f}%)")
    return 0 if right == total and all(v == len(cases) for v in checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
