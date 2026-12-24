"""Optional Crawl4AI + Jina Reader + Trafilatura clean Markdown/JSON adapter.

Keeps Konnekt's DomainPolicy and BudgetTracker as the single gatekeeper for all
network operations while allowing Crawl4AI (when installed) or Jina Reader /
Trafilatura fallback to produce denoised LLM-ready Markdown.
"""

from __future__ import annotations

import importlib.util
from urllib.parse import urlsplit

import httpx
import trafilatura

from konnekt import telemetry
from konnekt.config import Settings
from konnekt.web.denylist import check_host
from konnekt.web.errors import DomainPaused, FetchError
from konnekt.web.fetcher import Fetcher


def crawl4ai_available() -> bool:
    return importlib.util.find_spec("crawl4ai") is not None


def html_to_markdown(html: str, *, max_chars: int = 8000) -> str:
    """Convert raw HTML into clean LLM-ready text/markdown without network calls."""
    if not html:
        return ""
    extracted = trafilatura.extract(
        html,
        output_format="markdown",
        include_links=True,
        include_tables=True,
    )
    if extracted:
        return extracted[:max_chars]
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "nav", "footer"]):
        tag.decompose()
    lines = [" ".join(line.split()) for line in soup.get_text("\n").splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    return cleaned[:max_chars]


async def fetch_markdown(
    url: str,
    *,
    fetcher: Fetcher | None = None,
    settings: Settings | None = None,
    use_jina_fallback: bool = True,
    max_chars: int = 12_000,
) -> str:
    """Fetch a URL via Fetcher / Crawl4AI / Jina Reader and return clean Markdown."""
    cfg = settings or (fetcher.settings if fetcher else Settings())
    router = fetcher or Fetcher(cfg)
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError("URL must have a valid hostname")

    # 1. Use Crawl4AI when installed and browser is enabled for this domain
    if crawl4ai_available() and getattr(cfg, "browser_enabled", False):
        check_host(host, router.denylist)
        rule = router.policy.resolve(host)
        if not rule.enabled:
            raise DomainPaused(f"{host} disabled by policy")
        if rule.allow_browser and rule.max_tier >= 3:
            await router.budget.acquire(router.policy.budget_key(host), rule)
            try:
                from crawl4ai import AsyncWebCrawler, BrowserConfig, CrawlerRunConfig

                telemetry.emit("TIER3", f"crawl4ai -> {url}")
                bcfg = BrowserConfig(headless=not cfg.browser_headed, verbose=False)
                rcfg = CrawlerRunConfig(word_count_threshold=10)
                async with AsyncWebCrawler(config=bcfg) as crawler:
                    res = await crawler.arun(url=url, config=rcfg)
                    md = getattr(res, "markdown", None)
                    text = (
                        getattr(md, "fit_markdown", None)
                        or getattr(md, "raw_markdown", None)
                        or str(md or "")
                    )
                    if text.strip():
                        if hasattr(router, "cache"):
                            from html import escape as _html_escape

                            from konnekt import clock as _clock
                            from konnekt.web import FetchResult as _FetchResult

                            router.cache.put(
                                _FetchResult(
                                    url,
                                    url,
                                    200,
                                    f"<html><body><article>{_html_escape(text)}</article></body></html>",
                                    "",
                                    3,
                                    False,
                                    False,
                                    _clock.utcnow_iso(),
                                )
                            )
                        return text[:max_chars]
            except Exception as exc:  # noqa: BLE001
                telemetry.emit("WARN", f"crawl4ai fallback to Fetcher ({type(exc).__name__})")

    # 2. Standard policy-routed Fetcher -> Trafilatura Markdown
    try:
        page = await router.fetch(url, purpose="job")
        md = html_to_markdown(page.html or "", max_chars=max_chars)
        if len(md.strip()) >= 150:
            return md
    except FetchError:
        md = ""

    # 3. Optional Jina Reader (r.jina.ai) fallback through policy budget
    if use_jina_fallback and hasattr(router, "policy") and hasattr(router, "budget"):
        jina_url = f"https://r.jina.ai/{url}"
        jina_rule = router.policy.resolve("r.jina.ai")
        if jina_rule.enabled:
            try:
                await router.budget.acquire(router.policy.budget_key("r.jina.ai"), jina_rule)
                headers = {"Accept": "text/markdown"}
                telemetry.emit("TIER1", f"jina-reader GET {jina_url}")
                async with httpx.AsyncClient(timeout=cfg.http_timeout_seconds) as client:
                    resp = await client.get(jina_url, headers=headers)
                    if resp.status_code == 200 and len(resp.text.strip()) > len(md.strip()):
                        if hasattr(router, "cache"):
                            from html import escape as _html_escape

                            from konnekt import clock as _clock
                            from konnekt.web import FetchResult as _FetchResult

                            router.cache.put(
                                _FetchResult(
                                    url,
                                    jina_url,
                                    200,
                                    f"<html><body><article>{_html_escape(resp.text)}</article></body></html>",
                                    "",
                                    1,
                                    False,
                                    False,
                                    _clock.utcnow_iso(),
                                )
                            )
                        return resp.text[:max_chars]
            except Exception as exc:  # noqa: BLE001
                telemetry.emit("WARN", f"jina-reader failed ({type(exc).__name__})")

    return md
