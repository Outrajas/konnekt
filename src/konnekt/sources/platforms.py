"""Shared parsing for the JavaScript-heavy job platforms.

LinkedIn, Indeed and Glassdoor all serve the same three shapes:

1. **JSON-LD** â€” ``<script type="application/ld+json">`` with a ``JobPosting``
   (sometimes nested in ``@graph``). This is the most stable surface they have,
   because they emit it for Google Jobs.
2. **Anchor cards** â€” ``/jobs/view/<id>`` (LinkedIn), ``/viewjob?jk=`` (Indeed),
   ``/job-listing/`` (Glassdoor). Titles are in the anchor text or a heading.
3. **A JSON blob in the page** â€” Indeed embeds job-card JSON in the HTML.

Everything here is pure and testable offline; the network lives in the three
small source modules that call :func:`fetch_platform`.
"""

from __future__ import annotations

import inspect
import json
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from konnekt.models import Job
from konnekt.seniority import infer_seniority
from konnekt.web.errors import FetchError

PLATFORM_PURPOSES = frozenset({"job", "hiring-signal", "person", "profile", "search-snippet-miss"})
JOB_ID = re.compile(
    r"(?:/jobs/view/|/viewjob\?jk=|/job-listing/|/j/|/job/|/jobs/|/companies/[^/]+/jobs/)"
    r"([A-Za-z0-9_-]{3,})"
)

def _text(value: object) -> str:
    if isinstance(value, dict):
        value = value.get("name") or value.get("@id") or ""
    return " ".join(str(value).split()) if value else ""


def _location(posting: dict) -> str:
    raw = posting.get("jobLocation")
    if isinstance(raw, list):
        raw = raw[0] if raw else {}
    if not isinstance(raw, dict):
        return ""
    address = raw.get("address") if isinstance(raw.get("address"), dict) else raw
    parts = [
        _text(address.get("addressLocality")),
        _text(address.get("addressRegion")),
        _text(address.get("addressCountry")),
    ]
    return ", ".join(part for part in parts if part)


def _iter_postings(node: object):
    if isinstance(node, dict):
        kind = node.get("@type")
        kinds = kind if isinstance(kind, list) else [kind]
        if any(str(item).lower() == "jobposting" for item in kinds):
            yield node
        for value in node.values():
            yield from _iter_postings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_postings(item)


def job_postings_from_jsonld(html: str, source: str, *, fallback_company: str = "") -> list[Job]:
    """Extract schema.org JobPosting records from every ld+json block on a page."""
    soup = BeautifulSoup(html, "lxml")
    jobs: list[Job] = []
    for block in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = block.string or block.get_text() or ""
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for posting in _iter_postings(data):
            title = _text(posting.get("title"))
            company = _text(posting.get("hiringOrganization")) or fallback_company
            url = _text(posting.get("url"))
            if not title or not company or not url:
                continue
            description = _text(posting.get("description"))[:8000]
            employment = posting.get("employmentType")
            if isinstance(employment, list):
                employment = employment[0] if employment else ""
            jobs.append(
                Job(
                    company=company,
                    domain=urlsplit(url).netloc,
                    title=title,
                    url=url,
                    location=_location(posting),
                    employment_type=_text(employment),
                    description=description,
                    source=source,
                    seniority=infer_seniority(title, description),
                    remote="remote" in (title + " " + _location(posting)).lower(),
                )
            )
    return jobs


def parse_anchor_cards(
    html: str,
    *,
    source: str,
    base_url: str,
    anchor_pattern: str = r"/jobs/view/",
    fallback_company: str = "",
) -> list[Job]:
    """Last-resort card parser: anchors that look like job links, deduped by URL."""
    soup = BeautifulSoup(html, "lxml")
    seen: set[str] = set()
    jobs: list[Job] = []
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"]
        if not re.search(anchor_pattern, href):
            continue
        url = urljoin(base_url, href).split("?")[0]
        if url in seen or not JOB_ID.search(url) and "job" not in url.lower():
            continue
        seen.add(url)
        title = " ".join((anchor.get_text(" ") or anchor.get("aria-label") or "").split())
        if len(title) < 4:
            container = anchor.find_parent(["li", "div", "article"])
            heading = container.find(["h2", "h3", "h4"]) if container else None
            title = " ".join((heading.get_text(" ") if heading else "").split())
        if len(title) < 4:
            continue
        company = fallback_company or _guess_company(anchor)
        if not company and " - " in title:
            company, title = [part.strip() for part in title.split(" - ", 1)]
        jobs.append(
            Job(
                company=company,
                domain=urlsplit(url).netloc,
                title=title[:200],
                url=url,
                source=source,
                seniority=infer_seniority(title, ""),
            )
        )
    return jobs


def _guess_company(anchor) -> str:
    parent = anchor.find_parent(["li", "div", "article"])
    if parent is None:
        return ""
    for node in parent.find_all(["span", "div", "a"]):
        text = " ".join(node.get_text(" ").split())
        if 2 < len(text) < 60 and node is not anchor:
            return text
    return ""


def _extract_jobs_from_xhr_payloads(
    html: str, *, source: str, base_url: str, fallback_company: str = ""
) -> list[Job]:
    """Parse captured SPA XHR JSON payloads embedded by Tier-3 BrowserSession."""
    if "__KONNEKT_XHR__" not in html:
        return []
    soup = BeautifulSoup(html, "lxml")
    tag = soup.find("script", id="__KONNEKT_XHR__")
    if tag is None or not (tag.string or tag.get_text()):
        return []
    try:
        entries = json.loads(tag.string or tag.get_text())
    except json.JSONDecodeError:
        return []
    if not isinstance(entries, list):
        return []

    jobs: list[Job] = []
    seen: set[str] = set()

    def _walk(node: object) -> None:
        if isinstance(node, list):
            for el in node:
                _walk(el)
            return
        if not isinstance(node, dict):
            return
        title = str(
            node.get("title") or node.get("jobTitle") or node.get("name") or ""
        ).strip()
        company_raw = (
            node.get("companyName")
            or node.get("company")
            or node.get("organization")
            or fallback_company
        )
        if isinstance(company_raw, dict):
            company_raw = company_raw.get("name") or ""
        company = str(company_raw or "").strip()
        url_raw = str(
            node.get("jdURL")
            or node.get("jobUrl")
            or node.get("url")
            or node.get("absolute_url")
            or ""
        ).strip()
        if title and company and url_raw and len(title) <= 140:
            full_url = urljoin(base_url, url_raw)
            if full_url not in seen:
                seen.add(full_url)
                loc = str(node.get("location") or node.get("city") or "India")
                desc = str(
                    node.get("jobDescription")
                    or node.get("description")
                    or node.get("jobDesc")
                    or ""
                )[:8000]
                slug = "".join(c if c.isalnum() else "-" for c in company.lower()).strip("-")
                jobs.append(
                    Job(
                        company=company,
                        domain=f"{slug}.{source}" if slug else f"unknown.{source}",
                        title=title,
                        url=full_url,
                        location=loc,
                        description=desc,
                        source=source,
                        remote="remote" in (title + " " + loc).lower(),
                        seniority=infer_seniority(title, desc),
                    )
                )
        for v in node.values():
            if isinstance(v, (dict, list)):
                _walk(v)

    for entry in entries:
        if isinstance(entry, dict) and "payload" in entry:
            _walk(entry["payload"])
    return jobs


def parse_platform_page(
    html: str,
    *,
    source: str,
    base_url: str,
    anchor_pattern: str,
    fallback_company: str = "",
) -> list[Job]:
    jobs = job_postings_from_jsonld(html, source, fallback_company=fallback_company)
    if jobs:
        return jobs
    xhr_jobs = _extract_jobs_from_xhr_payloads(
        html, source=source, base_url=base_url, fallback_company=fallback_company
    )
    if xhr_jobs:
        return xhr_jobs
    return parse_anchor_cards(
        html,
        source=source,
        base_url=base_url,
        anchor_pattern=anchor_pattern,
        fallback_company=fallback_company,
    )


async def fetch_platform(
    fetcher,
    url: str,
    *,
    purpose: str = "job",
    use_cache: bool = True,
    pause_on_block: bool = False,
):
    """Fetch a platform page at Tier 3 when the browser is on, else Tier 1."""
    settings = getattr(fetcher, "settings", None)
    tier3 = bool(getattr(settings, "browser_enabled", False))
    p_kw = _pause_kwargs(fetcher, pause_on_block)
    if tier3:
        try:
            return await fetcher.fetch(
                url, min_tier=3, max_tier=3, use_cache=use_cache, purpose=purpose, **p_kw
            )
        except FetchError:
            # Browser unavailable or refused by policy: fall back once to HTTP.
            return await fetcher.fetch(
                url, min_tier=1, max_tier=1, use_cache=use_cache, purpose=purpose, **p_kw
            )
    return await fetcher.fetch(
        url, min_tier=1, max_tier=1, use_cache=use_cache, purpose=purpose, **p_kw
    )


def _pause_kwargs(fetcher, pause_on_block: bool) -> dict[str, object]:
    """Pass pause_on_block only when fetcher.fetch accepts it (safe for test doubles)."""
    try:
        sig = inspect.signature(fetcher.fetch)
        if "pause_on_block" in sig.parameters or any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
        ):
            return {"pause_on_block": pause_on_block}
    except (TypeError, ValueError):
        pass
    return {}


def slugify_term(term: str) -> str:
    """Turn a search phrase like 'ai/ml intern' into a clean hyphenated URL slug."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", term.lower()).strip("-")
    return cleaned or "software-engineer"


async def fetch_platform_endpoints(
    fetcher,
    urls: list[str],
    parse_fn,
    *,
    purpose: str = "job",
) -> list[Job]:
    """Try multiple endpoints for a board, refreshing stale empty-SSR cache hits automatically."""
    jobs: list[Job] = []
    seen: set[str] = set()
    for url in urls:
        try:
            resp = await fetch_platform(fetcher, url, purpose=purpose, pause_on_block=False)
        except (FetchError, Exception):  # noqa: BLE001
            continue
        base = getattr(resp, "final_url", url) or url
        parsed = parse_fn(resp.html or "", base_url=base)
        if not parsed and getattr(resp, "from_cache", False):
            try:
                resp = await fetch_platform(
                    fetcher, url, purpose=purpose, use_cache=False, pause_on_block=False
                )
                base = getattr(resp, "final_url", url) or url
                parsed = parse_fn(resp.html or "", base_url=base)
            except (FetchError, Exception):  # noqa: BLE001
                parsed = []
        for job in parsed:
            if job.url not in seen:
                seen.add(job.url)
                jobs.append(job)
        if parsed:
            break
    return jobs


async def discover_platform_contingent(
    fetcher,
    *,
    board_name: str,
    urls: list[str],
    parse_fn,
    query_terms: list[str],
    location: str = "Bengaluru",
    guest_fn=None,
    dork_domain: str = "",
    purpose: str = "job",
) -> list[Job]:
    """Contingent escalation waterfall to minimize resources and avoid unnecessary logins:

    1. Rung 1 (Zero-browser logged-out): guest API + wide-web search dorks.
    2. Rung 2 (Stealth HTTP logged-out): Tier 1 (curl_cffi/scrapling) -> Tier 2 (Obscura).
    3. Rung 3 (Browser — last resort only): Tier 3 headed browser (login only if authwalled).
    """
    from urllib.parse import urlsplit

    from konnekt import telemetry
    from konnekt.site_ledger import record_site_intel
    from konnekt.sources.search_jobs import _fetch_search_board_dorks

    settings = getattr(fetcher, "settings", None)
    db_path = getattr(settings, "db_path", None)
    jobs: list[Job] = []

    # Rung 1a: Optional logged-out guest API (e.g. LinkedIn jobs-guest)
    if guest_fn is not None:
        for term in query_terms[:2]:
            telemetry.emit("SEARCH", f"[{board_name}] Rung 1 guest API: '{term}' ({location})")
            try:
                guest_jobs = await guest_fn(term, location, fetcher)
                jobs.extend(guest_jobs)
            except Exception:  # noqa: BLE001
                continue
        if jobs:
            telemetry.emit(
                "JOB", f"[{board_name}] Rung 1 guest yielded {len(jobs)} jobs (0 browser)"
            )
            return jobs

    # Rung 1b: Wide-web search dorks (SearXNG / DDG / ddgs / Bing / Mojeek / Browser)
    if dork_domain:
        for term in query_terms[:2]:
            dork = f'site:{dork_domain} "{term}" "{location}"'
            telemetry.emit("SEARCH", f"[{board_name}] Rung 1 search dork: {dork}")
            try:
                dork_jobs = await _fetch_search_board_dorks(
                    dork, board_name, term, location, fetcher
                )
                jobs.extend(dork_jobs)
            except Exception:  # noqa: BLE001
                continue
        if jobs:
            telemetry.emit(
                "JOB", f"[{board_name}] Rung 1 search yielded {len(jobs)} jobs (0 browser)"
            )
            return jobs

    # Rung 2: Stealth HTTP / Obscura (Tier 1 -> Tier 2, logged-out)
    browser_on = bool(getattr(settings, "browser_enabled", False))
    for url in urls:
        telemetry.emit(
            "TIER2",
            f"[{board_name}] Rung 1 exhausted; trying stealth HTTP/Obscura -> {url}",
        )
        try:
            page = await fetcher.fetch(
                url,
                min_tier=1,
                max_tier=2,
                purpose=purpose,
                **_pause_kwargs(fetcher, not browser_on),
            )
            parsed = parse_fn(page.html or "", base_url=getattr(page, "final_url", url) or url)
            if parsed:
                jobs.extend(parsed)
                if db_path:
                    record_site_intel(
                        db_path,
                        domain_or_url=url,
                        html=page.html or "",
                        job_path=urlsplit(url).path or "/",
                        tier=getattr(page, "tier", 1),
                    )
        except Exception as exc:  # noqa: BLE001
            if browser_on and "Blocked" in type(exc).__name__:
                break
            continue
    if jobs:
        telemetry.emit("JOB", f"[{board_name}] Rung 2 stealth yielded {len(jobs)} jobs (0 login)")
        return jobs

    # Rung 3: Tier 3 Browser (ONLY reached when Rung 1 & 2 are completely exhausted)
    if browser_on:
        for url in urls:
            telemetry.emit(
                "TIER3",
                f"[{board_name}] Rungs 1+2 exhausted; escalating to Tier 3 browser -> {url}",
            )
            try:
                page = await fetcher.fetch(
                    url,
                    min_tier=3,
                    max_tier=3,
                    purpose=purpose,
                    **_pause_kwargs(fetcher, False),
                )
                parsed = parse_fn(page.html or "", base_url=getattr(page, "final_url", url) or url)
                if parsed:
                    jobs.extend(parsed)
                    if db_path:
                        record_site_intel(
                            db_path,
                            domain_or_url=url,
                            html=page.html or "",
                            job_path=urlsplit(url).path or "/",
                            tier=3,
                        )
            except Exception:  # noqa: BLE001
                continue
    return jobs


def search_terms(profile, limit: int = 3) -> list[str]:
    titles = getattr(profile, "target_titles", None) or []
    cleaned = [title.strip() for title in titles if str(title).strip()]
    return cleaned[:limit] or ["software engineer"]


def profile_localities(profile) -> list[str]:
    if profile is None:
        return []
    locs = (
        getattr(profile, "localities", None)
        or getattr(profile, "location_preferences", None)
        or []
    )
    return [str(loc).strip() for loc in locs if str(loc).strip()]


def wants_bangalore(profile) -> bool:
    return any(
        "bangalore" in loc.lower() or "bengaluru" in loc.lower()
        for loc in profile_localities(profile)
    )
