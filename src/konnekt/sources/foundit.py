"""Foundit job source."""
from __future__ import annotations

import json
from urllib.parse import quote_plus, urljoin

from bs4 import BeautifulSoup

from konnekt.models import Job
from konnekt.seniority import infer_seniority
from konnekt.sources.platforms import (
    fetch_platform_endpoints,
    parse_platform_page,
    search_terms,
    slugify_term,
    wants_bangalore,
)


def _foundit_domain(company: str) -> str:
    slug = "".join(c if c.isalnum() else "-" for c in company.lower()).strip("-")
    return f"{slug}.foundit" if slug else "unknown.foundit"


def _parse_foundit_srp_cards(html: str, *, base_url: str) -> list[Job]:
    """Extract Foundit SRP Vue cards (`div.cardContainer[id]`) when anchors are absent."""
    soup = BeautifulSoup(html, "lxml")
    jobs: list[Job] = []
    seen: set[str] = set()
    for card in soup.select("div.cardContainer[id]"):
        card_id = (card.get("id") or "").strip()
        title_el = card.select_one(".jobTitle")
        company_el = card.select_one(".companyName")
        if not (card_id and title_el and company_el):
            continue
        title = " ".join(title_el.get_text(" ", strip=True).split())
        company = " ".join(company_el.get_text(" ", strip=True).split())
        if not (title and company):
            continue
        job_url = urljoin(base_url, f"/job/{card_id}")
        if job_url in seen:
            continue
        seen.add(job_url)
        loc_el = card.select_one(".details.location")
        loc = " ".join(loc_el.get_text(" ", strip=True).split()) if loc_el else "India"
        desc_el = card.select_one(".cardBody")
        desc = " ".join(desc_el.get_text(" ", strip=True).split()) if desc_el else ""
        jobs.append(
            Job(
                company=company,
                domain=_foundit_domain(company),
                title=title,
                url=job_url,
                location=loc or "India",
                description=desc[:8000],
                source="foundit",
                seniority=infer_seniority(title, desc),
            )
        )
    return jobs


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
            parsed = parse_platform_page(
                raw,
                source="foundit",
                base_url=base_url,
                anchor_pattern=r"/job/",
            )
            return parsed or _parse_foundit_srp_cards(raw, base_url=base_url)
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
        jobs.append(Job(
            company=company,
            domain=_foundit_domain(company),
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