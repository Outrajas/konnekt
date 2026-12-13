"""Glassdoor job discovery through the Tier-3 browser."""

from __future__ import annotations

from urllib.parse import quote_plus

from konnekt.models import Job
from konnekt.sources.linkedin import _dedupe
from konnekt.sources.platforms import (
    discover_platform_contingent,
    parse_platform_page,
    search_terms,
    wants_bangalore,
)
from konnekt.web.fetcher import Fetcher

SEARCH_INDIA = (
    "https://www.glassdoor.co.in/Job/india-jobs-SRCH_IL.0,5_IN115.htm"
    "?sc.keyword={query}&fromAge=7&sortBy=date_desc"
)
SEARCH_BLR = (
    "https://www.glassdoor.co.in/Job/bengaluru-jobs-SRCH_IL.0,9_IC2940587.htm"
    "?sc.keyword={query}&fromAge=7&sortBy=date_desc"
)


def search_urls(profile, *, limit: int = 2) -> list[str]:
    template = SEARCH_BLR if wants_bangalore(profile) else SEARCH_INDIA
    return [template.format(query=quote_plus(term)) for term in search_terms(profile, limit)]


def parse_glassdoor(html: str, *, base_url: str = "https://www.glassdoor.co.in") -> list[Job]:
    return parse_platform_page(
        html,
        source="glassdoor",
        base_url=base_url,
        anchor_pattern=r"/job-listing/",
    )


async def fetch_glassdoor_jobs(profile, *, fetcher: Fetcher | None = None) -> list[Job]:
    router = fetcher or Fetcher()
    loc = "Bengaluru" if wants_bangalore(profile) else "India"
    jobs = await discover_platform_contingent(
        router,
        board_name="glassdoor",
        urls=search_urls(profile),
        parse_fn=parse_glassdoor,
        query_terms=search_terms(profile, limit=2),
        location=loc,
        dork_domain="glassdoor.co.in",
        purpose="job",
    )
    return _dedupe(jobs)
