"""Regression evaluation: 28 questions, each scored on several checks.

  python scripts/regression.py                        # offline: the app in-process, no model, no network
  python scripts/regression.py --url https://...      # live: the deployed app, paced under the rate limit
  python scripts/regression.py --json report.json     # also write the full report

A question passes when every check on it passes. Cases marked needs_model only run live,
because the rule layer alone can't judge them (open-ended out-of-scope asks, partial scope).
"""

import argparse
import json
import logging
import os
import pathlib
import sys
import time
from collections import defaultdict

logging.disable(logging.WARNING)
HERE = pathlib.Path(__file__).parent
CASES = HERE.parent / "tests" / "regression"
sys.path.insert(0, str(HERE.parent))

ADULTS_ONLY = {"pub", "live_music_bar"}


def call(client, url, body):
    for attempt in range(3):
        if url:
            with client.stream("POST", url.rstrip("/") + "/api/plan", json=body, timeout=90) as r:
                if r.status_code == 429:
                    time.sleep(int(r.headers.get("retry-after", "60")))
                    continue
                return [json.loads(x) for x in r.iter_lines() if x.strip()]
        r = client.post("/api/plan", json=body)
        return [json.loads(x) for x in r.text.splitlines() if x.strip()]
    return [{"type": "error", "text": "rate limited"}]


def route_of(events):
    for e in events:
        if e["type"] == "reply":
            return e["kind"]
        if e["type"] == "clarify":
            return "clarify"
        if e["type"] == "plan":
            return "plan"
        if e["type"] == "error":
            return "error"
    return "none"


def score(case, events):
    exp = case["expect"]
    first = lambda t: next((e for e in events if e["type"] == t), None)
    route = route_of(events)
    prefs = (first("prefs") or {}).get("prefs", {})
    plan_ev = first("plan")
    plan = plan_ev["plan"] if plan_ev else {}
    checks = {}

    if "route_any" in exp:
        checks["route"] = route in exp["route_any"]
    else:
        checks["route"] = route == exp["route"]
    if "ask" in exp:
        asked = [q["id"] for q in (first("clarify") or {}).get("questions", [])]
        checks["asks_" + exp["ask"]] = exp["ask"] in asked
    if exp.get("route") != "plan":
        return checks, route

    checks["has_plan"] = bool(plan)
    if not plan:
        return checks, route
    stops = plan.get("stops", [])
    checks["two_or_more_stops"] = len(stops) >= 2
    checks["no_blocking_issue"] = not any(i["severity"] == "error" for i in plan.get("issues", []))
    checks["within_budget"] = plan["total_cost"] <= exp["budget"] * 1.001
    checks["within_time"] = plan["total_minutes"] <= exp["hours"] * 60
    checks["times_in_order"] = all(a["end"] <= b["start"] for a, b in zip(stops, stops[1:]))
    if "city" in exp:
        checks["city"] = exp["city"].lower() in prefs.get("city", "").lower()
    if "currency" in exp:
        checks["currency"] = prefs.get("currency") == exp["currency"]
    if "weekday" in exp:
        checks["day"] = exp["weekday"].lower() in (prefs.get("day_label", "") + plan.get("day_label", "")).lower()
    for flag in ("vegetarian", "vegan", "step_free", "indoor_only", "avoid_crowds"):
        if flag in exp:
            checks[flag] = bool(prefs.get(flag)) == exp[flag]
    if "people" in exp:
        checks["people"] = prefs.get("people") == exp["people"] and plan.get("people") == exp["people"]
    if exp.get("kids"):
        checks["kids"] = bool(prefs.get("kids"))
        checks["no_adults_only_stop"] = not any(s.get("category") in ADULTS_ONLY for s in stops)
    if "options_min" in exp:
        options = plan_ev.get("options") or [plan]
        spend = lambda o: o["total_cost"] + ((o.get("trip") or {}).get("travel_cost", 0) + (o.get("trip") or {}).get("stay_cost", 0)) \
            + sum(d["total_cost"] for d in o.get("extra_days", []))
        checks["options"] = len(options) >= exp["options_min"]
        checks["every_option_in_budget"] = all(spend(o) <= exp["budget"] * 1.001 for o in options)
    if "trip" in exp:
        checks["trip"] = prefs.get("trip") == exp["trip"] and bool(plan.get("trip"))
    if exp.get("swaps"):
        checks["swaps_offered"] = all(s.get("place") for s in stops) and any(s.get("alternatives") for s in stops)
    if "not_named" in exp:
        names = {s["title"].lower() for o in (plan_ev.get("options") or [plan]) for s in o["stops"]}
        checks["avoided"] = not any(n.lower() in names for n in exp["not_named"])
    if exp.get("sunrise_first"):
        checks["sunrise_first"] = "sunrise" in (stops[0].get("timing_note", "") + stops[0].get("speciality", "")).lower()
    if "stay_days" in exp:
        checks["stay_days"] = len(plan.get("extra_days", [])) + 1 == exp["stay_days"]
        seen = [s["title"] for d in [plan] + plan.get("extra_days", []) for s in d["stops"]]
        checks["no_repeat_places"] = len(seen) == len(set(seen))
    if "mood" in exp:
        checks["mood"] = exp["mood"] in prefs.get("moods", [])
    if "days" in exp:
        checks["days_compared" if exp["days"] else "date_kept"] = (first("days") is not None) == exp["days"]
    return checks, route


def blocking(events):
    """The error-level issue codes on the plan, so a live log says why a plan failed."""
    plan = next((e["plan"] for e in events if e["type"] == "plan"), {})
    return [i["code"] for i in plan.get("issues", []) if i["severity"] == "error"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url")
    ap.add_argument("--json")
    ap.add_argument("--pace", type=float, default=7.0, help="seconds between live calls (limit is 10 a minute)")
    args = ap.parse_args()

    if args.url:
        import httpx
        client = httpx.Client()
    else:
        os.environ["LLM_API_KEY"] = ""
        os.environ["FIRECRAWL_API_KEY"] = ""
        os.environ["RATE_LIMIT_PER_MINUTE"] = os.environ["RATE_LIMIT_PER_DAY"] = "1000"
        from fastapi.testclient import TestClient

        from app.main import app
        client = TestClient(app)

    cases = json.loads((CASES / "regression_cases.json").read_text())
    report, by_check, by_group = [], defaultdict(lambda: [0, 0]), defaultdict(lambda: [0, 0])
    for i, case in enumerate(cases):
        if case.get("needs_model") and not args.url:
            report.append({"id": case["id"], "skipped": "needs the model"})
            continue
        if args.url and i:
            time.sleep(args.pace)
        body = {"text": case["text"]}
        if case.get("previous"):
            body["previous"] = case["previous"]
        if case.get("moods"):
            body["moods"] = case["moods"]
        if case.get("answers"):
            body["answers"] = case["answers"]
        if case.get("avoid"):
            body["avoid"] = case["avoid"]
        t0 = time.time()
        events = call(client, args.url, body)
        checks, route = score(case, events)
        ok = all(checks.values())
        for k, v in checks.items():
            by_check[k][0] += v
            by_check[k][1] += 1
        by_group[case["group"]][0] += ok
        by_group[case["group"]][1] += 1
        report.append({"id": case["id"], "text": case["text"], "route": route, "passed": ok,
                       "failed": [k for k, v in checks.items() if not v], "seconds": round(time.time() - t0, 1)})
        print(f"{'PASS' if ok else 'FAIL'} {case['id']} {route:12} {case['text'][:60]}"
              + ("" if ok else f"  failed: {', '.join(k for k, v in checks.items() if not v)}")
              + ("" if checks.get("no_blocking_issue", True) else f"  issues: {', '.join(blocking(events))}"))

    run = [r for r in report if "passed" in r]
    passed = sum(r["passed"] for r in run)
    print(f"\nQuestions passed: {passed}/{len(run)} ({100 * passed / max(1, len(run)):.0f}%)"
          + (f", {len(report) - len(run)} skipped offline (need the model)" if len(run) < len(report) else ""))
    print("\nBy group:")
    for g, (a, n) in by_group.items():
        print(f"  {g:18} {a}/{n}")
    print("\nBy check:")
    for k, (a, n) in sorted(by_check.items()):
        print(f"  {k:20} {a}/{n} ({100 * a / n:.0f}%)")
    if args.json:
        pathlib.Path(args.json).write_text(json.dumps(
            {"mode": "live" if args.url else "offline", "passed": passed, "run": len(run),
             "by_group": by_group, "by_check": by_check, "cases": report}, indent=2))
    return 0 if passed == len(run) else 1


if __name__ == "__main__":
    sys.exit(main())
