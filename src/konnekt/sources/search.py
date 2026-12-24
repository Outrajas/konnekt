"""People-search interfaces with routed live and deterministic replay providers."""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from typing import Protocol
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

from konnekt import telemetry
from konnekt.config import Settings
from konnekt.models import PersonCandidate, SearchHit
from konnekt.web.fetcher import Fetcher


class SearchExhausted(RuntimeError):
    """Raised when consecutive search queries fail across all configured providers."""


class SearchProvider(Protocol):
    async def search(self, query: str) -> list[SearchHit]: ...


class SearxngProvider:
    """Query an operator-hosted SearxNG JSON endpoint through the router."""

    def __init__(self, base_url: str, *, fetcher: Fetcher | None = None) -> None:
        self.base_url = base_url
        self.fetcher = fetcher or Fetcher()

    async def search(self, query: str) -> list[SearchHit]:
        parts = urlsplit(self.base_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("SearxNG URL must be an absolute HTTP(S) URL")
        params = dict(parse_qsl(parts.query))
        params.update(format="json", q=query)
        url = urlunsplit(
            (parts.scheme, parts.netloc, parts.path or "/search", urlencode(params), "")
        )
        result = await self.fetcher.fetch(url, min_tier=1, max_tier=1, purpose="search")
        payload = json.loads(result.html)
        rows = payload.get("results", []) if isinstance(payload, dict) else []
        hits = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("title") or not row.get("url"):
                continue
            row_url = str(row["url"]).strip()
            if not urlsplit(row_url).hostname:
                continue
            hits.append(
                SearchHit(
                    title=str(row["title"]),
                    url=row_url,
                    snippet=str(row.get("content") or ""),
                )
            )
        return hits


class DuckDuckGoProvider:
    """Logged-out Tier 1 HTML search through the policy router.

    The ``html.duckduckgo.com`` endpoint now answers with a bot-check page for
    most datacenter traffic, while ``lite.duckduckgo.com/lite/`` still serves
    results. Both are tried, in that order, and both are parsed by the same
    tolerant parser (the lite page uses ``a.result-link`` for titles).
    """

    ENDPOINTS = (
        "https://lite.duckduckgo.com/lite/?",
        "https://html.duckduckgo.com/html/?",
    )

    def __init__(self, *, fetcher: Fetcher | None = None) -> None:
        self.fetcher = fetcher or Fetcher()

    async def search(self, query: str) -> list[SearchHit]:
        from konnekt.sources.platforms import _pause_kwargs

        last_error: Exception | None = None
        for endpoint in self.ENDPOINTS:
            url = endpoint + urlencode({"q": query})
            page = await self.fetcher.fetch(
                url,
                min_tier=1,
                max_tier=1,
                purpose="search",
                **_pause_kwargs(self.fetcher, False),
            )
            try:
                return parse_duckduckgo_results(page.html)
            except ValueError as exc:
                last_error = exc
                continue
        raise ValueError(
            f"{last_error} (try SearXNG: set KONNEKT_SEARXNG_BASE_URL)"
        )


class DdgsSearchProvider:
    """DuckDuckGo/meta-search via the ``ddgs`` library (``primp`` TLS backend).

    Respects Konnekt's ``duckduckgo.com`` policy & budget via ``router`` when
    present so requests stay paced even when ``ddgs`` performs its own HTTP calls.
    """

    def __init__(self, *, fetcher: Fetcher | None = None, max_results: int = 12) -> None:
        self.fetcher = fetcher
        self.max_results = max(1, max_results)

    async def search(self, query: str) -> list[SearchHit]:
        import asyncio

        try:
            from ddgs import DDGS
        except ImportError as exc:
            raise RuntimeError("ddgs package is not installed") from exc

        router = self.fetcher
        if router is not None and hasattr(router, "policy") and hasattr(router, "budget"):
            rule = router.policy.resolve("duckduckgo.com")
            if not rule.enabled:
                return []
            await router.budget.acquire(router.policy.budget_key("duckduckgo.com"), rule)

        def _run_sync() -> list[dict]:
            client = DDGS()
            rows = client.text(query, max_results=self.max_results)
            return list(rows) if rows else []

        rows = await asyncio.to_thread(_run_sync)
        hits: list[SearchHit] = []
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            url = str(row.get("href") or row.get("url") or "").strip()
            title = str(row.get("title") or "").strip()
            snippet = str(row.get("body") or row.get("snippet") or "").strip()
            parts = urlsplit(url)
            if parts.scheme not in {"http", "https"} or not parts.hostname or not title:
                continue
            if url in seen:
                continue
            seen.add(url)
            hits.append(SearchHit(title=title, url=url, snippet=snippet))
        return hits


def _unwrap_bing_url(value: str) -> str | None:
    parts = urlsplit(value)
    if parts.hostname and parts.hostname.endswith("bing.com") and parts.path.startswith("/ck/a"):
        q = dict(parse_qsl(parts.query))
        encoded = q.get("u", "")
        if encoded.startswith("a1"):
            b64 = encoded[2:]
            b64 += "=" * (-len(b64) % 4)
            try:
                decoded = base64.urlsafe_b64decode(b64.encode("ascii")).decode(
                    "utf-8", errors="ignore"
                )
                d_parts = urlsplit(decoded)
                if d_parts.scheme in {"http", "https"} and d_parts.hostname:
                    return decoded
            except Exception:  # noqa: BLE001
                pass
    target = urlsplit(value)
    return value if target.scheme in {"http", "https"} and target.hostname else None


def parse_bing_results(markup: str) -> list[SearchHit]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(markup or "", "lxml")
    hits: list[SearchHit] = []
    seen: set[str] = set()
    for item in soup.select("li.b_algo"):
        title_node = item.select_one("h2 a")
        if title_node is None:
            continue
        title = " ".join(title_node.stripped_strings)
        url = _unwrap_bing_url(str(title_node.get("href") or ""))
        snippet_node = item.select_one(".b_caption p, .b_algoSlug")
        snippet = " ".join(snippet_node.stripped_strings) if snippet_node else ""
        if not title or not url or url in seen:
            continue
        seen.add(url)
        hits.append(SearchHit(title=title, url=url, snippet=snippet))
    return hits


class BingSearchProvider:
    """Open-web Bing search via impersonating Tier-1 HTTP + proxy rotation."""

    def __init__(self, *, fetcher: Fetcher | None = None) -> None:
        self.fetcher = fetcher or Fetcher()

    async def search(self, query: str) -> list[SearchHit]:
        from konnekt.sources.platforms import _pause_kwargs

        url = f"https://www.bing.com/search?q={quote_plus(query)}&setlang=en"
        page = await self.fetcher.fetch(
            url,
            min_tier=1,
            max_tier=2,
            purpose="search",
            **_pause_kwargs(self.fetcher, False),
        )
        return parse_bing_results(page.html or "")


def parse_google_results(markup: str) -> list[SearchHit]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(markup or "", "lxml")
    hits: list[SearchHit] = []
    seen: set[str] = set()
    for anchor in soup.select("a:has(h3)"):
        h3 = anchor.find("h3")
        if h3 is None:
            continue
        title = " ".join(h3.stripped_strings)
        href = str(anchor.get("href") or "")
        if href.startswith("/url?"):
            href = dict(parse_qsl(urlsplit(href).query)).get("q", "")
        if href.startswith("/goto?") or not href.startswith(("http://", "https://")):
            cite = anchor.find("cite") or (anchor.parent.find("cite") if anchor.parent else None)
            if cite is not None:
                raw_cite = " ".join(cite.get_text(" ", strip=True).split())
                raw_cite = raw_cite.split(" ")[0].strip() if "›" not in raw_cite else re.sub(
                    r"\s*›\s*", "/", raw_cite
                ).replace(" ", "")
                if raw_cite and not raw_cite.startswith(("http://", "https://")):
                    raw_cite = "https://" + raw_cite
                if urlsplit(raw_cite).hostname:
                    href = raw_cite
        parts = urlsplit(href)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            continue
        if parts.hostname.endswith("google.com"):
            continue
        container = anchor.find_parent(["div", "li"])
        snippet = ""
        if container is not None and container.parent is not None:
            snippet = " ".join(container.parent.get_text(" ", strip=True).split())[:300]
        if not title or href in seen:
            continue
        seen.add(href)
        hits.append(SearchHit(title=title, url=href, snippet=snippet))
    return hits


class GoogleBrowserSearchProvider:
    """Open-web Google search via Tier-3 headed browser profile."""

    def __init__(self, *, fetcher: Fetcher | None = None) -> None:
        self.fetcher = fetcher or Fetcher()

    async def search(self, query: str) -> list[SearchHit]:
        url = f"https://www.google.com/search?q={quote_plus(query)}&hl=en&gl=in"
        page = await self.fetcher.fetch(
            url,
            min_tier=3,
            max_tier=3,
            use_cache=False,
            purpose="search",
            pause_on_block=False,
        )
        return parse_google_results(page.html or "")


class BrowserDuckDuckGoProvider:
    """Headed/Tier-3 Chromium DuckDuckGo fallback when Tier-1 HTTP search is bot-gated."""

    ENDPOINTS = (
        "https://duckduckgo.com/?",
        "https://html.duckduckgo.com/html/?",
    )

    def __init__(self, *, fetcher: Fetcher | None = None) -> None:
        self.fetcher = fetcher or Fetcher()

    async def search(self, query: str) -> list[SearchHit]:
        last_error: Exception | None = None
        for endpoint in self.ENDPOINTS:
            url = endpoint + urlencode({"q": query})
            page = await self.fetcher.fetch(
                url,
                min_tier=3,
                max_tier=3,
                use_cache=False,
                purpose="search",
                pause_on_block=False,
            )
            try:
                return parse_duckduckgo_results(page.html)
            except ValueError as exc:
                last_error = exc
                continue
        raise ValueError(f"Browser DuckDuckGo returned no results: {last_error}")


def parse_duckduckgo_results(markup: str) -> list[SearchHit]:
    """Parse the result-card markup, tolerating known class variations."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(markup, "lxml")
    results = soup.select(
        ".result, [data-testid='result'], .web-result, tr:has(a.result-link)"
    )
    hits: list[SearchHit] = []
    seen: set[str] = set()
    for result in results:
        title_node = result.select_one(
            ".result__a, a[data-testid='result-title-a'], h2 a, a.result-link"
        )
        if title_node is None:
            continue
        title = " ".join(title_node.stripped_strings)
        url = _unwrap_duckduckgo_url(str(title_node.get("href") or ""))
        snippet_node = result.select_one(
            ".result__snippet, [data-testid='result-snippet'], .result__extras__snippet,"
            " .result-snippet, td.result-snippet"
        )
        if snippet_node is None:
            cells = result.select("td")
            snippet_node = cells[1] if len(cells) > 1 else None
        snippet = " ".join(snippet_node.stripped_strings) if snippet_node else ""
        if not title or not url or url in seen:
            continue
        seen.add(url)
        hits.append(SearchHit(title=title, url=url, snippet=snippet))
    if not hits:
        lowered = markup.lower()
        if "no results" in lowered or "no results found" in lowered:
            return []
        if "anomaly" in lowered or "unusual traffic" in lowered:
            raise ValueError(
                "DuckDuckGo served a bot-check page (rate limited); "
                "slow down or use SearXNG"
            )
        raise ValueError("unrecognised DuckDuckGo results markup")
    return hits


def _unwrap_duckduckgo_url(value: str) -> str | None:
    if value.startswith("//"):
        value = "https:" + value
    parts = urlsplit(value)
    if parts.hostname and parts.hostname.endswith("duckduckgo.com"):
        query = dict(parse_qsl(parts.query))
        value = query.get("uddg", "")
    target = urlsplit(value)
    return value if target.scheme in {"http", "https"} and target.hostname else None


class MojeekProvider:
    """Logged-out Tier 1 Mojeek HTML search through the policy router."""

    def __init__(self, *, fetcher: Fetcher | None = None) -> None:
        self.fetcher = fetcher or Fetcher()

    async def search(self, query: str) -> list[SearchHit]:
        from bs4 import BeautifulSoup

        from konnekt.sources.platforms import _pause_kwargs

        url = f"https://www.mojeek.com/search?q={quote_plus(query)}"
        page = await self.fetcher.fetch(
            url,
            min_tier=1,
            max_tier=1,
            purpose="search",
            **_pause_kwargs(self.fetcher, False),
        )
        soup = BeautifulSoup(page.html or "", "lxml")
        hits: list[SearchHit] = []
        seen: set[str] = set()
        for result in soup.select(".results-standard li"):
            title_node = result.select_one("a.title")
            if title_node is None:
                continue
            title = " ".join(title_node.stripped_strings)
            href = str(title_node.get("href") or "").strip()
            snippet_node = result.select_one("p.s")
            snippet = " ".join(snippet_node.stripped_strings) if snippet_node else ""
            if not title or not href or href in seen:
                continue
            seen.add(href)
            hits.append(SearchHit(title=title, url=href, snippet=snippet))
        return hits


class CompositeSearchProvider:
    """Wide-web search waterfall across configured providers without failing on the first block."""

    def __init__(
        self,
        providers: list[tuple[str, SearchProvider]],
        *,
        shared_disabled: set[str] | None = None,
        max_consecutive_failures: int = 3,
    ) -> None:
        self.providers = providers
        self._disabled: set[str] = shared_disabled if shared_disabled is not None else set()
        self._max_failures = max(1, max_consecutive_failures)
        self._consecutive_failures = 0
        self._last_provider = ""

    async def search(self, query: str) -> list[SearchHit]:
        if self._consecutive_failures >= self._max_failures:
            raise SearchExhausted(
                f"search aborted after {self._max_failures} consecutive failures "
                f"(last provider: {self._last_provider or 'unknown'})"
            )
        last_exc: Exception | None = None
        any_succeeded = False
        for name, provider in self.providers:
            if name in self._disabled:
                continue
            if name in {"ddg-browser", "google-browser"} and any_succeeded:
                continue
            self._last_provider = name
            try:
                telemetry.emit("SEARCH", f"[{name}] {query}")
                hits = await provider.search(query)
                any_succeeded = True
                self._consecutive_failures = 0
                if hits:
                    telemetry.emit("HIT", f"[{name}] returned {len(hits)} hits")
                    return hits
                telemetry.emit("WARN", f"[{name}] returned 0 hits; trying next provider")
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                err_name = type(exc).__name__
                err_msg = str(exc).lower()
                if (
                    name == "searxng"
                    and (
                        "could not connect" in err_msg
                        or "fetchfailed" in err_name.lower()
                        or "unexpected response" in err_msg
                        or "jsondecodeerror" in err_name.lower()
                    )
                ) or (
                    name == "mojeek" and ("blocked" in err_name.lower() or "403" in err_msg)
                ) or (
                    name == "ddgs" and "not installed" in err_msg
                ) or "robots.txt disallows" in err_msg:
                    self._disabled.add(name)
                    telemetry.emit("WARN", f"[{name}] disabled for run ({err_name})")
                else:
                    telemetry.emit("WARN", f"[{name}] failed ({err_name}); falling back")
                continue
        if not any_succeeded and last_exc is not None:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self._max_failures:
                raise SearchExhausted(
                    f"search aborted after {self._max_failures} consecutive failures "
                    f"(last provider: {self._last_provider or 'unknown'})"
                ) from last_exc
            raise last_exc
        return []


def build_search_provider(
    settings: Settings, *, fetcher: Fetcher | None = None
) -> tuple[str, SearchProvider]:
    """Assemble the spanning-set wide-web search waterfall from configured credentials/services."""
    router = fetcher or Fetcher(settings)
    chain: list[tuple[str, SearchProvider]] = []
    if getattr(settings, "searxng_base_url", None):
        chain.append(("searxng", SearxngProvider(settings.searxng_base_url, fetcher=router)))
    chain.append(("bing", BingSearchProvider(fetcher=router)))
    chain.append(("ddg", DuckDuckGoProvider(fetcher=router)))
    chain.append(("ddgs", DdgsSearchProvider(fetcher=router)))
    chain.append(("mojeek", MojeekProvider(fetcher=router)))
    if getattr(settings, "browser_enabled", False):
        chain.append(("ddg-browser", BrowserDuckDuckGoProvider(fetcher=router)))
        chain.append(("google-browser", GoogleBrowserSearchProvider(fetcher=router)))
    if len(chain) == 1:
        return chain[0]
    disabled_cache = getattr(router, "_disabled_search_providers", None)
    if disabled_cache is None:
        disabled_cache = set()
        try:
            router._disabled_search_providers = disabled_cache
        except Exception:  # noqa: BLE001 - frozen/mock fetchers
            pass
    return "waterfall", CompositeSearchProvider(chain, shared_disabled=disabled_cache)


class ReplaySearchProvider:
    """Search provider that reads a local fixture only and never accesses the network."""

    def __init__(self, directory: Path) -> None:
        fixture = directory / "search.json"
        payload = json.loads(fixture.read_text(encoding="utf-8"))
        rows = payload.get("hits", []) if isinstance(payload, dict) else []
        self.hits = [SearchHit.model_validate(row) for row in rows]

    async def search(self, query: str) -> list[SearchHit]:
        return list(self.hits)


def parse_person_snippet(hit: SearchHit, expected_company: str = "") -> PersonCandidate | None:
    """Parse only the search result's title/snippet; never fetch the result URL.

    Two patterns accepted (LinkedIn uses both):
      "Jane Smith - Head of Talent at Augury"
      "Jane Smith - Head of Talent - Augury | LinkedIn"
    """
    from konnekt.sources.people import _is_probable_name, is_student_or_intern_profile

    text = " ".join(f"{hit.title} {hit.snippet}".split())
    text = re.sub(r"\s*\|\s*(LinkedIn|X|Twitter)\s*$", "", text, flags=re.IGNORECASE)

    # Pattern 1 (preferred): name - title at Company
    match = re.search(
        r"(?P<name>[A-Z][A-Za-z''-]+(?:\s+[A-Z][A-Za-z''-]+){1,3})"
        r"\s*[\-\u2013\u2014|]\s*(?P<title>[^|.]{3,100}?)\s+(?:at|@)\s+"
        r"(?P<company>[A-Z][A-Za-z0-9& .'-]{1,60})",
        text,
    )
    if match:
        cand_name = match.group("name").strip()
        cand_title = match.group("title").strip()
        if _is_probable_name(cand_name) and not is_student_or_intern_profile(cand_title, text):
            company = expected_company or match.group("company").strip()
            return PersonCandidate(
                name=cand_name,
                title=cand_title,
                company=company,
                url=hit.url,
                snippet=hit.snippet,
                source="search-snippet",
            )

    # Pattern 2 (fallback): name - title - Company [| LinkedIn]
    if expected_company:
        match = re.search(
            r"(?P<name>[A-Z][A-Za-z''-]+(?:\s+[A-Z][A-Za-z''-]+){1,3})"
            r"\s*[\-\u2013\u2014|]\s*(?P<title>[^|.]{3,80}?)\s*[\-\u2013\u2014|]\s*"
            + re.escape(expected_company)
            + r"\b",
            text,
            re.IGNORECASE,
        )
        if match:
            cand_name = match.group("name").strip()
            cand_title = match.group("title").strip()
            if _is_probable_name(cand_name) and not is_student_or_intern_profile(cand_title, text):
                return PersonCandidate(
                    name=cand_name,
                    title=cand_title,
                    company=expected_company,
                    url=hit.url,
                    snippet=hit.snippet,
                    source="search-snippet",
                )

    return None


def dedupe_people(people: list[PersonCandidate]) -> list[PersonCandidate]:
    seen: set[tuple[str, str]] = set()
    output = []
    for person in people:
        key = (_normalize(person.name), _normalize(person.company))
        if key not in seen:
            seen.add(key)
            output.append(person)
    return output


def person_query(company: str, domain: str, settings: Settings) -> str:
    template = (
        'site:linkedin.com/in "{company}" '
        '(recruiter OR "talent acquisition" OR "engineering manager")'
    )
    query_path = Path("data/queries.toml")
    if query_path.is_file():
        import tomllib

        data = tomllib.loads(query_path.read_text(encoding="utf-8"))
        template = str(data.get("people", {}).get("query", template))
    return template.format(company=company, domain=domain)


def _normalize(value: str) -> str:
    return " ".join("".join(ch.lower() if ch.isalnum() else " " for ch in value).split())
