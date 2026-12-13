"""startup.jobs board adapter."""

from __future__ import annotations

import json
from urllib.parse import quote_plus

from konnekt.models import Job
from konnekt.seniority import infer_seniority
from konnekt.sources.platforms import fetch_platform_endpoints, parse_platform_page, search_terms


def parse_startup_jobs(raw: str | dict, *, base_url: str = "https://startup.jobs") -> list[Job]:
    if not raw:
        return []
    if isinstance(raw, dict) or (isinstance(raw, str) and raw.lstrip().startswith(("{", "["))):
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            items = data.get("jobs") or data.get("hits") or []
            jobs: list[Job] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                title = (item.get("title") or "").strip()
                company = (item.get("company_name") or item.get("company") or "").strip()
                url = (item.get("url") or "").strip()
                if not (title and company and url):
                    continue
                loc = str(item.get("location") or "Remote")
                desc = str(item.get("description") or "")[:8000]
                slug = "".join(c if c.isalnum() else "-" for c in company.lower()).strip("-")
                jobs.append(
                    Job(
                        company=company,
                        domain=f"{slug}.startupjobs" if slug else "unknown.startupjobs",
                        title=title,
                        url=url,
                        location=loc,
                        description=desc,
                        source="startup.jobs",
                        remote="remote" in (title + " " + loc).lower(),
                        seniority=infer_seniority(title, desc),
                    )
                )
            if jobs:
                return jobs
    return parse_platform_page(
        str(raw),
        source="startup.jobs",
        base_url=base_url,
        anchor_pattern=r"startup\.jobs/|/jobs/|-\d{4,}",
    )


async def fetch_startup_jobs(profile, *, fetcher=None) -> list[Job]:
    from konnekt.config import settings
    from konnekt.web.fetcher import Fetcher

    router = fetcher or Fetcher(settings)
    terms = search_terms(profile, limit=2)
    jobs: list[Job] = []
    seen: set[str] = set()
    for term in terms:
        urls = [f"https://startup.jobs/?q={quote_plus(term)}"]
        for job in await fetch_platform_endpoints(router, urls, parse_startup_jobs):
            if job.url not in seen:
                seen.add(job.url)
                jobs.append(job)
    return jobs
