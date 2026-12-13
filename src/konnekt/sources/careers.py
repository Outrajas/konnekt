"""Role-title extraction from public company careers pages."""

from __future__ import annotations

import logging
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from konnekt import telemetry
from konnekt.models import Job
from konnekt.web.extract import registrable_domain

log = logging.getLogger(__name__)

_HEADING_DENYLIST = re.compile(
    r"^(careers?|benefits?|our culture|culture|perks?|why (work|join).*|about( us)?|"
    r"life at.*|values|our values|mission|vision|faq|contact( us)?|"
    r"have a (specific|question).*|questions?\??|"
    r"page not found|404( not found)?|not found|error 404|"
    r"team engagement|company-wide events|company kick-off|quarterly all hands|"
    r"equal opportunity.*|eoe|privacy.*|terms?)$",
    re.IGNORECASE,
)


def _same_registrable_domain(link: str, company_domain: str) -> bool:
    host = (urlsplit(link).hostname or "").strip().lower()
    if not host or not company_domain:
        return True
    return registrable_domain(host) == registrable_domain(company_domain)


def _is_job_heading(text: str, link: str | None, company_domain: str) -> bool:
    cleaned = " ".join((text or "").split()).strip()
    if len(cleaned) < 4 or _HEADING_DENYLIST.match(cleaned):
        return False
    if link:
        if "myworkdayjobs.com" in link.lower():
            return False
        if not _same_registrable_domain(link, company_domain):
            return False
    return True


def parse_careers_page(html: str, company: str, domain: str, url: str) -> list[Job]:
    from konnekt.web.parse_adaptive import (
        extract_career_links_adaptive,
        extract_jsonld_jobs,
    )

    jsonld_jobs = extract_jsonld_jobs(html, company, domain, url)
    if jsonld_jobs:
        return jsonld_jobs

    soup = BeautifulSoup(html, "lxml")
    page_title = (soup.title.get_text(" ", strip=True) if soup.title else "").lower()
    if "page not found" in page_title or "404 not found" in page_title:
        log.debug("careers: skipping 404/placeholder title=%r url=%s", page_title, url)
        return []
    shell = not soup.get_text(" ", strip=True) and bool(soup.find("script"))
    if shell:
        return []

    has_workday = any(
        "myworkdayjobs.com" in str(a.get("href") or "").lower()
        for a in soup.find_all("a", href=True)
    )
    if has_workday:
        telemetry.emit("WARN", f"ats=workday_unsupported domain={domain}")
        log.info("ats=workday_unsupported domain=%s url=%s", domain, url)

    seen: set[str] = set()
    jobs: list[Job] = []
    for heading in soup.find_all(["h1", "h2", "h3"]):
        title = " ".join(heading.get_text(" ", strip=True).split())
        if title.lower() in seen:
            continue
        anchor = heading.find_parent("a") or heading.find_next("a", href=True)
        job_url = str(anchor.get("href")) if anchor else url
        if anchor and job_url.startswith("/"):
            job_url = urljoin(url, job_url)
        if anchor and job_url.startswith("#"):
            job_url = url
        if not _is_job_heading(title, job_url if anchor else None, domain):
            continue
        seen.add(title.lower())
        jobs.append(
            Job(
                company=company,
                domain=domain,
                title=title,
                url=job_url,
                source="careers-page",
            )
        )
    if jobs:
        return jobs
    if has_workday:
        return []
    adaptive = extract_career_links_adaptive(html, company, domain, url)
    return [
        j for j in adaptive if _is_job_heading(j.title, j.url, domain)
    ]


def is_js_shell(html: str) -> bool:
    soup = BeautifulSoup(html, "lxml")
    text = soup.get_text(" ", strip=True)
    return len(text) < 80 and bool(soup.find("script"))
