"""YC Work at a Startup source."""
from __future__ import annotations

import json
from urllib.parse import urlsplit

from konnekt.models import Job
from konnekt.seniority import infer_seniority
from konnekt.sources.platforms import _pause_kwargs, parse_platform_page


def parse_yc(raw: str | dict | list, *, profile=None) -> list[Job]:
    if isinstance(raw, str):
        stripped = raw.lstrip()
        if not stripped.startswith(("{", "[")):
            return parse_platform_page(
                raw,
                source="yc-startup",
                base_url="https://www.ycombinator.com",
                anchor_pattern=r"/companies/[^/]+/jobs/",
            )
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return []
    else:
        data = raw

    if isinstance(data, list):
        jobs: list[Job] = []
        for item in data:
            if not isinstance(item, dict) or not item.get("isHiring"):
                continue
            name = (item.get("name") or "").strip()
            website = (item.get("website") or "").strip()
            url = (item.get("url") or website).strip()
            if not (name and url):
                continue
            loc = (item.get("all_locations") or "Remote").strip()
            tags = " ".join(item.get("tags") or [])
            one_liner = item.get("one_liner") or ""
            long_desc = item.get("long_description") or ""
            desc = f"{one_liner}\n{long_desc}".strip()
            domain = (urlsplit(website).hostname or "").lower().removeprefix("www.")
            if not domain:
                slug = "".join(c if c.isalnum() else "-" for c in name.lower()).strip("-")
                domain = f"{slug}.yc" if slug else "unknown.yc"
            title = (
                f"Engineering / AI Role ({tags[:40]})"
                if tags
                else "Engineering Role (YC Hiring)"
            )
            jobs.append(
                Job(
                    company=name,
                    domain=domain,
                    title=title,
                    url=f"{url.rstrip('/')}/jobs" if "ycombinator.com/companies/" in url else url,
                    location=loc,
                    description=desc[:8000],
                    source="yc-oss",
                    remote="remote" in (loc + " " + desc).lower(),
                    seniority=infer_seniority(title, desc),
                )
            )
        return jobs

    # YC Algolia returns hits with job data
    hits = data.get("hits", []) if isinstance(data, dict) else []
    jobs = []
    for hit in hits:
        title = hit.get("title") or hit.get("job_title") or ""
        company = hit.get("company_name") or hit.get("company") or "YC Startup"
        url = hit.get("url") or ""
        if not (title and url):
            continue
        desc = hit.get("description") or ""
        slug = "".join(c if c.isalnum() else "-" for c in company.lower()).strip("-")
        jobs.append(Job(
            company=company,
            domain=f"{slug}.yc" if slug else "unknown.yc",
            title=title,
            url=url,
            location=hit.get("location") or "Remote",
            description=desc[:8000],
            source="yc-startup",
            remote=True,
            seniority=infer_seniority(title, desc),
        ))
    return jobs


async def fetch_yc_jobs(profile, *, fetcher=None) -> list[Job]:
    import httpx

    from konnekt import telemetry
    from konnekt.config import settings
    from konnekt.sources.platforms import search_terms
    from konnekt.web.fetcher import Fetcher

    router = fetcher or Fetcher(settings)
    rule = router.policy.resolve("45bwzj1sbz-dsn.algolia.net")
    jobs: list[Job] = []
    seen: set[str] = set()
    if rule.enabled:
        for term in search_terms(profile, limit=2):
            try:
                await router.budget.acquire("45bwzj1sbz-dsn.algolia.net", rule)
                telemetry.emit("TIER1", f"yc-algolia POST query={term}")
                async with httpx.AsyncClient(timeout=20.0) as client:
                    resp = await client.post(
                        "https://45bwzj1sbz-dsn.algolia.net/1/indexes/*/queries",
                        json={"requests": [{"indexName": "jobs", "params": f"query={term}"}]},
                    )
                    resp.raise_for_status()
                    for job in parse_yc(resp.text, profile=profile):
                        if job.url not in seen:
                            seen.add(job.url)
                            jobs.append(job)
            except Exception:  # noqa: BLE001
                continue
    if jobs:
        return jobs

    for url in (
        "https://www.ycombinator.com/jobs",
        "https://www.workatastartup.com/jobs",
        "https://yc-oss.github.io/api/companies/hiring.json",
    ):
        try:
            page = await router.fetch(
                url,
                min_tier=1,
                max_tier=2,
                purpose="job",
                **_pause_kwargs(router, False),
            )
            for job in parse_yc(page.html or "", profile=profile):
                if job.url not in seen:
                    seen.add(job.url)
                    jobs.append(job)
            if jobs:
                break
        except Exception:  # noqa: BLE001
            continue
    return jobs