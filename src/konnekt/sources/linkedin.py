"""LinkedIn job discovery through the Tier-3 browser.

LinkedIn is the one platform in this project that needs a real browser: the
guest job search renders client-side, and the personalised surfaces sit behind
the operator's own signed-in profile. Nothing here logs in programmatically â€”
the persistent browser profile is signed in once, by hand.
"""

from __future__ import annotations

from urllib.parse import quote_plus

from konnekt.models import Job
from konnekt.sources.platforms import (
    discover_platform_contingent,
    parse_platform_page,
    search_terms,
    wants_bangalore,
)
from konnekt.web.fetcher import Fetcher

SEARCH = (
    "https://www.linkedin.com/jobs/search"
    "?keywords={query}&location={location}&f_TPR=r604800&sortBy=DD&f_AL=true"
)


def _linkedin_location(profile) -> str:
    if wants_bangalore(profile):
        return "Bengaluru, Karnataka, India"
    return "India"


def search_urls(profile, *, limit: int = 3) -> list[str]:
    loc = quote_plus(_linkedin_location(profile))
    return [
        SEARCH.format(query=quote_plus(term), location=loc)
        for term in search_terms(profile, limit)
    ]


def parse_linkedin(html: str, *, base_url: str = "https://www.linkedin.com") -> list[Job]:
    return parse_platform_page(
        html,
        source="linkedin",
        base_url=base_url,
        anchor_pattern=r"/jobs/view/",
    )


async def fetch_linkedin_jobs(profile, *, fetcher: Fetcher | None = None) -> list[Job]:
    from konnekt.sources.search_jobs import _fetch_linkedin_guest

    router = fetcher or Fetcher()
    loc = "Bengaluru" if wants_bangalore(profile) else "India"
    jobs = await discover_platform_contingent(
        router,
        board_name="linkedin",
        urls=search_urls(profile),
        parse_fn=parse_linkedin,
        query_terms=search_terms(profile, limit=3),
        location=loc,
        guest_fn=_fetch_linkedin_guest,
        dork_domain="in.linkedin.com/jobs",
        purpose="search-snippet-miss",
    )
    return _dedupe(jobs)


def _dedupe(jobs: list[Job]) -> list[Job]:
    seen: set[str] = set()
    unique: list[Job] = []
    for job in jobs:
        if job.url in seen:
            continue
        seen.add(job.url)
        unique.append(job)
    return unique
