"""Adaptive HTML parsing helpers powered by Scrapling Selector & JSON-LD.

Used as a zero-network deterministic fallback when bespoke ``h1/h2/h3`` or
fixed CSS selectors return empty results on unfamiliar company careers or team
pages.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from konnekt.models import Job, PersonCandidate

_DEFAULT_SELECTOR_DB = Path("data/cache/adaptive_selectors.db")

_NAV_ANCHOR_NOISE = frozenset(
    {
        "about",
        "about us",
        "apply",
        "apply now",
        "blog",
        "careers",
        "contact",
        "contact us",
        "home",
        "jobs",
        "join us",
        "learn more",
        "login",
        "openings",
        "privacy",
        "privacy policy",
        "read more",
        "search",
        "see all",
        "sign in",
        "sign up",
        "terms",
        "view all",
        "view jobs",
    }
)

_CAREER_HREF_HINTS = (
    "/job",
    "/jobs",
    "/career",
    "/careers",
    "/role",
    "/roles",
    "/opening",
    "/openings",
    "/position",
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "workable.com",
    "smartrecruiters.com",
)


def _load_jsonld_objects(html: str) -> list[dict]:
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    objects: list[dict] = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text() or ""
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop(0)
            if isinstance(item, dict):
                if "@graph" in item and isinstance(item["@graph"], list):
                    stack.extend(item["@graph"])
                objects.append(item)
            elif isinstance(item, list):
                stack.extend(item)
    return objects


def _has_type(obj: dict, target: str) -> bool:
    raw = obj.get("@type")
    if isinstance(raw, list):
        return any(str(t).lower() == target.lower() for t in raw)
    return str(raw or "").lower() == target.lower()


def extract_jsonld_jobs(html: str, company: str, domain: str, base_url: str) -> list[Job]:
    """Extract Schema.org ``JobPosting`` JSON-LD entries from HTML."""
    jobs: list[Job] = []
    seen: set[str] = set()
    for obj in _load_jsonld_objects(html):
        if not _has_type(obj, "JobPosting"):
            continue
        title = " ".join(str(obj.get("title") or obj.get("name") or "").split())
        if len(title) < 3:
            continue
        org = obj.get("hiringOrganization")
        org_name = (
            " ".join(str(org.get("name") or "").split())
            if isinstance(org, dict)
            else company
        )
        raw_url = str(obj.get("url") or obj.get("sameAs") or base_url)
        job_url = urljoin(base_url, raw_url)
        key = (title.lower(), job_url.lower())
        if f"{key[0]}|{key[1]}" in seen:
            continue
        seen.add(f"{key[0]}|{key[1]}")
        loc = obj.get("jobLocation")
        location = ""
        if isinstance(loc, dict):
            addr = loc.get("address")
            if isinstance(addr, dict):
                location = ", ".join(
                    str(v)
                    for v in (
                        addr.get("addressLocality"),
                        addr.get("addressRegion"),
                        addr.get("addressCountry"),
                    )
                    if v
                )
        jobs.append(
            Job(
                company=org_name or company,
                domain=domain,
                title=title,
                location=location,
                url=job_url,
                source="careers-jsonld",
            )
        )
    return jobs


def _build_selector(html: str, url: str, storage_path: Path | None):
    from scrapling.core.storage import SQLiteStorageSystem
    from scrapling.parser import Selector

    if storage_path is not None:
        storage_path.parent.mkdir(parents=True, exist_ok=True)
        return Selector(
            html,
            url=url,
            adaptive=True,
            storage=SQLiteStorageSystem,
            storage_args={"storage_file": str(storage_path), "url": url or "about:blank"},
        )
    return Selector(html, url=url, adaptive=False)


def extract_career_links_adaptive(
    html: str,
    company: str,
    domain: str,
    base_url: str,
    *,
    storage_path: Path | None = _DEFAULT_SELECTOR_DB,
) -> list[Job]:
    """Extract career openings via Scrapling adaptive CSS selectors + anchor heuristics."""
    if not html:
        return []
    host_key = (urlsplit(base_url).hostname or domain or "careers").lower()
    seen_titles: set[str] = set()
    jobs: list[Job] = []

    try:
        doc = _build_selector(html, base_url, storage_path)
        adaptive_enabled = storage_path is not None
        selectors = (
            (
                "[data-job] a, [data-job-id] a, .job-card a, .opening a, .career-card a",
                f"{host_key}:job_card",
            ),
            ("a[href]", f"{host_key}:job_anchor"),
        )
        for css_expr, ident in selectors:
            nodes = doc.css(
                css_expr,
                identifier=ident,
                adaptive=adaptive_enabled,
                auto_save=adaptive_enabled,
            )
            for node in nodes:
                href = str(node.attrib.get("href") or "").strip()
                text = " ".join(node.get_all_text(ignore_tags=("script", "style")).split())
                if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                    continue
                low_text = text.lower()
                if len(text) < 4 or len(text) > 120 or low_text in _NAV_ANCHOR_NOISE:
                    continue
                low_href = href.lower()
                if css_expr == "a[href]" and not any(h in low_href for h in _CAREER_HREF_HINTS):
                    continue
                if low_text in seen_titles:
                    continue
                seen_titles.add(low_text)
                jobs.append(
                    Job(
                        company=company,
                        domain=domain,
                        title=text,
                        url=urljoin(base_url, href),
                        source="careers-adaptive",
                    )
                )
            if jobs:
                break
    except Exception:  # noqa: BLE001 - fall back to BS4 if Scrapling storage/selector fails
        soup = BeautifulSoup(html, "lxml")
        for a in soup.find_all("a", href=True):
            href = str(a.get("href") or "").strip()
            text = " ".join(a.get_text(" ", strip=True).split())
            low_text = text.lower()
            if len(text) < 4 or len(text) > 120 or low_text in _NAV_ANCHOR_NOISE:
                continue
            if not any(h in href.lower() for h in _CAREER_HREF_HINTS):
                continue
            if low_text in seen_titles:
                continue
            seen_titles.add(low_text)
            jobs.append(
                Job(
                    company=company,
                    domain=domain,
                    title=text,
                    url=urljoin(base_url, href),
                    source="careers-adaptive",
                )
            )

    return jobs[:50]


def extract_jsonld_people(html: str, base_url: str, company: str) -> list[PersonCandidate]:
    """Extract Schema.org ``Person`` JSON-LD entries from HTML."""
    people: list[PersonCandidate] = []
    seen: set[str] = set()
    for obj in _load_jsonld_objects(html):
        if not _has_type(obj, "Person"):
            continue
        name = " ".join(str(obj.get("name") or "").split())
        if len(name.split()) < 2 or name.lower() in seen:
            continue
        seen.add(name.lower())
        title = " ".join(str(obj.get("jobTitle") or "").split())
        raw_url = str(obj.get("url") or obj.get("sameAs") or base_url)
        people.append(
            PersonCandidate(
                name=name,
                title=title,
                company=company,
                url=urljoin(base_url, raw_url),
                snippet="",
                source="people-jsonld",
            )
        )
    return people[:30]


_CARD_NAME_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z][A-Za-z'.-]+){1,3}$")


def extract_people_adaptive(
    html: str,
    base_url: str,
    company: str,
    *,
    storage_path: Path | None = _DEFAULT_SELECTOR_DB,
) -> list[PersonCandidate]:
    """Extract team/leadership cards via Scrapling adaptive selectors & JSON-LD."""
    jsonld = extract_jsonld_people(html, base_url, company)
    if jsonld:
        return jsonld
    if not html:
        return []
    host_key = (urlsplit(base_url).hostname or "company").lower()
    people: list[PersonCandidate] = []
    seen: set[str] = set()
    try:
        doc = _build_selector(html, base_url, storage_path)
        adaptive_enabled = storage_path is not None
        cards = doc.css(
            "[class*='team'], [class*='member'], [class*='leader'], [class*='founder'], figure",
            identifier=f"{host_key}:team_card",
            adaptive=adaptive_enabled,
            auto_save=adaptive_enabled,
        )
        for card in cards[:80]:
            raw_segments = card.get_all_text(
                separator="\n", ignore_tags=("script", "style")
            ).splitlines()
            text = " | ".join(seg.strip() for seg in raw_segments if seg.strip())
            parts = [p.strip() for p in text.split(" | ") if p.strip()]
            if not parts:
                continue
            name = parts[0]
            if not _CARD_NAME_RE.match(name) or name.lower() in seen:
                continue
            seen.add(name.lower())
            title = parts[1][:100] if len(parts) > 1 and len(parts[1]) < 100 else ""
            people.append(
                PersonCandidate(
                    name=name,
                    title=title,
                    company=company,
                    url=base_url,
                    snippet="",
                    source="people-adaptive",
                )
            )
    except Exception:  # noqa: BLE001
        return []
    return people[:30]
