"""Foundit job source."""
from __future__ import annotations

import json
from urllib.parse import quote_plus

from konnekt.models import Job
from konnekt.seniority import infer_seniority
from konnekt.sources.platforms import (
    fetch_platform_endpoints,
    parse_platform_page,
    search_terms,
    slugify_term,
    wants_bangalore,
)


def parse_foundit(
    raw: str | dict, *, profile=None, base_url: str = "https://www.foundit.in"
) -> list[Job]:
    if isinstance(raw, str):
        stripped = raw.lstrip()
        if stripped.startswith(("{", "[")):
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = None
        else:
            data = None
        if data is None:
            return parse_platform_page(
                raw,
                source="foundit",
                base_url=base_url,
                anchor_pattern=r"/job/",
            )
    else:
        data = raw

    items = []
    if isinstance(data, dict):
        items = data.get("jobList") or (data.get("jobSearchResponse") or {}).get("data") or []
    jobs: list[Job] = []
    for item in items:
        title = (item.get("jobTitle") or item.get("title") or "").strip()
        company = (item.get("companyName") or "").strip()
        url = (item.get("jobUrl") or item.get("url") or "").strip()
        if not (title and company and url):
            continue

        desc = item.get("description") or item.get("jobDesc") or ""
        loc = item.get("location") or "India"
        slug = "".join(c if c.isalnum() else "-" for c in company.lower()).strip("-")
        domain = f"{slug}.foundit" if slug else "unknown.foundit"

        jobs.append(Job(
            company=company,
            domain=domain,
            title=title,
            url=url,
            location=str(loc),
            description=str(desc)[:8000],
            source="foundit",
            seniority=infer_seniority(title, str(desc)),
        ))
    return jobs


async def fetch_foundit_jobs(profile, *, fetcher=None) -> list[Job]:
    from konnekt.config import settings
    from konnekt.sources.search_jobs import _fetch_search_board_dorks
    from konnekt.web.fetcher import Fetcher

    router = fetcher or Fetcher(settings)
    city = "Bengaluru" if wants_bangalore(profile) else "India"
    jobs: list[Job] = []
    seen: set[str] = set()
    terms = search_terms(profile, limit=2)
    for term in terms:
        slug = slugify_term(term)
        urls = [
            f"https://www.foundit.in/srp/results?query={quote_plus(term)}&locations={quote_plus(city)}&experienceRanges=0~1",
            f"https://www.foundit.in/search/{slug}-jobs-in-{city.lower()}",
        ]
        for job in await fetch_platform_endpoints(
            router,
            urls,
            lambda h, base_url=urls[0]: parse_foundit(h, profile=profile, base_url=base_url),
        ):
            if job.url not in seen:
                seen.add(job.url)
                jobs.append(job)
    if not jobs:
        for term in terms[:2]:
            dork_jobs = await _fetch_search_board_dorks(
                f'site:foundit.in/job "{term}" "{city}"', "foundit", term, city, router
            )
            for job in dork_jobs:
                if job.url not in seen:
                    seen.add(job.url)
                    jobs.append(job)
    return jobs