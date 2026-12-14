"""OSINT enrichment stage.

Runs maigret / holehe / theHarvester and stores results in a per-domain
cache directory under data/cache/osint/. Draft stage can read this cache
to personalize outreach emails.

Feature-flagged off by default (KONNEKT_OSINT_ENABLED=false).
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from konnekt.osint import (
    HarvesterClient,
    HoleheClient,
    MaigretClient,
    OSINTSettings,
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


def _handle_candidates(name: str) -> list[str]:
    parts = [p.lower() for p in name.strip().split() if p.isalpha()]
    if not parts:
        return []
    handles = ["".join(parts)]
    if len(parts) >= 2:
        handles.append(f"{parts[0]}.{parts[-1]}")
        handles.append(f"{parts[0]}{parts[-1][0]}")
    return handles


def enrich_people_osint(
    people: list[Any],
    domain: str,
    settings: OSINTSettings | None = None,
) -> dict[str, list[dict]]:
    """Run maigret for each person; write results to cache."""
    s = settings or OSINTSettings.from_env()
    if not s.enabled or not s.maigret_enabled:
        return {}

    client = MaigretClient(timeout_s=s.timeout_s)
    out: dict[str, list[dict]] = {}

    for person in people:
        name = getattr(person, "name", None) or str(person)
        handles = _handle_candidates(name)
        profiles = client.find_professional_profiles(handles)
        out[name] = [asdict(p) for p in profiles]
        if profiles:
            logger.info(
                "osint: %d profiles for %s: %s",
                len(profiles), name, [p.platform for p in profiles],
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
        email = getattr(candidate, "email", None) or str(candidate)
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
    """Run theHarvester for domain; write patterns + subdomains to cache."""
    s = settings or OSINTSettings.from_env()
    if not s.enabled or not s.harvester_enabled:
        return {}

    client = HarvesterClient(timeout_s=s.timeout_s)
    patterns = client.email_patterns(domain)
    subdomains = client.passive_subdomains(domain)
    emails = client.passive_emails(domain)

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