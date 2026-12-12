"""HTTP layer: one streaming endpoint for plans, a health check, and the page itself."""

import json
import logging
import time
from collections import defaultdict, deque
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app import agent
from app.config import load_settings
from app.llm import LLMClient
from app.schemas import PlanRequest

logging.basicConfig(level=logging.INFO)
PUBLIC_DIR = Path(__file__).resolve().parent.parent / "public"

app = FastAPI(title="Saturday Planner", docs_url=None, redoc_url=None)
_hits: dict[str, deque] = defaultdict(deque)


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
    return {"ok": True, "model_configured": settings.llm_ready, "model": settings.llm_model or None,
            "event_search": "firecrawl" if settings.firecrawl_api_key else
            "tavily" if settings.search_api_key else "keyless"}


@app.get("/api/diag")
async def diag(request: Request) -> dict:
    """Runs each data tool once for Bangalore and reports what answered. No secrets in the output."""
    from app.tools import events, places, weather
    settings = load_settings()
    ip = (request.headers.get("x-forwarded-for") or "?").split(",")[0].strip()
    if _limited("diag:" + ip, 3):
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
        day = weather.plan_date(5.5)
        await probe("weather", weather.saturday_forecast(12.9716, 77.5946, day, http))
        await probe("overpass", places.osm_places(12.9716, 77.5946, ["walks", "music"], True, "INR", http))
        query, _ = places._query(12.9716, 77.5946, 3000, ["walks"], False)
        for url in places.OVERPASS:
            t = time.perf_counter()
            try:
                r = await http.post(url, data={"data": query}, headers={"User-Agent": places.USER_AGENT}, timeout=12)
                out[url] = {"status": r.status_code, "ms": int((time.perf_counter() - t) * 1000),
                            "type": r.headers.get("content-type"), "head": r.text[:200]}
            except Exception as exc:
                out[url] = {"error": repr(exc)[:200]}
        await probe("events", events.search_events("Bangalore", ["music"], day.isoformat(), "INR", [],
                                                   settings.firecrawl_api_key, settings.search_api_key, http))
    return out


@app.post("/api/plan")
async def plan(req: PlanRequest, request: Request):
    settings = load_settings()
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")).split(",")[0]
    if _limited(ip.strip(), settings.rate_limit_per_minute):
        return JSONResponse({"error": "Too many plans in a minute. Try again shortly."}, status_code=429)
    if not (req.text.strip() or req.city or req.interests or req.mood or req.answers):
        return JSONResponse({"error": "Tell me a little about your Saturday first."}, status_code=400)

    async def stream():
        http = httpx.AsyncClient(follow_redirects=True)
        llm = LLMClient(settings.llm_base_url, settings.llm_model, settings.llm_api_key,
                        settings.llm_timeout) if settings.llm_ready else None
        try:
            async for event in agent.run(req, settings, http, llm):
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
