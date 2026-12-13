"""Policy-routed Hybrid Job Discovery: LinkedIn Guest API + Wide-Web Search Waterfall."""
from __future__ import annotations

import logging
from urllib.parse import urlencode

from bs4 import BeautifulSoup

from konnekt import telemetry
from konnekt.config import settings
from konnekt.models import Job
from konnekt.seniority import infer_seniority
from konnekt.sources.platforms import profile_localities, wants_bangalore
from konnekt.sources.search import build_search_provider
from konnekt.web.errors import FetchError
from konnekt.web.fetcher import Fetcher

log = logging.getLogger(__name__)


async def _fetch_linkedin_guest(role: str, location: str, router: Fetcher) -> list[Job]:
    """Use LinkedIn's logged-out guest endpoint through the policy router."""
    jobs: list[Job] = []
    params = urlencode({"keywords": role, "location": location, "start": 0, "f_TPR": "r604800"})
    url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?{params}"

    try:
        resp = await router.fetch(
            url,
            min_tier=1,
            max_tier=1,
            purpose="search-snippet-miss",
        )
        soup = BeautifulSoup(resp.html or "", "html.parser")
        for card in soup.find_all("li"):
            title_el = card.find("h3", class_="base-search-card__title")
            company_el = card.find("h4", class_="base-search-card__subtitle")
            location_el = card.find("span", class_="job-search-card__location")
            link_el = card.find("a", class_="base-card__full-link")
            if title_el and company_el and link_el and link_el.get("href"):
                title = title_el.get_text(strip=True)
                company = company_el.get_text(strip=True)
                loc = location_el.get_text(strip=True) if location_el else location
                job_url = str(link_el["href"]).split("?")[0]
                slug = "".join(c if c.isalnum() else "-" for c in company.lower()).strip("-")
                jobs.append(
                    Job(
                        company=company,
                        domain=f"{slug}.linkedin" if slug else "unknown.linkedin",
                        title=title,
                        url=job_url,
                        location=loc,
                        description="",
                        source="linkedin-guest",
                        seniority=infer_seniority(title, ""),
                    )
                )
    except (FetchError, Exception) as exc:  # noqa: BLE001
        telemetry.emit("WARN", f"LinkedIn Guest API skipped: {type(exc).__name__}: {exc}")
        log.warning("LinkedIn Guest API failed: %s", exc)
    return jobs


async def _fetch_search_board_dorks(
    dork: str, board_name: str, role: str, location: str, router: Fetcher
) -> list[Job]:
    """Use the spanning-set SearchProvider waterfall for board discovery."""
    jobs: list[Job] = []
    provider_name, provider = build_search_provider(router.settings, fetcher=router)
    try:
        hits = await provider.search(dork)
        for hit in hits:
            parts = [p.strip() for p in hit.title.split("-") if p.strip()]
            job_title = parts[0] if parts else role
            company = parts[1] if len(parts) > 1 else board_name.title()
            for noise in (
                "|",
                "LinkedIn",
                "Glassdoor",
                "Indeed",
                "Naukri.com",
                "foundit.in",
                "Foundit",
                "hirist.com",
                "Hirist",
                "Welcome to the Jungle",
                "Cutshort",
            ):
                company = company.replace(noise, "")
            company = company.strip() or board_name.title()
            slug = "".join(c if c.isalnum() else "-" for c in company.lower()).strip("-")
            jobs.append(
                Job(
                    company=company,
                    domain=f"{slug}.{board_name}" if slug else f"unknown.{board_name}",
                    title=job_title[:200],
                    url=hit.url,
                    location=location,
                    description=hit.snippet[:2000],
                    source=f"{provider_name}-{board_name}",
                    seniority=infer_seniority(job_title, hit.snippet),
                )
            )
    except Exception as exc:  # noqa: BLE001
        telemetry.emit("WARN", f"Search dork failed for {board_name}: {type(exc).__name__}")
        log.warning("Search dork failed for %s: %s", board_name, exc)
    return jobs


async def fetch_serp_jobs(profile, *, fetcher=None) -> list[Job]:
    router = fetcher or Fetcher(settings)
    roles = getattr(profile, "target_titles", None) or ["ai intern", "data science intern"]
    localities = profile_localities(profile)
    location = (
        "Bengaluru"
        if wants_bangalore(profile)
        else (localities[0] if localities else "India")
    )

    all_jobs: list[Job] = []
    for role in roles[:2]:
        telemetry.emit("SEARCH", f"LinkedIn guest query='{role}' loc='{location}'")
        all_jobs.extend(await _fetch_linkedin_guest(role, location, router))

    primary_role = roles[0]
    dorks = {
        "glassdoor": f'site:glassdoor.co.in "{primary_role}" "{location}"',
        "naukri": f'site:naukri.com "{primary_role}" "{location}"',
        "indeed": f'site:in.indeed.com "{primary_role}" "{location}"',
        "wellfound": f'site:wellfound.com/jobs "{primary_role}" "{location}"',
    }
    for board, dork in dorks.items():
        board_jobs = await _fetch_search_board_dorks(dork, board, primary_role, location, router)
        all_jobs.extend(board_jobs)

    seen: set[str] = set()
    unique_jobs: list[Job] = []
    for job in all_jobs:
        if job.url not in seen:
            seen.add(job.url)
            unique_jobs.append(job)
    return unique_jobs
