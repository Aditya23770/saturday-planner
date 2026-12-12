"""A small client for any OpenAI-compatible chat API (Together AI by default).

Three habits keep it cheap and quick:
- system prompts are static, so the provider's prefix cache can reuse them across requests;
- JSON mode and low reasoning effort are asked for, and dropped once if the model rejects them;
- every call has a hard timeout, and the caller always has a non-model fallback.
"""

import json
import logging
import re
import time
from dataclasses import dataclass, field

import httpx

logger = logging.getLogger(__name__)

_THINK = re.compile(r"<think>.*?</think>", re.S)
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.M)


class LLMError(Exception):
    """The model could not give a usable answer. Callers fall back to rules."""


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    ms: int = 0
    per_call: list[dict] = field(default_factory=list)


def extract_json(text: str) -> dict:
    """Models sometimes wrap JSON in thinking tags, code fences or a sentence. Find the object."""
    text = _THINK.sub("", text or "").strip()
    text = _FENCE.sub("", text).strip()
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            return value
    except ValueError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            value = json.loads(text[start:end + 1])
            if isinstance(value, dict):
                return value
        except ValueError:
            pass
    raise LLMError("The model did not return JSON.")


class LLMClient:
    def __init__(self, base_url: str, model: str, api_key: str, timeout: float = 25.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.model = model
        self.usage = Usage()
        self._timeout = timeout
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
            transport=transport,
        )

    async def chat_json(self, system: str, user: str, max_tokens: int = 700, temperature: float = 0.3,
                        label: str = "") -> dict:
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "max_tokens": max_tokens,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
            "reasoning_effort": "low",
        }
        started = time.perf_counter()
        try:
            response = await self._http.post("/chat/completions", json=body)
            if response.status_code == 400:
                # Some models reject JSON mode or reasoning effort. The prompt still asks for JSON.
                body.pop("response_format", None)
                body.pop("reasoning_effort", None)
                response = await self._http.post("/chat/completions", json=body)
        except httpx.HTTPError as exc:
            raise LLMError(f"Model could not be reached ({exc.__class__.__name__}).") from exc
        ms = int((time.perf_counter() - started) * 1000)
        if response.status_code == 429:
            raise LLMError("The model is rate limited right now.")
        if response.status_code >= 400:
            raise LLMError(f"Model returned HTTP {response.status_code}.")
        try:
            data = response.json()
            message = data["choices"][0]["message"]
            content = message.get("content") or ""
        except (ValueError, KeyError, IndexError) as exc:
            raise LLMError("Model reply was malformed.") from exc
        usage = data.get("usage") or {}
        details = usage.get("prompt_tokens_details") or {}
        cached = int(details.get("cached_tokens") or usage.get("cached_tokens") or 0)
        self.usage.calls += 1
        self.usage.input_tokens += int(usage.get("prompt_tokens") or 0)
        self.usage.output_tokens += int(usage.get("completion_tokens") or 0)
        self.usage.cached_tokens += cached
        self.usage.ms += ms
        self.usage.per_call.append({"label": label, "ms": ms,
                                    "in": usage.get("prompt_tokens"), "out": usage.get("completion_tokens")})
        return extract_json(content)

    async def aclose(self) -> None:
        await self._http.aclose()
