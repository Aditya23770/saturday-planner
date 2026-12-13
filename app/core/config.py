"""Settings come from environment variables only. No database, no other service to set up.

Every limit that changes cost, speed or behaviour is a variable, so it can be tuned in Vercel without a deploy
of new code.
"""

import os
from dataclasses import dataclass


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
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
    rate_limit_per_minute: int
    rate_limit_per_day: int

    @property
    def layer_models(self) -> dict[str, str]:
        """Which model each layer uses; a layer without its own setting uses LLM_MODEL."""
        return {"preferences": self.preferences_model or self.llm_model, "planner": self.planner_model or self.llm_model,
                "writer": self.writer_model or self.llm_model}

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
        llm_timeout=_float("LLM_TIMEOUT_SECONDS", 25),
        router_max_tokens=_int("LLM_MAX_TOKENS_ROUTER", 700),
        compose_max_tokens=_int("LLM_MAX_TOKENS_COMPOSE", 1800),
        max_revisions=_int("MAX_REVISIONS", 2),
        planner_max_steps=_int("PLANNER_MAX_STEPS", 11),
        planner_max_tools=_int("PLANNER_MAX_TOOLS", 8),
        planner_seconds=_float("PLANNER_SECONDS", 32),
        writer_seconds=_float("WRITER_SECONDS", 12),
        writer_max_tokens=_int("WRITER_MAX_TOKENS", 1400),
        total_seconds=_float("TOTAL_SECONDS", 55),
        history_window=_int("HISTORY_WINDOW", 2),
        search_api_key=os.getenv("SEARCH_API_KEY", "").strip(),
        firecrawl_api_key=os.getenv("FIRECRAWL_API_KEY", "").strip(),
        places_radius_m=_int("PLACES_RADIUS_M", 3500),
        places_timeout_s=_float("PLACES_TIMEOUT_S", 9),
        events_timeout_s=_float("EVENTS_TIMEOUT_S", 14),
        events_soft_deadline_s=_float("EVENTS_SOFT_DEADLINE_S", 11),
        rate_limit_per_minute=_int("RATE_LIMIT_PER_MINUTE", 10),
        rate_limit_per_day=_int("RATE_LIMIT_PER_DAY", 100),
    )
