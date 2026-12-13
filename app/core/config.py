"""Settings come from environment variables only. No database, no other service to set up.

Every limit that changes cost, speed or behaviour is a variable, so it can be tuned in Vercel without a deploy
of new code.
"""

import os
from dataclasses import dataclass


def env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    app_name: str
    llm_base_url: str
    llm_model: str
    preferences_model: str
    planner_model: str
    writer_model: str
    llm_api_key: str
    llm_timeout: float
    router_max_tokens: int
    compose_max_tokens: int
    max_revisions: int
    planner_max_steps: int
    planner_max_tools: int
    planner_retries: int
    preferences_retries: int
    writer_retries: int
    preferences_max_tools: int
    writer_max_tools: int
    web_searches_per_plan: int
    web_results_per_search: int
    add_places_per_plan: int
    nearby_max_km: float
    plan_options: int
    max_nudges: int
    planner_seconds: float
    writer_seconds: float
    writer_max_tokens: int
    total_seconds: float
    history_window: int
    search_api_key: str
    firecrawl_api_key: str
    places_radius_m: int
    places_timeout_s: float
    events_timeout_s: float
    events_soft_deadline_s: float
    web_search_timeout_s: float
    rate_limit_per_minute: int
    rate_limit_per_day: int
    preferences_effort: str
    planner_effort: str
    writer_effort: str
    planner_reasoning_tokens: int
    writer_reasoning_tokens: int
    redis_url: str

    @property
    def layer_efforts(self) -> dict[str, str]:
        return {"preferences": self.preferences_effort, "planner": self.planner_effort, "writer": self.writer_effort}

    @property
    def layer_reasoning_tokens(self) -> dict[str, int]:
        return {"planner": self.planner_reasoning_tokens, "writer": self.writer_reasoning_tokens}

    @property
    def layer_tool_caps(self) -> dict[str, int]:
        """The most tool calls each layer may make in one request. A ceiling, not a target."""
        return {"preferences": self.preferences_max_tools, "planner": self.planner_max_tools,
                "writer": self.writer_max_tools}

    @property
    def layer_models(self) -> dict[str, str]:
        """Which model each layer uses; a layer without its own setting uses LLM_MODEL."""
        return {"preferences": self.preferences_model or self.llm_model, "planner": self.planner_model or self.llm_model,
                "writer": self.writer_model or self.llm_model}

    @property
    def layer_retries(self) -> dict[str, int]:
        """How many more tries each layer gets after a failed call or a broken answer (3 at most)."""
        return {"preferences": self.preferences_retries, "planner": self.planner_retries,
                "writer": self.writer_retries}

    @property
    def llm_ready(self) -> bool:
        return bool(self.llm_model and self.llm_api_key)


def load_settings() -> Settings:
    return Settings(
        app_name=os.getenv("APP_NAME", "Saunter").strip() or "Saunter",
        llm_base_url=os.getenv("LLM_BASE_URL", "https://api.together.ai/v1").strip(),
        llm_model=os.getenv("LLM_MODEL", "").strip(),
        preferences_model=os.getenv("PREFERENCES_LLM_MODEL", "").strip(),
        planner_model=os.getenv("PLANNER_LLM_MODEL", "").strip(),
        writer_model=os.getenv("WRITER_LLM_MODEL", "").strip(),
        llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
        llm_timeout=env_float("LLM_TIMEOUT_SECONDS", 25),
        router_max_tokens=env_int("LLM_MAX_TOKENS_ROUTER", 700),
        compose_max_tokens=env_int("LLM_MAX_TOKENS_COMPOSE", 1800),
        max_revisions=env_int("MAX_REVISIONS", 2),
        planner_max_steps=env_int("PLANNER_MAX_STEPS", 13),
        planner_max_tools=env_int("PLANNER_MAX_TOOLS", 10),
        planner_retries=max(0, min(3, env_int("PLANNER_RETRIES", 2))),
        preferences_retries=max(0, min(3, env_int("PREFERENCES_RETRIES", 2))),
        writer_retries=max(0, min(3, env_int("WRITER_RETRIES", 2))),
        preferences_max_tools=env_int("PREFERENCES_MAX_TOOLS", 10),
        writer_max_tools=env_int("WRITER_MAX_TOOLS", 10),
        web_searches_per_plan=env_int("WEB_SEARCHES_PER_PLAN", 3),
        web_results_per_search=env_int("WEB_RESULTS_PER_SEARCH", 2),
        add_places_per_plan=env_int("ADD_PLACES_PER_PLAN", 5),
        nearby_max_km=env_float("NEARBY_MAX_KM", 15),
        plan_options=max(1, min(3, env_int("PLAN_OPTIONS", 3))),
        max_nudges=max(0, min(3, env_int("MAX_NUDGES", 2))),
        planner_seconds=env_float("PLANNER_SECONDS", 150),
        writer_seconds=env_float("WRITER_SECONDS", 45),
        writer_max_tokens=env_int("WRITER_MAX_TOKENS", 1400),
        total_seconds=env_float("TOTAL_SECONDS", 240),
        history_window=env_int("HISTORY_WINDOW", 3),
        search_api_key=os.getenv("SEARCH_API_KEY", "").strip(),
        firecrawl_api_key=os.getenv("FIRECRAWL_API_KEY", "").strip(),
        places_radius_m=env_int("PLACES_RADIUS_M", 3500),
        places_timeout_s=env_float("PLACES_TIMEOUT_S", 9),
        events_timeout_s=env_float("EVENTS_TIMEOUT_S", 14),
        events_soft_deadline_s=env_float("EVENTS_SOFT_DEADLINE_S", 11),
        # one planner web search (Firecrawl search and page reads), 5 to 60 seconds
        web_search_timeout_s=min(60.0, max(5.0, env_float("WEB_SEARCH_TIMEOUT_S", 60))),
        rate_limit_per_minute=env_int("RATE_LIMIT_PER_MINUTE", 10),
        rate_limit_per_day=env_int("RATE_LIMIT_PER_DAY", 100),
        preferences_effort=os.getenv("PREFERENCES_REASONING_EFFORT", "low").strip().lower(),
        planner_effort=os.getenv("PLANNER_REASONING_EFFORT", "medium").strip().lower(),
        writer_effort=os.getenv("WRITER_REASONING_EFFORT", "medium").strip().lower(),
        planner_reasoning_tokens=env_int("PLANNER_REASONING_TOKENS", 1500),
        writer_reasoning_tokens=env_int("WRITER_REASONING_TOKENS", 800),
        redis_url=os.getenv("REDIS_URL", "").strip(),
    )
