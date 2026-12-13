"""A small client for any OpenAI-compatible chat API (Together AI by default).

Three habits keep it cheap and quick:
- system prompts are static, so the provider's prefix cache can reuse them across requests;
- JSON mode and low reasoning effort are asked for, and dropped once if the model rejects them;
- every call has a hard timeout, and the caller always has a non-model fallback.
"""

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field

import httpx
from pydantic import ValidationError

logger = logging.getLogger(__name__)

_THINK = re.compile(r"<think>.*?</think>", re.S)
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.M)


class LLMError(Exception):
    """The model could not give a usable answer. Callers fall back to rules."""


class BadJSON(LLMError):
    """The model answered, but not with a JSON object. Worth one more try."""


class _NoStream(Exception):
    """The provider answered without streaming. `raw` holds that answer, if any."""

    def __init__(self, raw: bytes = b"") -> None:
        super().__init__("no stream")
        self.raw = raw


class _Transient(LLMError):
    """A failure worth trying again: the provider was busy (429 or 5xx) or the connection dropped."""


MAX_RETRIES = 3   # no layer ever tries more than three times again, whatever the env says


class ContractError(LLMError):
    """The model's answer still broke its contract after the retries."""


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    ms: int = 0
    contract_retries: int = 0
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
    raise BadJSON("The model did not return JSON.")


class LLMClient:
    def __init__(self, base_url: str, model: str, api_key: str, timeout: float = 25.0,
                 transport: httpx.AsyncBaseTransport | None = None, models: dict[str, str] | None = None,
                 retries: dict[str, int] | None = None, efforts: dict[str, str] | None = None,
                 reasoning_tokens: dict[str, int] | None = None) -> None:
        self.model = model
        # reasoning effort per layer (low, medium, high); "low" where none is set
        self.efforts = {k: v for k, v in (efforts or {}).items() if v in ("low", "medium", "high")}
        # extra output room per layer for the model's thinking, added on top of the answer's own tokens when the
        # effort is above low, so a longer think never eats into the itinerary itself
        self.reasoning_tokens = {k: max(0, int(v)) for k, v in (reasoning_tokens or {}).items()}
        # one model per layer ("preferences", "planner", "writer"); a layer with none uses the default model
        self.models = {k: v for k, v in (models or {}).items() if v}
        # retries per layer, for a busy provider, a dropped connection or a broken contract (2 by default, 3 at most)
        self.retries = {k: max(0, min(MAX_RETRIES, int(v))) for k, v in (retries or {}).items()}
        self.usage = Usage()
        self._timeout = timeout
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
            transport=transport,
        )

    @staticmethod
    def layer_of(label: str) -> str:
        """Which layer a call belongs to, by its label: route is parseUserPreferences, write is the writer, and
        every other call (plan, revise, compose, pick_places) belongs to the planner."""
        return "preferences" if label.startswith("route") else "writer" if label.startswith("write") else "planner"

    def model_for(self, label: str) -> str:
        """The model for a call, by its label."""
        return self.models.get(self.layer_of(label)) or self.model

    def effort_for(self, label: str) -> str:
        """The reasoning effort for a call's layer (PREFERENCES_, PLANNER_, WRITER_REASONING_EFFORT)."""
        return self.efforts.get(self.layer_of(label), "low")

    def tokens_for(self, label: str, max_tokens: int, effort: str | None = None) -> int:
        """The answer's tokens plus the layer's thinking room when it reasons above low effort."""
        effort = effort or self.effort_for(label)
        return max_tokens + (self.reasoning_tokens.get(self.layer_of(label), 0) if effort != "low" else 0)

    def retries_for(self, label: str) -> int:
        """How many more tries a call's layer gets after a failure (PREFERENCES_RETRIES, PLANNER_RETRIES,
        WRITER_RETRIES; 2 by default, never more than 3)."""
        return self.retries.get(self.layer_of(label), 2)

    async def _post(self, body: dict, label: str, drop: tuple[str, ...]) -> httpx.Response:
        """POST a chat call. A 400 drops the optional settings once; a busy provider (429, 5xx) or a dropped
        connection is tried again, up to the layer's retries, with a short pause. A timeout is not retried:
        the request's own time budget is better spent on the rule fallback."""
        tries = self.retries_for(label)
        for attempt in range(tries + 1):
            try:
                response = await self._http.post("/chat/completions", json=body)
                if response.status_code == 400 and any(k in body for k in drop):
                    for key in drop:
                        body.pop(key, None)
                    response = await self._http.post("/chat/completions", json=body)
                if response.status_code == 429 or response.status_code >= 500:
                    raise _Transient("The model is rate limited right now." if response.status_code == 429
                                     else f"Model returned HTTP {response.status_code}.")
                return response
            except httpx.TimeoutException as exc:
                raise LLMError(f"Model could not be reached ({exc.__class__.__name__}).") from exc
            except (httpx.HTTPError, _Transient) as exc:
                if attempt >= tries:
                    if isinstance(exc, _Transient):
                        raise LLMError(str(exc)) from exc
                    raise LLMError(f"Model could not be reached ({exc.__class__.__name__}).") from exc
                logger.info("call %s failed (%s), retry %d of %d", label, exc, attempt + 1, tries)
                await asyncio.sleep(0.4 * (attempt + 1))
        raise LLMError("The model could not be reached.")   # not reached

    async def chat_json(self, system: str, user: str, max_tokens: int = 700, temperature: float = 0.3,
                        label: str = "") -> dict:
        body = {
            "model": self.model_for(label),
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "max_tokens": self.tokens_for(label, max_tokens),
            "temperature": temperature,
            "response_format": {"type": "json_object"},
            "reasoning_effort": self.effort_for(label),
        }
        started = time.perf_counter()
        # Some models reject JSON mode or reasoning effort; the prompt still asks for JSON.
        response = await self._post(body, label, ("response_format", "reasoning_effort"))
        ms = int((time.perf_counter() - started) * 1000)
        if response.status_code >= 400:
            raise LLMError(f"Model returned HTTP {response.status_code}.")
        try:
            from app.contracts import ChatResponse
            envelope = ChatResponse.model_validate(response.json())
            content = envelope.choices[0].message.get("content") or ""
        except (ValueError, ValidationError) as exc:   # not JSON, or not the chat completions shape
            raise LLMError("Model reply was malformed.") from exc
        usage = envelope.usage.model_dump(exclude_none=True) if envelope.usage else {}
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

    async def chat_contract(self, system: str, user: str, contract, max_tokens: int = 700,
                            temperature: float = 0.3, label: str = "", retries: int | None = None):
        """chat_json, held to a Pydantic contract. The prompt carries the contract's schema; an answer that is not
        JSON or breaks the contract goes back with the errors, at most `retries` more times (the layer's
        retries when not given). Returns the validated model."""
        from pydantic import ValidationError

        from app.contracts import errors_text, schema_text
        system = f"{system}\n\nYour answer must be one JSON object matching this JSON Schema exactly:\n{schema_text(contract)}"
        message, problem = user, ""
        retries = self.retries_for(label) if retries is None else max(0, min(MAX_RETRIES, retries))
        for attempt in range(retries + 1):
            try:
                data = await self.chat_json(system, message, max_tokens=max_tokens, temperature=temperature,
                                            label=label if attempt == 0 else f"{label}_fix{attempt}")
                return contract.model_validate(data)
            except BadJSON:
                problem, sent = "it was not a single JSON object", ""
            except ValidationError as exc:
                problem, sent = errors_text(exc), json.dumps(data, ensure_ascii=False)[:1500]
            if attempt < retries:
                self.usage.contract_retries += 1
                logger.info("contract %s broken (%s), retry %d", label, problem, attempt + 1)
                message = (f"{user}\n\nYour last answer broke the output contract: {problem}."
                           + (f"\nYour last answer: {sent}" if sent else "")
                           + "\nReturn the full JSON object again, fixed, matching the schema exactly.")
        raise ContractError(f"The model's answer broke its contract ({problem}).")

    def _record(self, usage: dict, ms: int, label: str) -> None:
        details = usage.get("prompt_tokens_details") or {}
        self.usage.calls += 1
        self.usage.input_tokens += int(usage.get("prompt_tokens") or 0)
        self.usage.output_tokens += int(usage.get("completion_tokens") or 0)
        self.usage.cached_tokens += int(details.get("cached_tokens") or usage.get("cached_tokens") or 0)
        self.usage.ms += ms
        self.usage.per_call.append({"label": label, "ms": ms,
                                    "in": usage.get("prompt_tokens"), "out": usage.get("completion_tokens")})

    async def chat_text(self, messages: list[dict], max_tokens: int = 700, temperature: float = 0.3,
                        label: str = "", effort: str | None = None) -> str:
        """A multi-turn call that returns plain text. Used by the planner agent, whose turns are tagged text
        (a tool call or a final answer) rather than one JSON object. Thinking tags are removed. effort, when
        given, replaces the layer's reasoning effort for this call (a simple request plans at low effort)."""
        effort = effort if effort in ("low", "medium", "high") else self.effort_for(label)
        body = {"model": self.model_for(label), "messages": messages,
                "max_tokens": self.tokens_for(label, max_tokens, effort),
                "temperature": temperature, "reasoning_effort": effort}
        started = time.perf_counter()
        response = await self._post(body, label, ("reasoning_effort",))
        ms = int((time.perf_counter() - started) * 1000)
        if response.status_code >= 400:
            raise LLMError(f"Model returned HTTP {response.status_code}.")
        try:
            from app.contracts import ChatResponse
            envelope = ChatResponse.model_validate(response.json())
            content = envelope.choices[0].message.get("content") or ""
        except (ValueError, ValidationError) as exc:
            raise LLMError("Model reply was malformed.") from exc
        self._record(envelope.usage.model_dump(exclude_none=True) if envelope.usage else {}, ms, label)
        return _THINK.sub("", content).strip()

    async def stream_text(self, messages: list[dict], max_tokens: int = 700, temperature: float = 0.5,
                          label: str = ""):
        """Yield the reply as it is written (server-sent events). If the provider will not stream, the whole
        reply comes back as one piece, so callers handle both the same way. A call that fails before any text
        arrives is tried again, up to the layer's retries; once text has reached the page it is not restarted."""
        tries = self.retries_for(label)
        for attempt in range(tries + 1):
            sent = False
            try:
                async for piece in self._stream_once(messages, max_tokens, temperature, label):
                    sent = True
                    yield piece
                return
            except _Transient as exc:
                if sent or attempt >= tries:
                    raise LLMError(str(exc)) from exc
                logger.info("stream %s failed (%s), retry %d of %d", label, exc, attempt + 1, tries)
                await asyncio.sleep(0.4 * (attempt + 1))

    async def _stream_once(self, messages: list[dict], max_tokens: int, temperature: float, label: str):
        body = {"model": self.model_for(label), "messages": messages, "max_tokens": self.tokens_for(label, max_tokens),
                "temperature": temperature, "reasoning_effort": self.effort_for(label), "stream": True, "stream_options": {"include_usage": True}}
        started = time.perf_counter()
        usage: dict = {}
        in_think = False
        try:
            async with self._http.stream("POST", "/chat/completions", json=body) as response:
                if response.status_code == 400:
                    await response.aread()
                    raise _NoStream()
                if response.status_code == 429:
                    raise _Transient("The model is rate limited right now.")
                if response.status_code >= 500:
                    raise _Transient(f"Model returned HTTP {response.status_code}.")
                if response.status_code >= 400:
                    raise LLMError(f"Model returned HTTP {response.status_code}.")
                if "text/event-stream" not in response.headers.get("content-type", ""):
                    raise _NoStream(await response.aread())
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    usage = chunk.get("usage") or usage
                    for choice in chunk.get("choices") or []:
                        piece = (choice.get("delta") or {}).get("content") or ""
                        # a reasoning model may think out loud first: drop anything inside <think>...</think>
                        if "<think>" in piece:
                            in_think, piece = True, piece.split("<think>")[0]
                        if in_think:
                            if "</think>" in piece:
                                in_think, piece = False, piece.split("</think>", 1)[1]
                            else:
                                continue
                        if piece:
                            yield piece
        except _NoStream as ns:
            text = ""
            if ns.raw:
                try:
                    text = json.loads(ns.raw)["choices"][0]["message"]["content"] or ""
                except (ValueError, KeyError, IndexError, TypeError):
                    text = ""
            if not text:
                body.pop("stream", None)
                body.pop("stream_options", None)
                text = await self.chat_text(body["messages"], max_tokens, temperature, label)
                yield text
                return
            self._record({}, int((time.perf_counter() - started) * 1000), label)
            yield _THINK.sub("", text).strip()
            return
        except httpx.TimeoutException as exc:
            raise LLMError(f"Model could not be reached ({exc.__class__.__name__}).") from exc
        except httpx.HTTPError as exc:
            raise _Transient(f"Model could not be reached ({exc.__class__.__name__}).") from exc
        self._record(usage, int((time.perf_counter() - started) * 1000), label)

    async def aclose(self) -> None:
        await self._http.aclose()
