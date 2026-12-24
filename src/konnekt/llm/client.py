"""OpenAI-compatible JSON chat client with local rate and daily-use limits."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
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


class RateLimitError(LLMOutputError):
    """Raised when remote API quota or HTTP 429 rate limits are exhausted."""


class LLMProviderBadRequest(LLMOutputError):
    """Raised when the provider rejects a request with HTTP 400 (not quota)."""


def _is_local_url(url: str | None) -> bool:
    if not url:
        return False
    return "127.0.0.1" in url or "localhost" in url


def _is_ollama_endpoint(url: str | None, api_key: str | None = None) -> bool:
    return _is_local_url(url) or api_key == "local-ollama"


def _is_ollama_thinking_model(model: str | None, role: str = "default") -> bool:
    low = (model or "").lower()
    if "qwen3" in low:
        return True
    return role == "postprocess" and any(tok in low for tok in ("qwythos", "mythos"))


def _normalize_local_base(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        return cleaned
    if not cleaned.endswith("/v1"):
        cleaned = f"{cleaned}/v1"
    return cleaned


def _ollama_root(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    if cleaned.endswith("/v1"):
        return cleaned[:-3]
    return cleaned


def _is_reasoning_model(model: str) -> bool:
    lower = (model or "").lower()
    return any(tok in lower for tok in ("gpt-oss", "qwen3", "deepseek-r1"))


class _RetryableRequest(Exception):
    def __init__(
        self, message: str, delay_seconds: float, *, status_code: int | None = None
    ) -> None:
        super().__init__(message)
        self.delay_seconds = delay_seconds
        self.status_code = status_code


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
        self._remote_exhausted_at: date | None = None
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
        if role == "postprocess":
            return getattr(self.settings, "llm_postprocess_model", None)
        return None

    def _local_model_sequence(self, role: str) -> list[str]:
        default_local = getattr(self.settings, "llm_local_model", "qwen3.5:4b") or "qwen3.5:4b"
        if role == "ping":
            return [self.settings.llm_fast_model or default_local]
        fast = self.settings.llm_fast_model
        reasoning = self.settings.llm_reasoning_model
        drafting = self.settings.llm_draft_model
        postprocess = getattr(self.settings, "llm_postprocess_model", None)
        primary_is_local = _is_local_url(self.settings.llm_base_url)
        primary_local_model = self.settings.llm_model if primary_is_local else None
        if role == "fast":
            tier_pool = [m for m in (fast, reasoning) if m]
            tail = [m for m in (drafting,) if m]
        elif role == "reasoning":
            tier_pool = [m for m in (reasoning, drafting) if m]
            tail = [m for m in (fast,) if m]
        elif role == "drafting":
            tier_pool = [m for m in (drafting, reasoning) if m]
            tail = [m for m in (fast,) if m]
        elif role == "postprocess":
            tier_pool = [m for m in (postprocess, reasoning, drafting) if m]
            tail = [m for m in (fast,) if m]
        else:
            tier_pool = [m for m in (fast, reasoning, drafting) if m]
            tail = []
        if not tier_pool:
            fallback_model = primary_local_model or default_local
            if fallback_model:
                tier_pool = [fallback_model]
        if getattr(self.settings, "llm_rotate", False) and len(tier_pool) > 1:
            shift = self._rotation_idx % len(tier_pool)
            self._rotation_idx += 1
            tier_pool = tier_pool[shift:] + tier_pool[:shift]
        if not getattr(self.settings, "llm_rotate", False):
            # Pin to 1 model in memory at a time (prefer explicit role model, else local default).
            role_model = self._role_model(role)
            pinned = (
                role_model or primary_local_model or default_local or fast or reasoning or drafting
            )
            return [pinned] if pinned else []
        seen: list[str] = []
        for m in [*tier_pool, *tail]:
            if m and m not in seen:
                seen.append(m)
        return seen

    def _remote_exhausted_today(self) -> bool:
        today = self.utcnow().astimezone(UTC).date()
        if self._remote_exhausted_at == today:
            return True
        day = today.isoformat()
        conn = connect(self.settings.db_path)
        try:
            init_schema(conn)
            row = conn.execute(
                "SELECT remote_exhausted FROM llm_usage WHERE day=?",
                (day,),
            ).fetchone()
            exhausted = bool(row and row["remote_exhausted"])
            if exhausted:
                self._remote_exhausted_at = today
            return exhausted
        finally:
            conn.close()

    def _mark_remote_exhausted_today(self) -> None:
        today = self.utcnow().astimezone(UTC).date()
        self._remote_exhausted_at = today
        day = today.isoformat()
        conn = connect(self.settings.db_path)
        try:
            init_schema(conn)
            conn.execute(
                """INSERT INTO llm_usage(day, count, remote_exhausted) VALUES(?, 0, 1)
                   ON CONFLICT(day) DO UPDATE SET remote_exhausted=1""",
                (day,),
            )
            conn.commit()
        finally:
            conn.close()

    def _remote_endpoint(self) -> tuple[str, str, str] | None:
        if not getattr(self.settings, "llm_remote_enabled", True):
            return None
        try:
            primary_base, primary_key, primary_model = self._configuration()
        except LLMNotConfigured:
            return None
        if _is_local_url(primary_base):
            return None
        return (primary_base, primary_key, primary_model)

    def _local_endpoints(self, role: str = "default") -> list[tuple[str, str, str]]:
        endpoints: list[tuple[str, str, str]] = []
        local_base = getattr(self.settings, "llm_local_base_url", None)
        if local_base:
            norm = _normalize_local_base(local_base)
            for m in self._local_model_sequence(role):
                endpoints.append((norm, "local-ollama", m))
        try:
            primary_base, primary_key, primary_model = self._configuration()
            if _is_local_url(primary_base):
                norm = _normalize_local_base(primary_base)
                for m in self._local_model_sequence(role) or [primary_model]:
                    entry = (norm, primary_key, m)
                    if entry not in endpoints:
                        endpoints.append(entry)
        except LLMNotConfigured:
            pass
        return endpoints

    def _endpoints(self, role: str = "default") -> list[tuple[str, str, str]]:
        """Build endpoint chain: optional remote accelerator (until exhausted) -> local."""
        endpoints: list[tuple[str, str, str]] = []
        local_eps = self._local_endpoints(role=role)
        remote_ep = self._remote_endpoint()

        if (
            (role != "postprocess" or not local_eps)
            and remote_ep
            and not (local_eps and self._remote_exhausted_today())
        ):
            endpoints.append(remote_ep)

        endpoints.extend(local_eps)

        if (role != "postprocess" or not local_eps) and (
            not local_eps
            or (
                getattr(self.settings, "llm_remote_enabled", True)
                and not self._remote_exhausted_today()
            )
        ):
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

        if not endpoints:
            self._configuration()
        return endpoints

    async def warm_up_local(self, model: str | None = None) -> bool:
        """Send a tiny ping completion to pre-load the local Ollama model."""
        local_eps = self._local_endpoints(role="ping")
        if not local_eps:
            return False
        base_url, api_key, default_model = local_eps[0]
        target_model = model or default_model
        timeout = max(
            float(self.settings.llm_timeout_seconds),
            float(getattr(self.settings, "llm_local_timeout_s", 180.0) or 180.0),
        )
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                if _is_ollama_thinking_model(target_model):
                    resp = await client.post(
                        f"{_ollama_root(base_url)}/api/chat",
                        json={
                            "model": target_model,
                            "messages": [{"role": "user", "content": "ping"}],
                            "stream": False,
                            "think": False,
                            "keep_alive": "60m",
                            "options": {"num_predict": 1},
                        },
                    )
                else:
                    resp = await client.post(
                        f"{base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {api_key}"},
                        json={
                            "model": target_model,
                            "messages": [{"role": "user", "content": "ping"}],
                            "max_tokens": 1,
                        },
                    )
            return resp.status_code < 400
        except httpx.HTTPError as exc:
            log.warning("Local LLM warm-up failed for %s: %s", target_model, exc)
            return False

    async def _complete_remote(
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
        max_tokens: int | None = None,
        timeout_override: float | None = None,
        max_attempts: int | None = None,
    ) -> T:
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
            max_tokens=max_tokens,
            timeout_override=timeout_override,
            max_attempts=max_attempts,
        )

    async def _complete_local(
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
        max_tokens: int | None = None,
        timeout_override: float | None = None,
        max_attempts: int | None = None,
    ) -> T:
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
            max_tokens=max_tokens,
            timeout_override=timeout_override,
            max_attempts=max_attempts,
        )

    async def chat_json(
        self,
        system: str,
        user: str,
        schema: type[T],
        *,
        temperature: float = 0.0,
        prompt_version: str = "",
        role: Literal["default", "fast", "reasoning", "drafting", "postprocess"] = "default",
        max_tokens: int | None = None,
        timeout_override: float | None = None,
    ) -> T:
        endpoints = self._endpoints(role=role)
        switch_on_limit = bool(getattr(self.settings, "llm_switch_on_limit", True))
        eff_max_tokens = (
            max_tokens
            if max_tokens is not None
            else (
                int(getattr(self.settings, "llm_draft_max_tokens", 600) or 600)
                if role == "drafting"
                else None
            )
        )
        for index, (base_url, api_key, model) in enumerate(endpoints):
            is_local = _is_ollama_endpoint(base_url, api_key)
            try:
                if is_local and role == "drafting":
                    primary_timeout = float(
                        getattr(self.settings, "llm_draft_timeout_s", 120.0) or 120.0
                    )
                    retry_timeout = float(
                        getattr(self.settings, "llm_draft_retry_timeout_s", 90.0) or 90.0
                    )
                    fallback_model = getattr(
                        self.settings, "llm_draft_fallback_model", "qwen3.5:2b"
                    )
                    rungs: list[tuple[str, float]] = [(model, primary_timeout)]
                    if fallback_model and fallback_model != model:
                        rungs.append((fallback_model, retry_timeout))
                    elif retry_timeout != primary_timeout:
                        rungs.append((model, retry_timeout))
                    last_exc: LLMOutputError | None = None
                    for rung_model, rung_timeout in rungs:
                        try:
                            return await self._complete_local(
                                base_url,
                                api_key,
                                rung_model,
                                system,
                                user,
                                schema,
                                temperature=temperature,
                                prompt_version=prompt_version,
                                role=role,
                                max_tokens=eff_max_tokens,
                                timeout_override=rung_timeout,
                                max_attempts=1,
                            )
                        except LLMOutputError as exc:
                            last_exc = exc
                            log.warning(
                                "draft model %s failed/timed out (%.0fs): %s",
                                rung_model,
                                rung_timeout,
                                str(exc)[:160],
                            )
                    if last_exc is not None:
                        raise last_exc
                if is_local:
                    eff_timeout = (
                        timeout_override
                        if timeout_override is not None
                        else (
                            max(
                                240.0,
                                float(
                                    getattr(self.settings, "llm_local_timeout_s", 180.0) or 180.0
                                ),
                            )
                            if role == "postprocess"
                            else None
                        )
                    )
                    return await self._complete_local(
                        base_url,
                        api_key,
                        model,
                        system,
                        user,
                        schema,
                        temperature=temperature,
                        prompt_version=prompt_version,
                        role=role,
                        max_tokens=eff_max_tokens,
                        timeout_override=eff_timeout,
                        max_attempts=1 if role == "postprocess" else None,
                    )
                return await self._complete_remote(
                    base_url,
                    api_key,
                    model,
                    system,
                    user,
                    schema,
                    temperature=temperature,
                    prompt_version=prompt_version,
                    role=role,
                    max_tokens=eff_max_tokens,
                )
            except RateLimitError as exc:
                if (
                    not is_local
                    and switch_on_limit
                    and any(_is_ollama_endpoint(u, k) for u, k, _ in endpoints[index + 1 :])
                ):
                    self._mark_remote_exhausted_today()
                    telemetry.emit(
                        "WARN",
                        f"Remote LLM {model} exhausted/rate-limited; switched to local for today",
                    )
                    log.warning(
                        "Remote LLM endpoint %s rate-limited (%s); switched to local for today",
                        base_url,
                        str(exc)[:160],
                    )
                if index + 1 == len(endpoints):
                    raise
            except LLMProviderBadRequest as exc:
                if index + 1 == len(endpoints):
                    raise
                telemetry.emit(
                    "WARN",
                    f"LLM {model} rejected request (400); using fallback for this call",
                )
                log.warning(
                    "Remote/provider endpoint %s rejected request (%s); using fallback",
                    base_url,
                    str(exc)[:160],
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
        max_tokens: int | None = None,
        timeout_override: float | None = None,
        max_attempts: int | None = None,
    ) -> T:
        sys_prompt = (
            system
            + "\nReturn only a valid JSON object matching this JSON schema:\n"
            + json.dumps(schema.model_json_schema(), ensure_ascii=False)
        )
        messages = [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user}]
        is_local = _is_ollama_endpoint(base_url, api_key)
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
        content = await self._request_json(
            base_url,
            api_key,
            model,
            messages,
            temperature,
            role=role,
            max_tokens=max_tokens,
            timeout_override=timeout_override,
            max_attempts=max_attempts,
        )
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
                base_url,
                api_key,
                model,
                repair_messages,
                temperature,
                role=role,
                max_tokens=max_tokens,
                timeout_override=timeout_override,
                max_attempts=max_attempts,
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
        *,
        role: str = "default",
        max_tokens: int | None = None,
        timeout_override: float | None = None,
        max_attempts: int | None = None,
    ) -> str:
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        is_local = _is_ollama_endpoint(base_url, api_key)
        use_ollama_native = is_local and _is_ollama_thinking_model(model, role)
        include_max_tokens = max_tokens is not None and not (
            not is_local and _is_reasoning_model(model)
        )
        body: dict[str, object] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
        }
        if include_max_tokens and max_tokens is not None:
            body["max_tokens"] = max_tokens
        endpoint = f"{base_url}/chat/completions"
        request_timeout = (
            float(timeout_override)
            if timeout_override is not None
            else (
                max(
                    float(self.settings.llm_timeout_seconds),
                    float(getattr(self.settings, "llm_local_timeout_s", 180.0) or 180.0),
                )
                if is_local
                else float(self.settings.llm_timeout_seconds)
            )
        )
        format_supported = True
        native_supported = use_ollama_native
        cap_active = include_max_tokens

        async def send_one_attempt(attempt_number: int) -> str:
            nonlocal format_supported, native_supported, cap_active
            attempt_timeout = (
                max(request_timeout, 240.0)
                if (is_local and attempt_number > 1 and timeout_override is None)
                else request_timeout
            )
            for _ in range(3):
                if not is_local:
                    await self.bucket.acquire()
                    self._increment_daily_count()
                else:
                    cooldown = float(getattr(self.settings, "llm_cooldown_seconds", 0.0) or 0.0)
                    if cooldown > 0:
                        await self.sleep(cooldown)
                if native_supported:
                    target_url = f"{_ollama_root(base_url)}/api/chat"
                    options: dict[str, object] = {"temperature": temperature}
                    if cap_active and max_tokens is not None:
                        options["num_predict"] = max_tokens
                    if role == "postprocess":
                        est_tokens = max(
                            8192,
                            min(
                                32768,
                                (sum(len(str(m.get("content", ""))) for m in messages) // 3)
                                + (max_tokens or 1000)
                                + 1024,
                            ),
                        )
                        options["num_ctx"] = est_tokens
                    request_body: dict[str, object] = {
                        "model": model,
                        "messages": messages,
                        "stream": False,
                        "think": False,
                        "keep_alive": "60m",
                        "options": options,
                    }
                    if format_supported and role == "postprocess":
                        request_body["format"] = "json"
                    req_headers = {"Content-Type": "application/json"}
                else:
                    target_url = endpoint
                    request_body = dict(body)
                    if not format_supported:
                        request_body.pop("response_format", None)
                    if not cap_active:
                        request_body.pop("max_tokens", None)
                    req_headers = headers
                try:
                    async with httpx.AsyncClient(timeout=attempt_timeout) as client:
                        if is_local:
                            lock = _LOCAL_LLM_LOCKS.setdefault(
                                id(asyncio.get_running_loop()), asyncio.Lock()
                            )
                            async with lock:
                                response = await client.post(
                                    target_url, headers=req_headers, json=request_body
                                )
                        else:
                            response = await client.post(
                                target_url, headers=req_headers, json=request_body
                            )
                except httpx.ConnectError as exc:
                    if is_local:
                        raise LLMOutputError(f"Local LLM server unreachable at {base_url}") from exc
                    raise _RetryableRequest(
                        f"LLM transport failed: {exc}", 0.5 * (2 ** (attempt_number - 1))
                    ) from exc
                except httpx.HTTPError as exc:
                    raise _RetryableRequest(
                        f"LLM transport failed: {exc}", 0.5 * (2 ** (attempt_number - 1))
                    ) from exc
                if native_supported and response.status_code == 404:
                    native_supported = False
                    continue
                unsupported_mode = _unsupported_json_mode(response.text)
                if response.status_code == 400 and format_supported and unsupported_mode:
                    format_supported = False
                    continue
                if response.status_code == 429 or response.status_code >= 500:
                    raise _RetryableRequest(
                        f"LLM provider returned HTTP {response.status_code}",
                        _retry_delay(response, attempt_number - 1),
                        status_code=response.status_code,
                    )
                if response.status_code == 400:
                    log.error(
                        "LLM 400: model=%s status=%s body=%s",
                        model,
                        response.status_code,
                        response.text[:800],
                    )
                    telemetry.emit(
                        "WARN",
                        f"LLM 400 model={model}: {response.text[:240]}",
                    )
                    raise LLMProviderBadRequest(
                        f"LLM provider returned HTTP {response.status_code}: {response.text[:240]}"
                    )
                if response.is_error:
                    raise LLMOutputError(f"LLM provider returned HTTP {response.status_code}")
                try:
                    payload = response.json()
                    if native_supported and "message" in payload:
                        message_obj = payload["message"]
                    else:
                        message_obj = payload["choices"][0]["message"]
                    content = message_obj["content"]
                    if not content and message_obj.get("reasoning") and cap_active:
                        cap_active = False
                        continue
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
            stop=stop_after_attempt(max_attempts or (2 if is_local else 3)),
            wait=_ProviderWait(),
            sleep=self.sleep,
            reraise=True,
        )
        try:
            async for attempt in retrying:
                with attempt:
                    return await send_one_attempt(attempt.retry_state.attempt_number)
        except _RetryableRequest as exc:
            if exc.status_code == 429:
                raise RateLimitError(f"LLM rate limited after retries: {exc}") from exc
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
                raise RateLimitError(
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
    return (
        "response_format" in lower
        or "json_object" in lower
        or "json mode" in lower
        or "json_validate_failed" in lower
        or "failed to validate json" in lower
        or "failed to generate json" in lower
    )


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
