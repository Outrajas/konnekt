"""Indeed job discovery through the Tier-3 browser."""

from __future__ import annotations

from urllib.parse import quote_plus
from xml.etree import ElementTree as ET

from konnekt.models import Job
from konnekt.seniority import infer_seniority
from konnekt.sources.linkedin import _dedupe
from konnekt.sources.platforms import (
    _pause_kwargs,
    discover_platform_contingent,
    parse_platform_page,
    search_terms,
    wants_bangalore,
)
from konnekt.web.fetcher import Fetcher

SEARCH = "https://in.indeed.com/jobs?q={query}&l={location}&fromage=7&sort=date"
RSS_SEARCH = "https://in.indeed.com/rss?q={query}&l={location}&fromage=7&sort=date"


def _indeed_location(profile) -> str:
    if wants_bangalore(profile):
        return "Bengaluru, Karnataka"
    return "India"


def search_urls(profile, *, limit: int = 3) -> list[str]:
    loc = quote_plus(_indeed_location(profile))
    return [
        SEARCH.format(query=quote_plus(term), location=loc)
        for term in search_terms(profile, limit)
    ]


def _parse_indeed_rss(xml_text: str) -> list[Job]:
    if "<item" not in xml_text.lower():
        return []
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError:
        return []
    jobs: list[Job] = []
    for item in root.findall(".//item"):
        title_raw = (item.findtext("title") or "").strip()
        url = (item.findtext("link") or "").strip()
        if not (title_raw and url):
            continue
        desc = (item.findtext("description") or "").strip()
        source_node = item.find("source")
        company = (source_node.text or "").strip() if source_node is not None else ""
        title = title_raw
        location = "Bengaluru, India"
        if " - " in title_raw and not company:
            parts = [p.strip() for p in title_raw.split(" - ")]
            if len(parts) >= 3:
                title, company, location = parts[0], parts[-2], parts[-1]
            elif len(parts) == 2:
                title, company = parts[0], parts[1]
        company = company or "Indeed Company"
        slug = "".join(c if c.isalnum() else "-" for c in company.lower()).strip("-")
        jobs.append(
            Job(
                company=company,
                domain=f"{slug}.indeed" if slug else "unknown.indeed",
                title=title,
                url=url,
                location=location,
                description=desc[:8000],
                source="indeed",
                seniority=infer_seniority(title, desc),
            )
        )
    return jobs


def parse_indeed(html: str, *, base_url: str = "https://in.indeed.com") -> list[Job]:
    rss_jobs = _parse_indeed_rss(html)
    if rss_jobs:
        return rss_jobs
    return parse_platform_page(
        html,
        source="indeed",
        base_url=base_url,
        anchor_pattern=r"/viewjob\?jk=|/rc/clk",
    )


async def _fetch_indeed_rss(term: str, location: str, fetcher) -> list[Job]:
    url = RSS_SEARCH.format(query=quote_plus(term), location=quote_plus(location))
    try:
        page = await fetcher.fetch(
            url,
            min_tier=1,
            max_tier=2,
            purpose="job",
            **_pause_kwargs(fetcher, False),
        )
    except Exception:  # noqa: BLE001
        return []
    return _parse_indeed_rss(page.html or "")


async def fetch_indeed_jobs(profile, *, fetcher: Fetcher | None = None) -> list[Job]:
    router = fetcher or Fetcher()
    loc = "Bengaluru" if wants_bangalore(profile) else "India"
    jobs = await discover_platform_contingent(
        router,
        board_name="indeed",
        urls=search_urls(profile),
        parse_fn=parse_indeed,
        query_terms=search_terms(profile, limit=3),
        location=loc,
        guest_fn=_fetch_indeed_rss,
        dork_domain="in.indeed.com",
        purpose="job",
    )
    return _dedupe(jobs)
