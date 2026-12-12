"""Settings come from environment variables only. No database, no other service to set up."""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    llm_base_url: str
    llm_model: str
    llm_api_key: str
    llm_timeout: float
    search_api_key: str
    firecrawl_api_key: str
    rate_limit_per_minute: int

    @property
    def llm_ready(self) -> bool:
        return bool(self.llm_model and self.llm_api_key)


def load_settings() -> Settings:
    return Settings(
        llm_base_url=os.getenv("LLM_BASE_URL", "https://api.together.ai/v1").strip(),
        llm_model=os.getenv("LLM_MODEL", "").strip(),
        llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
        llm_timeout=float(os.getenv("LLM_TIMEOUT_SECONDS", "25") or 25),
        search_api_key=os.getenv("SEARCH_API_KEY", "").strip(),
        firecrawl_api_key=os.getenv("FIRECRAWL_API_KEY", "").strip(),
        rate_limit_per_minute=int(os.getenv("RATE_LIMIT_PER_MINUTE", "8") or 8),
    )
