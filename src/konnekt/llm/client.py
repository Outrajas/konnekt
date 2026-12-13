"""OpenAI-compatible JSON chat client with local rate and daily-use limits."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Literal, TypeVar

import httpx
from pydantic import BaseModel, ValidationError
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt
from tenacity.wait import wait_base

from konnekt import telemetry
from konnekt.config import Settings
from konnekt.db import connect, init_schema

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)
_LOCAL_LLM_LOCKS: dict[int, asyncio.Lock] = {}


class LLMNotConfigured(RuntimeError):
    """Raised when the base URL, API key, or model is missing."""


class LLMOutputError(RuntimeError):
    """Raised when the provider response cannot be validated after one repair."""


class _RetryableRequest(Exception):
    def __init__(self, message: str, delay_seconds: float) -> None:
        super().__init__(message)
        self.delay_seconds = delay_seconds


class _ProviderWait(wait_base):
    def __call__(self, retry_state) -> float:
        error = retry_state.outcome.exception() if retry_state.outcome else None
        return error.delay_seconds if isinstance(error, _RetryableRequest) else 0.0


class TokenBucket:
    def __init__(
        self,
        requests_per_minute: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.rate = max(1, requests_per_minute)
        self.capacity = float(self.rate)
        self.tokens = self.capacity
        self.clock = clock
        self.sleep = sleep
        self.updated_at = clock()
        self.lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self.lock:
            while True:
                now = self.clock()
                refill = (now - self.updated_at) * self.rate / 60
                self.tokens = min(self.capacity, self.tokens + refill)
                self.updated_at = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                await self.sleep((1 - self.tokens) * 60 / self.rate)


class LLMClient:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        utcnow: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.settings = settings or Settings()
        self.sleep = sleep
        self.utcnow = utcnow
        self._rotation_idx = 0
        self._response_cache: dict[tuple[str, str], str] = {}
        self.bucket = TokenBucket(
            self.settings.llm_requests_per_minute, clock=monotonic, sleep=sleep
        )

    def _configuration(self) -> tuple[str, str, str]:
        base = self.settings.llm_base_url
        key = self.settings.llm_api_key
        model = self.settings.llm_model
        is_local = bool(base and ("127.0.0.1" in base or "localhost" in base))
        if not base or not model or (not key and not is_local):
            raise LLMNotConfigured(
                "Set KONNEKT_LLM_BASE_URL, KONNEKT_LLM_API_KEY, and "
                "KONNEKT_LLM_MODEL to use the LLM."
            )
        secret = key.get_secret_value() if key else "local-ollama"
        return base.rstrip("/"), secret, model

    def _role_model(self, role: str) -> str | None:
        if role == "fast":
            return self.settings.llm_fast_model
        if role == "reasoning":
            return self.settings.llm_reasoning_model
        if role == "drafting":
            return self.settings.llm_draft_model
        return None

    def _local_model_sequence(self, role: str) -> list[str]:
        fast = self.settings.llm_fast_model
        reasoning = self.settings.llm_reasoning_model
        drafting = self.settings.llm_draft_model
        if role == "fast":
            tier_pool = [m for m in (fast, reasoning) if m]
            tail = [m for m in (drafting,) if m]
        elif role == "reasoning":
            tier_pool = [m for m in (reasoning, drafting) if m]
            tail = [m for m in (fast,) if m]
        elif role == "drafting":
            tier_pool = [m for m in (drafting, reasoning) if m]
            tail = [m for m in (fast,) if m]
        else:
            tier_pool = [m for m in (fast, reasoning, drafting) if m]
            tail = []
        if not tier_pool and self.settings.llm_model:
            tier_pool = [self.settings.llm_model]
        if getattr(self.settings, "llm_rotate", False) and len(tier_pool) > 1:
            shift = self._rotation_idx % len(tier_pool)
            self._rotation_idx += 1
            tier_pool = tier_pool[shift:] + tier_pool[:shift]
        if not getattr(self.settings, "llm_rotate", False):
            # Pin to 1 model in memory at a time (prefer explicit role model, else llm_model).
            role_model = self._role_model(role)
            pinned = role_model or self.settings.llm_model or fast or reasoning or drafting
            return [pinned] if pinned else []
        seen: list[str] = []
        for m in [*tier_pool, *tail]:
            if m and m not in seen:
                seen.append(m)
        return seen

    def _endpoints(self, role: str = "default") -> list[tuple[str, str, str]]:
        """Build endpoint chain: local intelligence/rotation models -> primary -> fallback."""
        endpoints: list[tuple[str, str, str]] = []
        local_base = getattr(self.settings, "llm_local_base_url", None)
        if local_base:
            for m in self._local_model_sequence(role):
                endpoints.append((local_base.rstrip("/"), "local-ollama", m))

        try:
            primary_base, primary_key, primary_model = self._configuration()
            is_local = "127.0.0.1" in primary_base or "localhost" in primary_base
            if is_local:
                for m in self._local_model_sequence(role) or [primary_model]:
                    entry = (primary_base, primary_key, m)
                    if entry not in endpoints:
                        endpoints.append(entry)
            else:
                endpoints.append((primary_base, primary_key, primary_model))
        except LLMNotConfigured:
            if not endpoints:
                raise

        fallback_key = self.settings.llm_fallback_api_key
        if (
            self.settings.llm_fallback_base_url
            and self.settings.llm_fallback_model
            and fallback_key
        ):
            endpoints.append(
                (
                    self.settings.llm_fallback_base_url.rstrip("/"),
                    fallback_key.get_secret_value(),
                    self.settings.llm_fallback_model,
                )
            )
        return endpoints

    async def chat_json(
        self,
        system: str,
        user: str,
        schema: type[T],
        *,
        temperature: float = 0.0,
        prompt_version: str = "",
        role: Literal["default", "fast", "reasoning", "drafting"] = "default",
    ) -> T:
        endpoints = self._endpoints(role=role)
        for index, (base_url, api_key, model) in enumerate(endpoints):
            try:
                return await self._chat_on(
                    base_url,
                    api_key,
                    model,
                    system,
                    user,
                    schema,
                    temperature=temperature,
                    prompt_version=prompt_version,
                    role=role,
                )
            except LLMOutputError as exc:
                if index + 1 == len(endpoints):
                    raise
                telemetry.emit("WARN", f"LLM {model} failed ({str(exc)[:80]}); trying fallback")
                log.warning(
                    "LLM endpoint %s failed (%s); trying the fallback endpoint",
                    base_url,
                    str(exc)[:160],
                )
        raise LLMOutputError("All configured LLM endpoints failed")

    async def _chat_on(
        self,
        base_url: str,
        api_key: str,
        model: str,
        system: str,
        user: str,
        schema: type[T],
        *,
        temperature: float = 0.0,
        prompt_version: str = "",
        role: str = "default",
    ) -> T:
        sys_prompt = (
            system
            + "\nReturn only a valid JSON object matching this JSON schema:\n"
            + json.dumps(schema.model_json_schema(), ensure_ascii=False)
        )
        messages = [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user}]
        is_local = "127.0.0.1" in base_url or "localhost" in base_url
        cache_allowed = is_local or bool(getattr(self.settings, "rolling_budget", False))
        cache_key = (
            model,
            hashlib.sha256(f"{sys_prompt}\n{user}".encode("utf-8", "ignore")).hexdigest(),
        )
        if cache_allowed:
            cached_raw = self._response_cache.get(cache_key)
            if cached_raw is not None:
                try:
                    return schema.model_validate_json(_strip_fence(cached_raw))
                except (ValidationError, ValueError, TypeError):
                    self._response_cache.pop(cache_key, None)

        start = time.monotonic()
        telemetry.emit(
            "LLM",
            f"request model={model} role={role} prompt={prompt_version or 'unspecified'} "
            f"({len(user)} chars)",
        )
        log.info(
            "LLM request prompt_version=%s model=%s system_chars=%d user_chars=%d",
            prompt_version or "unspecified",
            model,
            len(sys_prompt),
            len(user),
        )
        content = await self._request_json(base_url, api_key, model, messages, temperature)
        try:
            validated = schema.model_validate_json(_strip_fence(content))
            if cache_allowed and len(self._response_cache) < 256:
                self._response_cache[cache_key] = content
            return validated
        except (ValidationError, ValueError, TypeError) as first_error:
            repair_messages = [
                *messages,
                {"role": "assistant", "content": content},
                {
                    "role": "user",
                    "content": (
                        "Repair the previous response so it validates against the required "
                        f"schema. Validation error: {first_error}. Return only JSON."
                    ),
                },
            ]
            content = await self._request_json(
                base_url, api_key, model, repair_messages, temperature
            )
            try:
                result = schema.model_validate_json(_strip_fence(content))
            except (ValidationError, ValueError, TypeError) as repair_error:
                raise LLMOutputError(
                    f"LLM response remained invalid after one repair: {repair_error}"
                ) from repair_error
        log.debug(
            "LLM response prompt_version=%s response_chars=%d latency_seconds=%.3f",
            prompt_version or "unspecified",
            len(content),
            time.monotonic() - start,
        )
        return result

    async def _request_json(
        self,
        base_url: str,
        api_key: str,
        model: str,
        messages: list[dict[str, str]],
        temperature: float,
    ) -> str:
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        body = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
        }
        endpoint = f"{base_url}/chat/completions"
        is_local = "127.0.0.1" in base_url or "localhost" in base_url
        format_supported = True

        async def send_one_attempt(attempt_number: int) -> str:
            nonlocal format_supported
            for _ in range(2):
                if not is_local:
                    await self.bucket.acquire()
                    self._increment_daily_count()
                else:
                    cooldown = float(getattr(self.settings, "llm_cooldown_seconds", 0.0) or 0.0)
                    if cooldown > 0:
                        await self.sleep(cooldown)
                request_body = (
                    body
                    if format_supported
                    else {k: v for k, v in body.items() if k != "response_format"}
                )
                try:
                    async with httpx.AsyncClient(
                        timeout=self.settings.llm_timeout_seconds
                    ) as client:
                        if is_local:
                            lock = _LOCAL_LLM_LOCKS.setdefault(
                                id(asyncio.get_running_loop()), asyncio.Lock()
                            )
                            async with lock:
                                response = await client.post(
                                    endpoint, headers=headers, json=request_body
                                )
                        else:
                            response = await client.post(
                                endpoint, headers=headers, json=request_body
                            )
                except httpx.ConnectError as exc:
                    if "127.0.0.1" in base_url or "localhost" in base_url:
                        raise LLMOutputError(f"Local LLM server unreachable at {base_url}") from exc
                    raise _RetryableRequest(
                        f"LLM transport failed: {exc}", 0.5 * (2 ** (attempt_number - 1))
                    ) from exc
                except httpx.HTTPError as exc:
                    raise _RetryableRequest(
                        f"LLM transport failed: {exc}", 0.5 * (2 ** (attempt_number - 1))
                    ) from exc
                unsupported_mode = _unsupported_json_mode(response.text)
                if response.status_code == 400 and format_supported and unsupported_mode:
                    format_supported = False
                    continue
                if response.status_code == 429 or response.status_code >= 500:
                    raise _RetryableRequest(
                        f"LLM provider returned HTTP {response.status_code}",
                        _retry_delay(response, attempt_number - 1),
                    )
                if response.is_error:
                    raise LLMOutputError(f"LLM provider returned HTTP {response.status_code}")
                try:
                    payload = response.json()
                    content = payload["choices"][0]["message"]["content"]
                except (ValueError, KeyError, IndexError, TypeError) as exc:
                    raise LLMOutputError(
                        "LLM provider response is missing message content"
                    ) from exc
                if not isinstance(content, str):
                    raise LLMOutputError("LLM provider returned non-text message content")
                return content
            raise LLMOutputError("LLM provider rejected JSON mode and did not return a response")

        retrying = AsyncRetrying(
            retry=retry_if_exception_type(_RetryableRequest),
            stop=stop_after_attempt(3),
            wait=_ProviderWait(),
            sleep=self.sleep,
            reraise=True,
        )
        try:
            async for attempt in retrying:
                with attempt:
                    return await send_one_attempt(attempt.retry_state.attempt_number)
        except _RetryableRequest as exc:
            raise LLMOutputError(f"LLM request failed after retries: {exc}") from exc
        raise LLMOutputError("LLM request exhausted retries")

    def _increment_daily_count(self) -> None:
        day = self.utcnow().astimezone(UTC).date().isoformat()
        conn = connect(self.settings.db_path)
        try:
            init_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT count FROM llm_usage WHERE day=?", (day,)).fetchone()
            used = int(row["count"]) if row else 0
            if used >= self.settings.llm_daily_cap:
                conn.rollback()
                raise LLMOutputError(
                    f"LLM daily request cap reached ({self.settings.llm_daily_cap})"
                )
            conn.execute(
                """INSERT INTO llm_usage(day,count) VALUES(?,1)
                   ON CONFLICT(day) DO UPDATE SET count=count+1""",
                (day,),
            )
            conn.commit()
        finally:
            conn.close()


def _strip_fence(content: str) -> str:
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.IGNORECASE | re.DOTALL).strip()
    match = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", content, re.IGNORECASE | re.DOTALL)
    if match:
        return match.group(1).strip()
    # Fallback: extract outermost JSON object if thinking prose leaked outside tags
    if not content.startswith("{") and "{" in content and "}" in content:
        start = content.find("{")
        end = content.rfind("}")
        if start < end:
            return content[start : end + 1].strip()
    return content


def _unsupported_json_mode(message: str) -> bool:
    lower = message.lower()
    return "response_format" in lower or "json_object" in lower or "json mode" in lower


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    value = response.headers.get("Retry-After")
    if value:
        try:
            return max(0.0, min(60.0, float(value)))
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(value).astimezone(UTC)
                return max(0.0, min(60.0, (retry_at - datetime.now(UTC)).total_seconds()))
            except (TypeError, ValueError, OverflowError):
                pass
    return 0.5 * (2**attempt)


async def chat_json[T: BaseModel](
    system: str,
    user: str,
    schema: type[T],
    *,
    temperature: float = 0.0,
    settings: Settings | None = None,
    prompt_version: str = "",
    role: Literal["default", "fast", "reasoning", "drafting"] = "default",
) -> T:
    global _DEFAULT_CLIENT
    if settings is None:
        if _DEFAULT_CLIENT is None:
            _DEFAULT_CLIENT = LLMClient()
        client = _DEFAULT_CLIENT
    else:
        client = LLMClient(settings)
    return await client.chat_json(
        system,
        user,
        schema,
        temperature=temperature,
        prompt_version=prompt_version,
        role=role,
    )


_DEFAULT_CLIENT: LLMClient | None = None
