import asyncio
import logging
from dataclasses import replace
from urllib.parse import urlsplit

import httpx

from konnekt import clock, telemetry
from konnekt.config import Settings
from konnekt.db import connect
from konnekt.web import FetchResult
from konnekt.web import proxy as proxy_module
from konnekt.web.budget import Budget
from konnekt.web.cache import PageCache, normalize_url
from konnekt.web.denylist import check_host, load_denylist
from konnekt.web.detect import classify_response
from konnekt.web.errors import (
    Blocked,
    DomainPaused,
    FetchFailed,
    TierUnavailable,
)
from konnekt.web.policy import DomainPolicy, DomainRule
from konnekt.web.robots import RobotsChecker
from konnekt.web.tiers import browser, http, obscura

log = logging.getLogger(__name__)

PLATFORM_PURPOSES = frozenset(
    {"job", "hiring-signal", "person", "profile", "search-snippet-miss"}
)


class Fetcher:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings()
        self.policy = DomainPolicy.load(self.settings.domain_policy_path, self.settings)
        self.denylist = load_denylist(self.settings.denylist_hosts_path)
        self.budget = Budget(str(self.settings.db_path))
        self.cache = PageCache(self.settings)
        self.robots = RobotsChecker(self.settings.user_agent, self.settings.http_timeout_seconds)
        self.robots.request_fn = self._fetch_robots
        self.robots.before_request = lambda robots_host: self.budget.acquire(
            self.policy.budget_key(robots_host), self.policy.resolve(robots_host)
        )
        self.robots.cache_get = self.cache.get
        self.robots.cache_put = self.cache.put
        inline_proxy = (
            self.settings.proxy_url.get_secret_value() if self.settings.proxy_url else None
        )
        self.pool = proxy_module.ProxyPool.load(self.settings.proxy_file, inline_proxy)

    def reload_proxies(self) -> int:
        inline_proxy = (
            self.settings.proxy_url.get_secret_value() if self.settings.proxy_url else None
        )
        self.pool = proxy_module.ProxyPool.load(self.settings.proxy_file, inline_proxy)
        return len(self.pool) if self.pool is not None else 0

    async def _fetch_robots(self, robots_url: str) -> http.RawResponse:
        response = await http.fetch(robots_url, self.settings)
        if (
            response.backend == "scrapling"
            and 200 <= response.status < 300
            and not response.body.strip()
        ):
            host = urlsplit(robots_url).hostname or ""
            await self.budget.acquire(self.policy.budget_key(host), self.policy.resolve(host))
            response = await http.fetch(robots_url, self.settings, use_httpx=True)
        return response

    async def fetch(
        self,
        url: str,
        *,
        min_tier: int = 1,
        max_tier: int | None = None,
        use_cache: bool = True,
        purpose: str = "",
        force_httpx: bool = False,
        retry_errors: bool = True,
        pause_on_block: bool = True,
    ) -> FetchResult:
        normalized = normalize_url(url)
        parts = urlsplit(normalized)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("Only absolute http(s) URLs are supported")
        host = parts.hostname.lower()
        check_host(host, self.denylist)
        rule = self.policy.resolve(host)
        if not rule.enabled:
            raise DomainPaused(f"{host} disabled by policy")
        budget_host = self.policy.budget_key(host)
        platform_allowed = (
            self.settings.browser_enabled
            and rule.allow_browser
            and purpose in PLATFORM_PURPOSES
        )
        if not platform_allowed:
            if budget_host == "linkedin.com" and purpose != "search-snippet-miss":
                raise DomainPaused("LinkedIn page fetch requires purpose='search-snippet-miss'")
            if budget_host in {"indeed.com", "glassdoor.com"} and purpose not in {
                "job",
                "hiring-signal",
            }:
                raise DomainPaused(f"{budget_host} fetches are limited to job and hiring signals")
        cached = self.cache.get(normalized) if use_cache else None
        if cached is not None:
            telemetry.emit("CACHE", f"hit tier={cached.tier} {normalized}")
            self._log_fetch(normalized, cached.tier, cached.status, "ok", True, purpose)
            return cached
        if rule.obey_robots and not await self.robots.allowed(normalized):
            raise DomainPaused(f"robots.txt disallows fetching {host}")
        if host in self.robots.crawl_delays:
            delay = self.robots.crawl_delays[host]
            rule = replace(rule, min_delay_s=max(rule.min_delay_s, delay))
        tier = max(1, min_tier)
        requested_ceiling = rule.max_tier if max_tier is None else max_tier
        ceiling = min(requested_ceiling, rule.max_tier)
        if tier > ceiling:
            raise TierUnavailable(
                f"Requested tier {tier} exceeds the permitted maximum tier {ceiling} for {host}"
            )
        proxy_rotations = 0
        pool_len = len(self.pool) if self.pool else 0
        max_proxy_rotations = min(2, max(0, pool_len - 1))
        is_loopback = host in {"127.0.0.1", "localhost", "::1"}
        rolling = bool(getattr(self.settings, "rolling_budget", False))
        while True:
            if not is_loopback:
                await self.budget.acquire(
                    budget_host, rule, rolling=rolling, proxy_count=pool_len
                )
            proxy = self.pool.next() if (self.pool is not None and not is_loopback) else None
            try:
                response = await self._fetch_tier(
                    tier, normalized, rule, force_httpx=force_httpx, proxy=proxy
                )
                if (
                    tier == 1
                    and response.backend == "scrapling"
                    and 200 <= response.status < 300
                    and not response.body.strip()
                ):
                    # The fallback is a second routed attempt and consumes a second budget slot.
                    if not is_loopback:
                        await self.budget.acquire(
                            budget_host, rule, rolling=rolling, proxy_count=pool_len
                        )
                    response = await http.fetch(
                        normalized, self.settings, use_httpx=True, proxy=proxy
                    )
            except TierUnavailable as exc:
                if self.pool is not None:
                    self.pool.mark_bad(proxy)
                # A rendering tier that is configured but unusable (no binary, no
                # browser, process switch off) must not block a better tier above
                # it: skip to the next one, and only fail when nothing is left.
                if tier < ceiling:
                    tier += 1
                    continue
                raise FetchFailed(f"Fetch failed for {host}: {exc}") from exc
            except (TimeoutError, OSError, httpx.HTTPError) as exc:
                if self.pool is not None and proxy is not None:
                    self.pool.drop(proxy)
                if not retry_errors:
                    raise FetchFailed(f"Fetch failed for {host}: {exc}") from exc
                # One bounded retry; each attempt acquires budget independently.
                if getattr(exc, "_konnekt_retried", False):
                    raise FetchFailed(f"Fetch failed for {host}: {exc}") from exc
                try:
                    await asyncio.sleep(0.25)
                    if not is_loopback:
                        await self.budget.acquire(
                            budget_host, rule, rolling=rolling, proxy_count=pool_len
                        )
                    retry_proxy = None if proxy is not None else (
                        self.pool.next() if self.pool is not None else None
                    )
                    response = await self._fetch_tier(
                        tier, normalized, rule, force_httpx=force_httpx, proxy=retry_proxy
                    )
                except Exception as retry_exc:
                    if self.pool is not None:
                        self.pool.drop(retry_proxy if "retry_proxy" in locals() else proxy)
                    raise FetchFailed(f"Fetch failed for {host}: {retry_exc}") from retry_exc
            classification = classify_response(response.status, response.headers, response.body)
            telemetry.emit(
                "FETCH",
                f"tier={tier} backend={response.backend} status={response.status} "
                f"class={classification} ({len(response.body)} chars) {normalized}",
            )
            self._log_fetch(normalized, tier, response.status, classification, False, purpose)
            if classification == "ok":
                result = FetchResult(
                    normalized,
                    response.url,
                    response.status,
                    response.body,
                    "",
                    tier,
                    False,
                    False,
                    clock.utcnow_iso(),
                )
                self.cache.put(result)
                return result
            if response.body and response.body.strip():
                self.cache.put(
                    FetchResult(
                        normalized,
                        response.url,
                        response.status,
                        response.body,
                        "",
                        tier,
                        False,
                        classification in ("blocked", "challenge", "rate_limited"),
                        clock.utcnow_iso(),
                    )
                )
            if classification == "thin" and tier < ceiling:
                telemetry.emit(
                    "WARN",
                    f"thin response at tier={tier}, escalating -> tier={tier + 1} ({host})",
                )
                tier += 1
                continue
            if (
                classification in ("blocked", "challenge")
                and tier < 3
                and ceiling >= 3
                and self.settings.browser_enabled
                and rule.allow_browser
            ):
                # A real browser is allowed here: escalate instead of giving up.
                telemetry.emit("TIER3", f"escalating {host} ({classification}) -> headed browser")
                tier = 3
                continue
            if (
                classification in ("blocked", "challenge", "rate_limited")
                and self.pool is not None
                and proxy is not None
                and proxy_rotations < max_proxy_rotations
            ):
                self.pool.mark_bad(proxy)
                proxy_rotations += 1
                telemetry.emit(
                    "PROXY",
                    f"rotating proxy after {classification} on {host} "
                    f"({proxy_rotations}/{max_proxy_rotations})",
                )
                continue
            if classification in ("blocked", "challenge", "rate_limited"):
                if tier >= 3:
                    await browser.close_session()
                    telemetry.emit(
                        "BROWSER",
                        f"auto browser logout -> closed signed-in profile ({host} near flag)",
                    )
                if pause_on_block and not is_loopback:
                    if rolling:
                        mins = max(1, int(getattr(self.settings, "pause_minutes_on_block", 10)))
                        telemetry.emit(
                            "BLOCKED",
                            f"{host} returned {classification}; cooling down {mins}m",
                        )
                        await self.budget.pause_minutes(
                            self.policy.budget_key(host), mins, classification
                        )
                        raise Blocked(
                            f"{host} returned {classification}; cooling down for {mins} minutes"
                        )
                    telemetry.emit(
                        "BLOCKED",
                        f"{host} returned {classification}; "
                        f"pausing {self.settings.pause_hours_on_block}h",
                    )
                    await self.budget.pause(
                        self.policy.budget_key(host),
                        self.settings.pause_hours_on_block,
                        classification,
                    )
                    raise Blocked(
                        f"{host} returned {classification}; paused for "
                        f"{self.settings.pause_hours_on_block} hours"
                    )
                telemetry.emit(
                    "WARN",
                    f"{host} returned {classification} at tier={tier}; "
                    "skipping 48h pause so higher tiers/endpoints can run",
                )
                raise Blocked(f"{host} returned {classification} at tier={tier}")
            if classification == "thin":
                raise FetchFailed(f"Thin response from {host}; no permitted rendering tier")
            raise FetchFailed(f"Unexpected response from {host}: {response.status}")

    def _proxy_inline(self) -> str | None:
        """Proxy URL with credentials for subprocess tiers. Never logged."""
        raw = self.settings.proxy_url.get_secret_value() if self.settings.proxy_url else None
        config = proxy_module.parse_proxy(raw)
        return config.inline_url() if config else None

    async def _fetch_tier(
        self,
        tier: int,
        url: str,
        rule: DomainRule,
        *,
        force_httpx: bool = False,
        proxy: proxy_module.ProxyConfig | None = None,
    ) -> http.RawResponse:
        if tier == 1:
            host = urlsplit(url).hostname or ""
            api_hosts = {
                "boards-api.greenhouse.io",
                "api.lever.co",
                "api.ashbyhq.com",
                "hacker-news.firebaseio.com",
                "hn.algolia.com",
            }
            if host in api_hosts:
                return await http.fetch(url, self.settings, use_httpx=True, proxy=proxy)
            return await http.fetch(url, self.settings, use_httpx=force_httpx, proxy=proxy)
        if tier == 2:
            return await obscura.fetch(
                url,
                executable=str(self.settings.obscura_path) if self.settings.obscura_path else None,
                stealth=self.settings.obscura_stealth,
                timeout_seconds=self.settings.obscura_timeout_seconds,
                proxy=(
                    proxy.inline_url()
                    if proxy is not None and self.settings.proxy_tier2
                    else (self._proxy_inline() if self.settings.proxy_tier2 else None)
                ),
            )
        if tier >= 3:
            host = urlsplit(url).hostname or ""
            mode = "signed_in"
            if getattr(self.settings, "auto_browser_profile_switch", True):
                budget_key = self.policy.budget_key(host) if host else host
                count = await self.budget.count_today(budget_key) if budget_key else 0
                pct = float(getattr(self.settings, "browser_logged_out_threshold_pct", 0.90))
                switch_at = max(1, int(max(1, rule.daily_cap) * pct))
                if count < switch_at:
                    mode = "logged_out"
                elif count < max(1, rule.daily_cap):
                    mode = "signed_in"
                else:
                    # Near or above cap threshold: auto-switch OUT back to logged-out profile.
                    mode = "logged_out"
            return await browser.fetch(url, settings=self.settings, rule=rule, profile_mode=mode)
        raise TierUnavailable(f"Unsupported fetch tier: {tier}")

    def _log_fetch(
        self,
        url: str,
        tier: int,
        status: int | None,
        classification: str,
        from_cache: bool,
        purpose: str,
    ) -> None:
        parts = urlsplit(url)
        safe_url = f"{parts.scheme}://{parts.netloc}{parts.path}"
        conn = connect(self.settings.db_path)
        try:
            conn.execute(
                "INSERT INTO run_log(ts,stage,level,message) VALUES(?,?,?,?)",
                (
                    clock.utcnow_iso(),
                    "fetch",
                    "info",
                    f"host={parts.hostname} tier={tier} status={status} class={classification} "
                    f"cache={from_cache} purpose={purpose[:80]} url={safe_url}",
                ),
            )
            conn.commit()
        finally:
            conn.close()


async def fetch(url: str, **kwargs) -> FetchResult:
    return await Fetcher().fetch(url, **kwargs)


async def fetch_text(url: str, **kwargs) -> str:
    result = await fetch(url, **kwargs)
    from bs4 import BeautifulSoup

    return " ".join(BeautifulSoup(result.html, "lxml").get_text(" ").split())
