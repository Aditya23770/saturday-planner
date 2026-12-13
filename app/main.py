"""HTTP layer: one streaming endpoint for plans, a health check, and the page itself."""

import asyncio
import json
import logging
import os
import random
import time
from collections import defaultdict, deque
from datetime import date
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from app.contracts import (
    PageConfig,
    PlanRequest,
    Preferences,
    RecheckRequest,
    RescheduleRequest,
    check_event,
)
from app.core import ratelimit
from app.core.config import load_settings
from app.core.llm import LLMClient
from app.orchestrator import agent
from app.tools import planning, recheck

logger = logging.getLogger(__name__)

logging.basicConfig(level=logging.INFO)
PUBLIC_DIR = Path(__file__).resolve().parent.parent / "public"

app = FastAPI(title="Saunter", docs_url=None, redoc_url=None)
_hits: dict[str, deque] = defaultdict(deque)


def _client_ip(request: Request) -> str:
    """Vercel puts the caller's address first in x-forwarded-for; x-real-ip is the fallback."""
    raw = request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip") or (
        request.client.host if request.client else "?")
    return raw.split(",")[0].strip()



def _examples() -> list[str]:
    """Example prompts from public/config.json, shuffled, for help replies."""
    try:
        data = json.loads((PUBLIC_DIR / "config.json").read_text(encoding="utf-8"))
        items = [e.text for e in PageConfig.model_validate(data).examples]
    except (OSError, ValueError):   # ValidationError is a ValueError
        return []
    random.shuffle(items)
    return items


def _limited(ip: str, per_minute: int) -> bool:
    """A per-instance sliding window. Enough to stop a loop from burning the model budget."""
    now, window = time.time(), _hits[ip]
    while window and now - window[0] > 60:
        window.popleft()
    if len(window) >= per_minute:
        return True
    window.append(now)
    return False


@app.get("/api/health")
async def health() -> dict:
    settings = load_settings()
    return {"ok": True, "app": settings.app_name, "model_configured": settings.llm_ready, "model": settings.llm_model or None,
            "models": settings.layer_models if settings.llm_ready else None,
            "tool_caps": settings.layer_tool_caps,
            "event_search": "firecrawl" if settings.firecrawl_api_key else
            "tavily" if settings.search_api_key else "keyless"}


@app.get("/api/diag")
async def diag(request: Request) -> dict:
    """Runs each data tool once for Bangalore and reports what answered. Off unless DIAG=1 is set."""
    if os.getenv("DIAG") != "1":
        raise HTTPException(status_code=404)
    from app.tools import events, places, weather
    settings = load_settings()
    if _limited("diag:" + _client_ip(request), 3):
        return {"error": "rate limited"}
    out: dict = {}
    async with httpx.AsyncClient(follow_redirects=True) as http:
        async def probe(name, coro):
            t = time.perf_counter()
            try:
                value = await coro
                out[name] = {"ok": True, "ms": int((time.perf_counter() - t) * 1000), "n": len(value[0] if isinstance(value, tuple) else value.get("hours", []) if isinstance(value, dict) else value)}
            except Exception as exc:  # report, don't raise
                detail = getattr(getattr(exc, "response", None), "text", "")[:300]
                out[name] = {"ok": False, "ms": int((time.perf_counter() - t) * 1000), "error": repr(exc)[:300], "body": detail}
        from datetime import date, timedelta
        today = date.today()
        day = today + timedelta(days=(5 - today.weekday()) % 7)
        await probe("weather", weather.saturday_forecast(12.9716, 77.5946, day, http))
        await probe("overpass", places.osm_places(12.9716, 77.5946, ["walks", "music"], True, "INR", http,
                                                  settings.places_radius_m, settings.places_timeout_s))
        query, _ = places._query(12.9716, 77.5946, settings.places_radius_m, ["walks"], False)
        for url in places.OVERPASS:
            t = time.perf_counter()
            try:
                r = await http.post(url, data={"data": query}, headers={"User-Agent": places.USER_AGENT}, timeout=12)
                out[url] = {"status": r.status_code, "ms": int((time.perf_counter() - t) * 1000),
                            "type": r.headers.get("content-type"), "head": r.text[:200]}
            except Exception as exc:
                out[url] = {"error": repr(exc)[:200]}
        if request.query_params.get("events") == "1":  # costs search credits, so only on request
            await probe("events", events.search_events("Bangalore", ["music"], day.isoformat(), "INR", [],
                                                       settings.firecrawl_api_key, settings.search_api_key, http,
                                                       settings.events_timeout_s))
    return out


@app.get("/api/bench")
async def bench(request: Request) -> dict:
    """Model benchmark on the golden set: one layer, one model, some cases. Off unless BENCH_TOKEN is set, and
    then only for a request that carries that token. Turned off again after a benchmark run."""
    import hmac
    token = os.getenv("BENCH_TOKEN", "")
    given = request.query_params.get("token", "")
    if not token or not hmac.compare_digest(token, given):
        raise HTTPException(status_code=404)
    from app import bench as bench_tool
    settings = load_settings()
    layer, model = request.query_params.get("layer", ""), request.query_params.get("model", "").strip()
    if layer not in bench_tool.LAYERS or not model or not settings.llm_api_key:
        return {"error": "Give layer (preferences, planner or writer) and model."}
    ids = [i for i in request.query_params.get("cases", "").split(",") if i] or None
    trace = request.query_params.get("trace") == "1"
    return await bench_tool.run(settings, layer, model, ids, trace=trace)


async def _over_limit(request: Request) -> JSONResponse | None:
    """The per-IP limits every endpoint that does work shares."""
    settings = load_settings()
    async with httpx.AsyncClient() as http:
        hit = await ratelimit.check(_client_ip(request), settings.rate_limit_per_minute, settings.rate_limit_per_day, http)
    if hit == "minute":
        return JSONResponse({"error": "That's a lot of questions in a minute. Give it a moment and try again."},
                            status_code=429, headers={"Retry-After": "60"})
    if hit == "day":
        return JSONResponse({"error": "You've reached today's limit. Come back tomorrow for more plans."},
                            status_code=429)
    return None


@app.get("/api/moods")
async def moods_list() -> dict:
    """The moods the page offers as chips, from the same validated list the planner reads."""
    from app.tools import moods
    return {"moods": moods.public()}


@app.post("/api/reschedule")
async def reschedule(req: RescheduleRequest, request: Request):
    """Swap: re-time the stops as given, with travel, costs and checks. No model call."""
    if (limited := await _over_limit(request)) is not None:
        return limited
    try:
        prefs = Preferences.model_validate(req.prefs)
    except ValidationError:
        return JSONResponse({"error": "That plan can't be changed any more. Plan it again."}, status_code=422)
    plan = planning.reschedule(prefs, [(s.place, s.minutes, s.why) for s in req.stops], req.city,
                               [s.alternatives for s in req.stops])
    return {"plan": plan.model_dump()}


@app.post("/api/recheck")
async def recheck_plan(req: RecheckRequest, request: Request):
    """Check again: fresh weather and opening hours for a saved plan's day. No model call."""
    if (limited := await _over_limit(request)) is not None:
        return limited
    async with httpx.AsyncClient(follow_redirects=True) as http:
        return await recheck.recheck(req, http, date.today())


# seconds of silence on the stream before a small "ping" line goes out (a long model call sends nothing)
KEEPALIVE_SECONDS = max(2.0, float(os.getenv("KEEPALIVE_SECONDS", "10") or 10))


async def _keep_alive(events, every: float):
    """Pass events through as they come; yield None after each `every` seconds with nothing new.
    The next event is waited on as a task, so a ping never cancels the work in progress."""
    it = events.__aiter__()
    nxt = asyncio.ensure_future(it.__anext__())
    try:
        while True:
            done, _ = await asyncio.wait({nxt}, timeout=every)
            if not done:
                yield None
                continue
            try:
                event = nxt.result()
            except StopAsyncIteration:
                return
            yield event
            nxt = asyncio.ensure_future(it.__anext__())
    finally:
        if not nxt.done():
            nxt.cancel()


@app.post("/api/plan")
async def plan(req: PlanRequest, request: Request):
    settings = load_settings()
    if (limited := await _over_limit(request)) is not None:
        return limited
    if not req.has_input():
        return JSONResponse({"error": "Tell me a little about your day first."}, status_code=400)

    async def stream():
        http = httpx.AsyncClient(follow_redirects=True)
        llm = LLMClient(settings.llm_base_url, settings.llm_model, settings.llm_api_key,
                        settings.llm_timeout, models=settings.layer_models, retries=settings.layer_retries,
                        efforts=settings.layer_efforts, reasoning_tokens=settings.layer_reasoning_tokens) if settings.llm_ready else None
        try:
            async for event in _keep_alive(agent.run(req, settings, http, llm, _examples()), KEEPALIVE_SECONDS):
                if event is None:   # nothing new for a while: a small line, so the connection doesn't drop
                    yield '{"type":"ping"}\n'
                    continue
                try:
                    check_event(event)
                except ValidationError as exc:   # a broken event is a bug: log it loudly, still send it
                    logger.error("event contract broken: %s %s", event.get("type"), exc.errors()[:3])
                yield json.dumps(event, ensure_ascii=False) + "\n"
        except Exception:  # never leave the browser hanging on a half-finished stream
            logging.exception("plan failed")
            yield json.dumps({"type": "error", "message": "Something went wrong while planning. Please try again."}) + "\n"
        finally:
            await http.aclose()
            if llm:
                await llm.aclose()

    return StreamingResponse(stream(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


if PUBLIC_DIR.exists():
    # On Vercel, files in public/ are served by the CDN before this app sees the request.
    # Locally, this mount serves the same files.
    app.mount("/", StaticFiles(directory=PUBLIC_DIR, html=True), name="public")
