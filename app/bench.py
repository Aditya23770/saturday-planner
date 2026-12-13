"""Model benchmark: runs golden cases with one layer's model swapped, and scores what that layer is for.

- preferences: the parsed entities against the golden 'expect' fields (fast: parseUserPreferences only)
- planner: a full run; did the model's plan survive the checker, cover the must-haves, and stay within the tool cap
- writer: a full run; did every stop get its words, with nothing cut off

Only reachable through /api/bench, which is off unless BENCH_TOKEN is set. Nothing here is used by a normal plan.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import date
from pathlib import Path

import httpx

from app.contracts import PlanRequest, Plan, Preferences
from app.core.config import Settings
from app.core.llm import LLMClient

GOLDEN = Path(__file__).parent / "data" / "golden.json"
LAYERS = ("preferences", "planner", "writer")


def cases(ids: list[str] | None = None) -> list[dict]:
    rows = json.loads(GOLDEN.read_text(encoding="utf-8"))["cases"]
    return [c for c in rows if not ids or c["id"] in ids]


def _client(settings: Settings, layer: str, model: str) -> LLMClient:
    models = dict(settings.layer_models)
    models[layer] = model
    return LLMClient(settings.llm_base_url, settings.llm_model, settings.llm_api_key, settings.llm_timeout,
                     models=models, retries=settings.layer_retries)


def score_prefs(prefs: Preferences, expect: dict) -> tuple[float, list[str]]:
    """Share of expected fields read right, and which ones were missed."""
    missed = []
    for key, want in expect.items():
        got = getattr(prefs, key, None)
        if key in ("interests", "must_include"):
            ok = set(want) <= set(got or [])
        elif key == "budget":
            ok = abs((got or 0) - want) <= max(1, want * 0.01) or prefs.currency != "INR"
        elif key in ("city", "origin", "occasion"):
            ok = str(want).lower() in str(got or "").lower()
        else:
            ok = got == want
        if not ok:
            missed.append(f"{key}: wanted {want}, got {got}")
    return 1 - len(missed) / max(1, len(expect)), missed


def _layer_usage(llm: LLMClient, layer: str) -> dict:
    rows = [r for r in llm.usage.per_call if llm.layer_of(r.get("label", "")) == layer]
    return {"calls": len(rows), "ms": sum(r.get("ms", 0) for r in rows),
            "in": sum(r.get("in") or 0 for r in rows), "out": sum(r.get("out") or 0 for r in rows)}


async def _prefs_case(case: dict, settings: Settings, model: str) -> dict:
    from app.tools.preferences import understand
    llm = _client(settings, "preferences", model)
    t0 = time.perf_counter()
    try:
        prefs, _questions, how, _route = await understand(PlanRequest(text=case["text"]), llm, date.today(),
                                                         settings.app_name, settings.history_window,
                                                         settings.router_max_tokens)
        score, missed = score_prefs(prefs, case["expect"])
        return {"id": case["id"], "score": round(score, 3), "by_model": how == "model", "missed": missed,
                "ms": int((time.perf_counter() - t0) * 1000), "usage": _layer_usage(llm, "preferences"),
                "retries": llm.usage.contract_retries}
    except Exception as exc:   # a model that fails is a result, not a crash
        return {"id": case["id"], "score": 0, "error": repr(exc)[:200], "ms": int((time.perf_counter() - t0) * 1000)}
    finally:
        await llm.aclose()


async def _full_case(case: dict, settings: Settings, layer: str, model: str, http: httpx.AsyncClient,
                     trace: bool = False) -> dict:
    from app.orchestrator import agent
    from app.tools import nudges
    llm = _client(settings, layer, model)
    t0 = time.perf_counter()
    plan_ev, story, errors, fallbacks, tools, steps = None, None, [], [], 0, []
    answers: dict[str, str] = {}
    try:
        for _attempt in range(2):   # a clarifying question is answered once with its first option, as a person would
            asked_now: list[dict] = []
            async for ev in agent.run(PlanRequest(text=case["text"], answers=answers), settings, http, llm, []):
                kind = ev.get("type")
                if kind == "plan":
                    plan_ev = ev
                elif kind == "story":
                    story = ev
                elif kind == "error":
                    errors.append(ev.get("message", ""))
                elif kind == "step":
                    if trace and ev.get("status") in ("done", "fallback", "error"):
                        steps.append(f"{ev.get('id')}|{ev.get('status')}|{ev.get('label', '')}|"
                                     f"{str(ev.get('detail', ''))[:220]}")
                    if ev.get("status") == "fallback":
                        fallbacks.append(ev.get("label", ""))
                    if str(ev.get("id", "")).startswith("tool") and ev.get("status") == "done":
                        tools += 1
                elif kind == "clarify":
                    asked_now = ev.get("questions") or []
            if plan_ev or not asked_now:
                break
            if answers:
                errors.append("asked again after its question was answered")
                break
            answers = {str(q.get("id", f"q{i}")): str((q.get("options") or ["2"])[0]) for i, q in enumerate(asked_now)}
    except Exception as exc:
        errors.append(repr(exc)[:200])
    finally:
        await llm.aclose()
    ms = int((time.perf_counter() - t0) * 1000)
    out = {"id": case["id"], "ms": ms, "errors": errors, "fallbacks": fallbacks, "usage": _layer_usage(llm, layer)}
    if answers:
        out["answered"] = answers
    if trace:
        out["trace"] = steps[-30:]
    if not plan_ev:
        return out | {"score": 0}
    plan = Plan.model_validate(plan_ev["plan"])
    prefs = Preferences.model_validate({k: v for k, v in (plan_ev.get("prefs") or {}).items()
                                        if k in Preferences.model_fields})
    hard = [i for i in plan.issues if i.severity == "error"]
    if layer == "planner":
        from app.contracts import Candidate
        by_id = {s.candidate_id: Candidate(id=s.candidate_id, name=s.title or s.candidate_id, kind="activity",
                                            category=s.category or "", tags=[]) for d in [plan] + plan.extra_days
                 for s in d.stops}
        missing = [m[0] for m in nudges._missing(plan, prefs, by_id)]
        wanted = case.get("cover") or []
        covered = [w for w in wanted if not any(w == m or w in m for m in missing)]
        parts = [plan.composed_by == "model", not hard, len(covered) == len(wanted), tools <= settings.planner_max_tools]
        if trace:
            out["stops_detail"] = [f"{s.start} {s.title} ({s.category})" for s in plan.stops]
        out |= {"by_model": plan.composed_by == "model", "hard_issues": [i.message for i in hard][:3],
                "covered": f"{len(covered)}/{len(wanted)}", "tool_calls": tools, "stops": len(plan.stops)}
    else:
        ids = [s.candidate_id for s in plan.stops]
        why = (story or {}).get("why") or {}
        written = [i for i in ids if (why.get(i) or "").strip()]
        complete = bool(story) and len(written) == len(ids) and bool((story or {}).get("summary"))
        parts = [bool(story), complete, not any("writer" in f.lower() for f in fallbacks)]
        out |= {"story": bool(story), "why_written": f"{len(written)}/{len(ids)}", "complete": complete}
    return out | {"score": round(sum(parts) / len(parts), 3)}


async def run(settings: Settings, layer: str, model: str, ids: list[str] | None = None,
              http: httpx.AsyncClient | None = None, trace: bool = False) -> dict:
    rows = cases(ids)
    t0 = time.perf_counter()
    if layer == "preferences":
        results = await asyncio.gather(*[_prefs_case(c, settings, model) for c in rows])
    else:
        own = http is None
        http = http or httpx.AsyncClient(follow_redirects=True)
        try:
            results = await asyncio.gather(*[_full_case(c, settings, layer, model, http, trace) for c in rows])
        finally:
            if own:
                await http.aclose()
    scores = [r.get("score", 0) for r in results]
    return {"layer": layer, "model": model, "cases": len(rows), "mean_score": round(sum(scores) / max(1, len(scores)), 3),
            "mean_ms": int(sum(r.get("ms", 0) for r in results) / max(1, len(results))),
            "wall_ms": int((time.perf_counter() - t0) * 1000), "results": results}
