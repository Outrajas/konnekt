"""Hirist job source (India tech jobs)."""
from __future__ import annotations

import json

from konnekt.models import Job
from konnekt.seniority import infer_seniority
from konnekt.sources.platforms import (
    fetch_platform_endpoints,
    parse_platform_page,
    search_terms,
    slugify_term,
    wants_bangalore,
)


def parse_hirist(
    raw: str | dict, *, profile=None, base_url: str = "https://www.hirist.tech"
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
                source="hirist",
                base_url=base_url,
                anchor_pattern=r"/j/",
            )
    else:
        data = raw

    items = data.get("jobs", []) if isinstance(data, dict) else []
    jobs: list[Job] = []
    for item in items:
        title = (item.get("title") or "").strip()
        company = (item.get("company") or item.get("companyName") or "").strip()
        url = (item.get("url") or item.get("jobUrl") or "").strip()
        if not (title and company and url):
            continue

        desc = item.get("description") or ""
        loc = item.get("location") or item.get("locations") or "India"
        if isinstance(loc, list):
            loc = ", ".join(str(x) for x in loc)

        slug = "".join(c if c.isalnum() else "-" for c in company.lower()).strip("-")
        domain = f"{slug}.hirist" if slug else "unknown.hirist"

        jobs.append(Job(
            company=company,
            domain=domain,
            title=title,
            url=url,
            location=str(loc),
            description=str(desc)[:8000],
            source="hirist",
            seniority=infer_seniority(title, str(desc)),
        ))
    return jobs


async def fetch_hirist_jobs(profile, *, fetcher=None) -> list[Job]:
    from konnekt.config import settings
    from konnekt.sources.search_jobs import _fetch_search_board_dorks
    from konnekt.web.fetcher import Fetcher

    router = fetcher or Fetcher(settings)
    city = "bangalore" if wants_bangalore(profile) else "india"
    jobs: list[Job] = []
    seen: set[str] = set()
    terms = search_terms(profile, limit=2)
    for term in terms:
        slug = slugify_term(term)
        urls = [
            f"https://www.hirist.tech/k/{slug}-jobs-in-{city}.html",
            f"https://www.hirist.com/k/{slug}-jobs",
            "https://www.hirist.com/k/machine-learning-jobs",
            "https://www.hirist.com/c/ai-ml-jobs",
        ]
        for job in await fetch_platform_endpoints(
            router,
            urls,
            lambda h, base_url=urls[0]: parse_hirist(h, profile=profile, base_url=base_url),
        ):
            if job.url not in seen:
                seen.add(job.url)
                jobs.append(job)
    if not jobs:
        for term in terms[:1]:
            dork_jobs = await _fetch_search_board_dorks(
                f'site:hirist.com/j "{term}" "{city}"', "hirist", term, city, router
            )
            for job in dork_jobs:
                if job.url not in seen:
                    seen.add(job.url)
                    jobs.append(job)
    return jobs