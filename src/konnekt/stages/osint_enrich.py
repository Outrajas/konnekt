"""OSINT enrichment stage.

Runs maigret / holehe / theHarvester and stores results in a per-domain
cache directory under data/cache/osint/. Draft stage can read this cache
to personalize outreach emails.

Feature-flagged off by default (KONNEKT_OSINT_ENABLED=false).
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from konnekt import clock
from konnekt.db import connect, init_schema
from konnekt.osint import (
    HarvesterClient,
    HoleheClient,
    MaigretClient,
    OSINTSettings,
    corroborates_person,
    fetch_github_corroboration,
)

logger = logging.getLogger(__name__)

_OSINT_CACHE_ROOT = Path("data") / "cache" / "osint"


def _cache_dir(domain: str) -> Path:
    safe = domain.lower().replace("/", "_")
    p = _OSINT_CACHE_ROOT / safe
    p.mkdir(parents=True, exist_ok=True)
    return p


def _write_json(path: Path, data: Any) -> None:
    path.write_text(
        json.dumps(data, indent=2, default=str),
        encoding="utf-8",
    )


def _person_name(person: Any) -> str:
    if isinstance(person, dict):
        name = str(person.get("name") or "").strip()
        if name:
            return name
        first = str(person.get("first_name") or "").strip()
        last = str(person.get("last_name") or "").strip()
        return f"{first} {last}".strip()
    name = getattr(person, "name", None)
    if name:
        return str(name).strip()
    first = str(getattr(person, "first_name", "") or "").strip()
    last = str(getattr(person, "last_name", "") or "").strip()
    return f"{first} {last}".strip() or str(person)


def _person_attr(person: Any, key: str) -> str:
    if isinstance(person, dict):
        return str(person.get(key) or "").strip()
    return str(getattr(person, key, "") or "").strip()


def _handle_candidates(name: str, *, linkedin_url: str = "") -> list[str]:
    parts = [p.lower() for p in name.strip().split() if p.isalpha()]
    handles: list[str] = []
    if parts:
        handles.append("".join(parts))
        if len(parts) >= 2:
            handles.append(f"{parts[0]}.{parts[-1]}")
            handles.append(f"{parts[0]}{parts[-1][0]}")
    if linkedin_url and "linkedin.com/in/" in linkedin_url.lower():
        slug = linkedin_url.lower().split("linkedin.com/in/", 1)[1].strip("/").split("/", 1)[0]
        slug = slug.split("?", 1)[0].strip()
        if slug and len(slug) >= 3 and slug not in handles:
            handles.append(slug)
    return handles


def enrich_people_osint(
    people: list[Any],
    domain: str,
    settings: OSINTSettings | None = None,
    *,
    company_name: str = "",
    github_lookup: bool = True,
) -> dict[str, list[dict]]:
    """Run maigret for each person; write results to cache."""
    s = settings or OSINTSettings.from_env()
    if not s.enabled or not s.maigret_enabled:
        return {}

    client = MaigretClient(timeout_s=s.timeout_s)
    out: dict[str, list[dict]] = {}
    seen_names: set[str] = set()

    for person in people:
        name = _person_name(person)
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        role_title = _person_attr(person, "title")
        linkedin_url = _person_attr(person, "linkedin_url")
        handles = _handle_candidates(name, linkedin_url=linkedin_url)
        profiles = client.find_professional_profiles(handles)
        items: list[dict] = []
        for prof in profiles:
            d = asdict(prof)
            matched = corroborates_person(
                d,
                name,
                company_name=company_name,
                domain=domain,
                role_title=role_title,
                linkedin_url=linkedin_url,
            )
            if (
                not matched
                and github_lookup
                and (d.get("platform") or "").lower() == "github"
            ):
                gh = fetch_github_corroboration(
                    str(d.get("url") or ""),
                    domain=domain,
                    company_name=company_name,
                )
                if gh:
                    if gh.get("display_name") and not d.get("display_name"):
                        d["display_name"] = gh["display_name"]
                    if gh.get("bio") and not d.get("bio"):
                        d["bio"] = gh["bio"]
                    if gh.get("email"):
                        d["email"] = gh["email"]
                    if gh.get("github_orgs"):
                        d["github_orgs"] = gh["github_orgs"]
                    matched = corroborates_person(
                        d,
                        name,
                        company_name=company_name,
                        domain=domain,
                        role_title=role_title,
                        linkedin_url=linkedin_url,
                    )
            d["corroborated"] = matched
            items.append(d)
        out[name] = items
        if items:
            logger.info(
                "osint: %d profiles for %s: %s",
                len(items), name, [p["platform"] for p in items],
            )

    _write_json(_cache_dir(domain) / "profiles.json", {
        "domain": domain,
        "generated_at": datetime.now(UTC).isoformat(),
        "people": out,
    })
    return out


def enrich_email_osint(
    candidates: list[Any],
    domain: str,
    settings: OSINTSettings | None = None,
) -> dict[str, list[str]]:
    """Run holehe for each email; write results to cache."""
    s = settings or OSINTSettings.from_env()
    if not s.enabled or not s.holehe_enabled:
        return {}

    client = HoleheClient(timeout_s=s.timeout_s)
    out: dict[str, list[str]] = {}

    for candidate in candidates:
        email = (
            candidate.get("email")
            if isinstance(candidate, dict)
            else getattr(candidate, "email", None)
        ) or str(candidate)
        if not email or "@" not in email:
            continue
        regs = client.professional_registrations(email)
        out[email] = list(regs.keys())
        if regs:
            logger.info("osint: %s registered on %s", email, list(regs.keys()))

    _write_json(_cache_dir(domain) / "email_signals.json", {
        "domain": domain,
        "generated_at": datetime.now(UTC).isoformat(),
        "emails": out,
    })
    return out


def enrich_domain_osint(
    domain: str,
    settings: OSINTSettings | None = None,
) -> dict[str, Any]:
    """Run theHarvester once for domain; write patterns + subdomains to cache."""
    s = settings or OSINTSettings.from_env()
    if not s.enabled or not s.harvester_enabled:
        return {}

    client = HarvesterClient(timeout_s=s.timeout_s)
    inspected = client.inspect_domain(domain)
    patterns = inspected.get("patterns", {})
    subdomains = inspected.get("hosts", [])
    emails = inspected.get("emails", [])

    payload = {
        "domain": domain,
        "generated_at": datetime.now(UTC).isoformat(),
        "patterns": patterns,
        "subdomains": subdomains,
        "emails": emails[:50],
    }
    _write_json(_cache_dir(domain) / "patterns.json", payload)
    return payload


def load_cached_profiles(domain: str) -> dict[str, list[dict]]:
    cache_file = _cache_dir(domain) / "profiles.json"
    if not cache_file.exists():
        return {}
    try:
        return json.loads(cache_file.read_text(encoding="utf-8")).get("people", {})
    except (OSError, json.JSONDecodeError):
        return {}


def persist_domain_patterns_to_db(
    db_path: Path, domain: str, domain_data: dict[str, Any]
) -> str | None:
    """Persist top non-ambiguous pattern learned by theHarvester into domain_pattern."""
    patterns = domain_data.get("patterns") or {}
    if not isinstance(patterns, dict) or not patterns:
        return None
    valid = [
        (pat, float(freq))
        for pat, freq in patterns.items()
        if pat in {"first.last", "first_last", "first-last"}
    ]
    if not valid:
        return None
    best_pattern = max(valid, key=lambda kv: kv[1])[0]
    norm_dom = domain.strip().lower().rstrip(".")
    sample_count = max(1, len(domain_data.get("emails") or []))
    conn = connect(db_path)
    try:
        init_schema(conn)
        conn.execute(
            """INSERT INTO domain_pattern(domain, pattern, sample_count, last_checked)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(domain) DO NOTHING""",
            (norm_dom, best_pattern, sample_count, clock.utcnow_iso()),
        )
        conn.commit()
    finally:
        conn.close()
    return best_pattern


def persist_profiles_to_db(
    db_path: Path,
    *,
    company_id: int,
    person_ids_by_name: dict[str, int],
    profiles_map: dict[str, list[dict]],
) -> int:
    """Persist corroborated Maigret professional profiles into `evidence`."""
    if not profiles_map:
        return 0
    inserted = 0
    now = clock.utcnow_iso()
    conn = connect(db_path)
    try:
        init_schema(conn)
        for name, profiles in profiles_map.items():
            pid = person_ids_by_name.get(name)
            if pid is None:
                continue
            for prof in profiles:
                if not prof.get("corroborated"):
                    continue
                url = str(prof.get("url") or "").strip()
                platform = str(prof.get("platform") or "").strip()
                disp = str(prof.get("display_name") or "").strip()
                bio = str(prof.get("bio") or "").strip()
                if not url:
                    continue
                kind = "github" if "github" in platform.lower() else "professional_intel"
                detail = bio[:120] if bio else disp[:120]
                val = f"{platform}: {url}" + (f" ({detail})" if detail else "")
                exists = conn.execute(
                    "SELECT 1 FROM evidence WHERE person_id=? AND value=?",
                    (pid, val),
                ).fetchone()
                if exists:
                    continue
                conn.execute(
                    """INSERT INTO evidence
                       (person_id, company_id, kind, value, professional, created_at)
                       VALUES (?, ?, ?, ?, 1, ?)""",
                    (pid, company_id, kind, val, now),
                )
                inserted += 1
        conn.commit()
    finally:
        conn.close()
    return inserted


async def run_osint_domain_hook(
    db_path: Path,
    domain: str,
    settings: OSINTSettings,
) -> dict[str, Any]:
    """Run passive domain OSINT in a worker thread and persist learned patterns."""
    if not settings.enabled or not settings.harvester_enabled:
        return {}
    data = await asyncio.to_thread(enrich_domain_osint, domain, settings)
    persist_domain_patterns_to_db(db_path, domain, data)
    return data


async def run_osint_people_hook(
    db_path: Path,
    *,
    company_id: int,
    company_name: str,
    domain: str,
    people_rows: list[dict[str, Any]],
    settings: OSINTSettings,
) -> tuple[dict[str, list[dict]], int]:
    """Run Maigret in a worker thread and persist corroborated evidence."""
    if not settings.enabled or not settings.maigret_enabled or not people_rows:
        return {}, 0
    id_map: dict[str, int] = {}
    for row in people_rows:
        full_name = _person_name(row)
        if full_name and "id" in row:
            id_map[full_name] = int(row["id"])
    profiles_map = await asyncio.to_thread(
        enrich_people_osint,
        people_rows,
        domain,
        settings,
        company_name=company_name,
    )
    persisted = persist_profiles_to_db(
        db_path,
        company_id=company_id,
        person_ids_by_name=id_map,
        profiles_map=profiles_map,
    )
    return profiles_map, persisted