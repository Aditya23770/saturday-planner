"""Shared fakes: every outside service (Overpass, Open-Meteo, search, the model) is answered locally."""

import json

import httpx
import pytest

OVERPASS_ELEMENTS = [
    {"type": "node", "id": 1, "lat": 12.9763, "lon": 77.5929,
     "tags": {"name": "Cubbon Park", "leisure": "park", "opening_hours": "06:00-18:00", "website": "https://x.test"}},
    {"type": "node", "id": 2, "lat": 12.9752, "lon": 77.6046, "tags": {"name": "Blossom Book House", "shop": "books"}},
    {"type": "node", "id": 3, "lat": 12.9740, "lon": 77.6010,
     "tags": {"name": "Green Leaf Cafe", "amenity": "cafe", "diet:vegetarian": "yes", "addr:street": "Church Street"}},
    {"type": "node", "id": 4, "lat": 12.9700, "lon": 77.6000,
     "tags": {"name": "Meat Palace", "amenity": "restaurant", "diet:vegetarian": "no"}},
    {"type": "way", "id": 5, "center": {"lat": 12.9611, "lon": 77.6387},
     "tags": {"name": "Domlur Music Hall", "amenity": "music_venue"}},
    {"type": "node", "id": 6, "lat": 12.9720, "lon": 77.5960, "tags": {"name": "Big Mall", "shop": "mall"}},
    {"type": "node", "id": 7, "lat": 12.9760, "lon": 77.6000,
     "tags": {"name": "Sattvik Kitchen", "amenity": "restaurant", "diet:vegetarian": "only"}},
]


def forecast(rain_hours=()):
    times = [f"2026-12-12T{h:02d}:00" for h in range(24)]
    return {"hourly": {"time": times, "temperature_2m": [22.0] * 24,
                       "precipitation_probability": [80 if h in rain_hours else 5 for h in range(24)],
                       "weather_code": [61 if h in rain_hours else 1 for h in range(24)]}}


def span_forecast(first, last, rain_days):
    from datetime import date, timedelta
    a, b = date.fromisoformat(first), date.fromisoformat(last)
    days = [a + timedelta(days=i) for i in range((b - a).days + 1)]
    times = [f"{d.isoformat()}T{h:02d}:00" for d in days for h in range(24)]
    wet = [d.isoformat() in rain_days for d in days for _ in range(24)]
    return {"hourly": {"time": times, "temperature_2m": [24.0] * len(times),
                       "precipitation_probability": [85 if w else 5 for w in wet],
                       "weather_code": [61 if w else 1 for w in wet]}}


class World:
    """Configurable fake internet."""

    def __init__(self):
        self.overpass_ok = True
        self.weather_ok = True
        self.rain_hours: tuple = ()
        self.search_ok = True
        self.rain_days: set = set()
        self.nominatim_pois: list[dict] = []
        self.calls: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.calls.append(host)
        if "overpass" in host:
            return httpx.Response(200, json={"elements": OVERPASS_ELEMENTS}) if self.overpass_ok else httpx.Response(504)
        if host == "api.open-meteo.com":
            if not self.weather_ok:
                return httpx.Response(500)
            first, last = request.url.params.get("start_date"), request.url.params.get("end_date")
            if first and last and first != last:
                return httpx.Response(200, json=span_forecast(first, last, self.rain_days))
            return httpx.Response(200, json=forecast(self.rain_hours))
        if host == "api.firecrawl.dev":
            if not self.search_ok:
                return httpx.Response(500)
            return httpx.Response(200, json={"success": True, "data": {"web": [
                {"title": "Acoustic evening at Domlur", "url": "https://allevents.in/bangalore/acoustic-1",
                 "description": "Sat 8 PM, unplugged set"}]}})
        if host == "nominatim.openstreetmap.org":
            if request.url.params.get("bounded") == "1":
                return httpx.Response(200, json=self.nominatim_pois)
            return httpx.Response(200, json=[{"lat": "15.0", "lon": "74.0"}])
        return httpx.Response(404)


class FakeLLM:
    """Plays the model. `parse` answers the extractor (parseUserPreferences); `replies` answer the planner in
    order (a dict is sent as bare JSON, which counts as a final plan; a str is sent as is, so a test can play
    tagged tool calls); `writer` is the writer agent's tagged text (None writes a default for each stop, False
    makes the writer fail). Streamed requests get server-sent events."""

    def __init__(self, parse=None, replies=None, fail=False, writer=None, stream=True):
        self.parse = parse or {}
        self.replies = list(replies or [])
        self.fail = fail
        self.writer = writer
        self.stream = stream
        self.seen: list[str] = []
        self.systems: list[str] = []
        self.bodies: list[dict] = []
        self.planner_seen: list[str] = []   # the last message of each planner turn

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        system = body["messages"][0]["content"]
        self.seen.append(body["messages"][-1]["content"])
        self.systems.append(system)
        if self.fail:
            return httpx.Response(503)
        if "You are the writer agent" in system:
            if self.writer is False:
                return httpx.Response(503)
            text = self.writer if isinstance(self.writer, str) else self.default_writer(body["messages"][-1]["content"])
            if body.get("stream") and self.stream:
                chunks = [text[i:i + 7] for i in range(0, len(text), 7)]
                sse = "".join(f"data: {json.dumps({'choices': [{'delta': {'content': c}}]})}\n\n" for c in chunks)
                sse += "data: " + json.dumps({"choices": [], "usage": {"prompt_tokens": 80, "completion_tokens": 40}})
                sse += "\n\ndata: [DONE]\n\n"
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())
            content = text
        elif "Read the latest user message" in system:
            # a list of router answers plays them in order (the last one repeats)
            parse = (self.parse.pop(0) if len(self.parse) > 1 else self.parse[0]) if isinstance(self.parse, list) else self.parse
            content = json.dumps(parse)
        else:
            self.planner_seen.append(body["messages"][-1]["content"])
            reply = self.replies.pop(0) if self.replies else {"stops": []}
            content = reply if isinstance(reply, str) else json.dumps(reply)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}],
                                         "usage": {"prompt_tokens": 100, "completion_tokens": 50}})

    @staticmethod
    def default_writer(context: str) -> str:
        import re
        ids = re.findall(r"^- \[([^\]]+)\]", context, re.M)
        return ("<summary>A slow, easy day that suits how you feel.</summary>"
                + "".join(f'<why id="{i}">This one fits you well.</why>' for i in ids)
                + "<tradeoffs>I kept it short.\nI chose quiet over famous.</tradeoffs><backup>Head indoors if it rains.</backup>")


@pytest.fixture
def world():
    from app.tools import events, explore, places
    places._CACHE.clear()
    events._CACHE.clear()
    explore._CACHE.clear()
    return World()


@pytest.fixture
def settings():
    from dataclasses import replace

    from app.core.config import load_settings
    return replace(load_settings(), llm_base_url="https://llm.test/v1", llm_model="test-model", llm_api_key="k",
                   llm_timeout=5, search_api_key="", firecrawl_api_key="fc", rate_limit_per_minute=100,
                   rate_limit_per_day=1000, places_timeout_s=3, events_timeout_s=3, events_soft_deadline_s=3)


@pytest.fixture(autouse=True)
def _reset_overpass_breaker():
    """The map-service breaker is module state; start every test with it closed."""
    from app.tools import places
    places._OVERPASS_DOWN_UNTIL = 0.0
    yield
    places._OVERPASS_DOWN_UNTIL = 0.0
