"""Cutshort job source."""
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


def parse_cutshort(
    raw: str | dict, *, profile=None, base_url: str = "https://cutshort.io"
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
                source="cutshort",
                base_url=base_url,
                anchor_pattern=r"/job/",
            )
    else:
        data = raw

    items = data.get("jobs", []) if isinstance(data, dict) else []
    jobs: list[Job] = []
    for item in items:
        title = (item.get("title") or "").strip()
        company = (item.get("companyName") or item.get("company") or "").strip()
        url = (item.get("url") or item.get("jobUrl") or "").strip()
        if not (title and company and url):
            continue

        desc = item.get("description") or ""
        loc = item.get("location") or "India"
        slug = "".join(c if c.isalnum() else "-" for c in company.lower()).strip("-")
        domain = f"{slug}.cutshort" if slug else "unknown.cutshort"

        jobs.append(Job(
            company=company,
            domain=domain,
            title=title,
            url=url,
            location=str(loc),
            description=str(desc)[:8000],
            source="cutshort",
            seniority=infer_seniority(title, str(desc)),
        ))
    return jobs


async def fetch_cutshort_jobs(profile, *, fetcher=None) -> list[Job]:
    from konnekt.config import settings
    from konnekt.web.fetcher import Fetcher

    router = fetcher or Fetcher(settings)
    city = "bangalore" if wants_bangalore(profile) else "india"
    jobs: list[Job] = []
    seen: set[str] = set()
    for term in search_terms(profile, limit=2):
        slug = slugify_term(term)
        urls = [
            f"https://cutshort.io/jobs/{slug}-jobs-in-{city}",
            f"https://cutshort.io/jobs/{slug}-jobs",
            f"https://cutshort.io/jobs?search={quote_plus(term)}&location={quote_plus(city)}",
            "https://cutshort.io/jobs/startup-jobs-in-bangalore-bengaluru",
        ]
        for job in await fetch_platform_endpoints(
            router,
            urls,
            lambda h, base_url=urls[0]: parse_cutshort(h, profile=profile, base_url=base_url),
        ):
            if job.url not in seen:
                seen.add(job.url)
                jobs.append(job)
    return jobs