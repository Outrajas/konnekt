"""Welcome to the Jungle source (Next.js Apollo State)."""
from __future__ import annotations

import json
import re
from urllib.parse import quote_plus

from konnekt.models import Job
from konnekt.seniority import infer_seniority
from konnekt.sources.platforms import (
    fetch_platform_endpoints,
    parse_platform_page,
    search_terms,
    wants_bangalore,
)

_NEXT_DATA_RE = re.compile(
    r'<script[^>]*\bid=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
    re.DOTALL,
)


def parse_wtj(
    raw: str | dict, *, profile=None, base_url: str = "https://www.welcometothejungle.com"
) -> list[Job]:
    if not raw:
        return []
    if isinstance(raw, dict):
        apollo = raw.get("props", {}).get("pageProps", {}).get("apolloState", {}).get("data", {})
    else:
        match = _NEXT_DATA_RE.search(raw)
        if not match:
            return parse_platform_page(
                raw,
                source="wtj",
                base_url=base_url,
                anchor_pattern=r"/companies/[^/]+/jobs/",
            )
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            return parse_platform_page(
                raw,
                source="wtj",
                base_url=base_url,
                anchor_pattern=r"/companies/[^/]+/jobs/",
            )
        props = data.get("props", {}).get("pageProps", {})
        apollo = props.get("apolloState", {}).get("data", {})
    
    jobs: list[Job] = []
    for key, val in apollo.items():
        if not key.startswith("Job:"):
            continue
        title = val.get("title") or ""
        company = val.get("company", {}).get("name") or "WTJ Company"
        company_slug = val.get("company", {}).get("slug")
        job_slug = val.get("slug")
        url = (
            "https://www.welcometothejungle.com/en/companies/"
            f"{company_slug}/jobs/{job_slug}"
        )
        desc = val.get("description") or ""
        
        slug = "".join(c if c.isalnum() else "-" for c in company.lower()).strip("-")
        jobs.append(Job(
            company=company,
            domain=f"{slug}.wtj" if slug else "unknown.wtj",
            title=title,
            url=url,
            location=val.get("location") or "Various",
            description=desc[:8000],
            source="wtj",
            remote=True,
            seniority=infer_seniority(title, desc),
        ))
    return jobs


async def fetch_wtj_jobs(profile, *, fetcher=None) -> list[Job]:
    from konnekt.config import settings
    from konnekt.sources.search_jobs import _fetch_search_board_dorks
    from konnekt.web.fetcher import Fetcher

    router = fetcher or Fetcher(settings)
    jobs: list[Job] = []
    seen: set[str] = set()
    terms = search_terms(profile, limit=2)
    for term in terms:
        urls = [
            f"https://www.welcometothejungle.com/en/jobs?query={quote_plus(term)}",
        ]
        if wants_bangalore(profile):
            urls.insert(
                0,
                f"https://www.welcometothejungle.com/en/jobs?query={quote_plus(term)}"
                "&aroundQuery=Bengaluru%2C+Karnataka%2C+India",
            )
        for job in await fetch_platform_endpoints(
            router,
            urls,
            lambda h, base_url=urls[0]: parse_wtj(h, profile=profile, base_url=base_url),
        ):
            if job.url not in seen:
                seen.add(job.url)
                jobs.append(job)
    if not jobs:
        for term in terms[:1]:
            dork_jobs = await _fetch_search_board_dorks(
                f'site:welcometothejungle.com/en/companies "{term}" jobs',
                "wtj",
                term,
                "Remote",
                router,
            )
            for job in dork_jobs:
                if job.url not in seen:
                    seen.add(job.url)
                    jobs.append(job)
    return jobs