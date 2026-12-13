import asyncio
import itertools
from dataclasses import dataclass
from typing import Any

import httpx

from konnekt import telemetry
from konnekt.config import Settings
from konnekt.web import proxy as proxy_mod

MAX_RESPONSE_BYTES = 3 * 1024 * 1024
_IMPERSONATE_CYCLE = itertools.cycle(("chrome131", "chrome124", "edge101", "safari17_0"))


@dataclass
class RawResponse:
    url: str
    status: int
    headers: dict[str, str]
    body: str
    backend: str = "unknown"


def tier1_backend() -> str:
    try:
        from scrapling.fetchers import Fetcher  # noqa: F401
    except ImportError:
        try:
            import curl_cffi  # noqa: F401
        except ImportError:
            return "httpx"
        return "curl_cffi"
    return "scrapling"


def _proxy_for(settings: Settings) -> proxy_mod.ProxyConfig | None:
    """Resolve the Tier-1 proxy, or None when unset/disabled."""
    if not settings.proxy_tier1:
        return None
    raw = settings.proxy_url.get_secret_value() if settings.proxy_url else None
    return proxy_mod.parse_proxy(raw)


async def _fetch_curl_cffi(
    url: str,
    settings: Settings,
    headers: dict[str, str],
    proxy_config: proxy_mod.ProxyConfig | None,
    *,
    impersonate: str | None = None,
) -> RawResponse | None:
    try:
        from curl_cffi.requests import AsyncSession
    except ImportError:
        return None
    profile = impersonate or next(_IMPERSONATE_CYCLE)
    effective_timeout = (
        min(8.0, float(settings.http_timeout_seconds))
        if proxy_config is not None
        else float(settings.http_timeout_seconds)
    )
    session_kwargs: dict[str, Any] = {
        "impersonate": profile,
        "timeout": effective_timeout,
        "headers": headers,
        "allow_redirects": True,
        "max_redirects": 5,
    }
    if proxy_config is not None:
        session_kwargs["proxy"] = proxy_config.inline_url()
    telemetry.emit("TIER1", f"curl_cffi({profile}) GET {url}")
    async with AsyncSession(**session_kwargs) as session:
        response = await session.get(url)
        raw_bytes = response.content or b""
        if len(raw_bytes) > MAX_RESPONSE_BYTES:
            raise ValueError("Response exceeded 3 MB limit")
        body = raw_bytes.decode(response.encoding or "utf-8", errors="replace")
        return RawResponse(
            str(response.url),
            int(response.status_code),
            dict(response.headers),
            body,
            "curl_cffi",
        )


async def fetch(
    url: str,
    settings: Settings | None = None,
    *,
    use_httpx: bool = False,
    use_curl_cffi: bool = False,
    proxy: proxy_mod.ProxyConfig | None = None,
) -> RawResponse:
    settings = settings or Settings()
    headers = {
        "User-Agent": settings.user_agent,
        "Accept-Language": "en-US,en;q=0.9",
    }
    timeout = httpx.Timeout(settings.http_timeout_seconds)
    proxy_config = proxy or _proxy_for(settings)
    if use_curl_cffi and not use_httpx:
        cffi_resp = await _fetch_curl_cffi(url, settings, headers, proxy_config)
        if cffi_resp is not None:
            return cffi_resp
    fetcher_class: Any = None
    if not use_httpx:
        try:
            from scrapling.fetchers import Fetcher as scrapling_fetcher
        except ImportError:
            pass
        else:
            fetcher_class = scrapling_fetcher
    if fetcher_class is not None:
        extra: dict[str, Any] = {}
        if proxy_config is not None:
            extra["proxy"] = proxy_config.inline_url()
        telemetry.emit("TIER1", f"scrapling(chrome131) GET {url}")
        try:
            effective_timeout = (
                min(8.0, float(settings.http_timeout_seconds))
                if proxy_config is not None
                else float(settings.http_timeout_seconds)
            )
            response = await asyncio.to_thread(
                fetcher_class.get,
                url,
                impersonate="chrome131",
                timeout=effective_timeout,
                headers=headers,
                follow_redirects=True,
                max_redirects=5,
                retries=0,
                cookies=None,
                auth=None,
                **extra,
            )
            raw_body = getattr(response, "body", None)
            if isinstance(raw_body, (bytes, bytearray)):
                enc = getattr(response, "encoding", None) or "utf-8"
                body = bytes(raw_body).decode(enc, errors="replace")
            elif raw_body:
                body = str(raw_body)
            else:
                html_content = getattr(response, "html_content", None)
                body = (
                    str(html_content)
                    if html_content
                    else str(getattr(response, "text", "") or "")
                )
            if len(body.encode("utf-8", errors="replace")) > MAX_RESPONSE_BYTES:
                raise ValueError("Response exceeded 3 MB limit")
            if int(response.status) in {202, 401, 403, 429} or not body.strip():
                cffi_resp = await _fetch_curl_cffi(url, settings, headers, proxy_config)
                if cffi_resp is not None and cffi_resp.status == 200 and cffi_resp.body.strip():
                    return cffi_resp
            return RawResponse(
                str(response.url), int(response.status), dict(response.headers), body, "scrapling"
            )
        except Exception as exc:
            msg = str(exc).lower()
            if proxy_config is not None and any(
                k in msg
                for k in ("timed out", "connect", "proxy", "curl: (7)", "curl: (28)", "curl: (56)")
            ):
                raise
            cffi_resp = await _fetch_curl_cffi(url, settings, headers, proxy_config)
            if cffi_resp is not None:
                return cffi_resp
            raise
    if not use_httpx:
        cffi_resp = await _fetch_curl_cffi(url, settings, headers, proxy_config)
        if cffi_resp is not None:
            return cffi_resp
    client_kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": True,
        "max_redirects": 5,
        "headers": headers,
    }
    if proxy_config is not None:
        client_kwargs["proxy"] = proxy_config.inline_url()
    telemetry.emit("TIER1", f"httpx GET {url}")
    async with httpx.AsyncClient(**client_kwargs) as client:
        async with client.stream("GET", url) as response:
            chunks = bytearray()
            async for chunk in response.aiter_bytes():
                chunks.extend(chunk)
                if len(chunks) > MAX_RESPONSE_BYTES:
                    raise ValueError("Response exceeded 3 MB limit")
            body = bytes(chunks).decode(response.encoding or "utf-8", errors="replace")
            return RawResponse(
                str(response.url), response.status_code, dict(response.headers), body, "httpx"
            )
