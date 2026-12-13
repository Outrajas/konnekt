"""Naukri job source (requires session warming for Akamai)."""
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


def parse_naukri(
    raw: str | dict, *, profile=None, base_url: str = "https://www.naukri.com"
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
                source="naukri",
                base_url=base_url,
                anchor_pattern=r"/job-listings-",
            )
    else:
        data = raw

    # Naukri V2 API structure
    items = (
        (data.get("jobDetails") or data.get("noOfResults") or [])
        if isinstance(data, dict)
        else []
    )
    if not isinstance(items, list):
        items = []
    jobs: list[Job] = []
    for item in items:
        title = (item.get("title") or "").strip()
        company = (item.get("companyName") or "").strip()
        url = (item.get("jdURL") or "").strip()
        if not (title and company and url):
            continue

        desc = item.get("jobDescription") or ""
        loc = item.get("placeholders", [{}])[0].get("label") or "India"
        slug = "".join(c if c.isalnum() else "-" for c in company.lower()).strip("-")
        domain = f"{slug}.naukri" if slug else "unknown.naukri"

        jobs.append(Job(
            company=company,
            domain=domain,
            title=title,
            url=url,
            location=str(loc),
            description=str(desc)[:8000],
            source="naukri",
            seniority=infer_seniority(title, str(desc)),
        ))
    return jobs


async def fetch_naukri_jobs(profile, *, fetcher=None) -> list[Job]:
    from konnekt.config import settings
    from konnekt.web.fetcher import Fetcher

    router = fetcher or Fetcher(settings)
    city = "bengaluru" if wants_bangalore(profile) else "india"
    jobs: list[Job] = []
    seen: set[str] = set()
    for term in search_terms(profile, limit=2):
        slug = slugify_term(term)
        urls = [
            f"https://www.naukri.com/{slug}-jobs-in-{city}?experience=0",
            f"https://www.naukri.com/{slug}-jobs?experience=0",
            (
                f"https://www.naukri.com/jobapi/v3/search?noOfResults=20"
                f"&urlType=search_by_key_loc&searchType=adv&keyword={quote_plus(term)}"
                f"&location={quote_plus(city)}&experience=0"
            ),
        ]
        for job in await fetch_platform_endpoints(
            router,
            urls,
            lambda h, base_url=urls[0]: parse_naukri(h, profile=profile, base_url=base_url),
        ):
            if job.url not in seen:
                seen.add(job.url)
                jobs.append(job)
    return jobs