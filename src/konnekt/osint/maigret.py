"""Maigret integration - professional profiles only.

Maigret checks 3000+ sites for a username. We filter results to a
strict allowlist of professional platforms. Personal social hits
(Facebook, Instagram, TikTok, etc.) are discarded even if Maigret
found them.

Binary missing -> returns empty list, logs warning. Never crashes.
"""

from __future__ import annotations

import json
import logging
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from konnekt.osint._binary import resolve_binary

logger = logging.getLogger(__name__)

_PROFESSIONAL_DOMAINS: tuple[str, ...] = (
    "github.com", "gitlab.com", "bitbucket.org",
    "dev.to", "hashnode.com", "medium.com",
    "kaggle.com", "huggingface.co",
    "stackoverflow.com", "stackexchange.com",
    "scholar.google.com", "researchgate.net", "orcid.org",
    "arxiv.org", "semanticscholar.org",
    "linkedin.com", "wellfound.com",
)

_REJECTED_DOMAINS: tuple[str, ...] = (
    "facebook.com", "instagram.com", "x.com", "twitter.com",
    "tiktok.com", "snapchat.com", "reddit.com",
    "pinterest.com", "tumblr.com", "threads.net",
)


_MAIGRET_PROFESSIONAL_SITES: tuple[str, ...] = (
    "GitHub",
    "GitHubGist",
    "GitLab",
    "Bitbucket",
    "Kaggle",
    "Medium",
    "DevTo",
    "Hashnode",
    "StackOverflow",
    "HuggingFace",
    "DockerHub",
    "ORCID",
    "ResearchGate",
)


@dataclass
class ProfessionalProfile:
    platform: str
    url: str
    display_name: str | None = None
    bio: str | None = None


def _domain_of(url: str) -> str:
    low = url.lower()
    if "://" in low:
        low = low.split("://", 1)[1]
    host = low.split("/", 1)[0].split(":", 1)[0]
    return host[4:] if host.startswith("www.") else host


def _host_matches(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def _is_professional(url: str) -> bool:
    if not url:
        return False
    low = url.lower()
    if "/filter?search=" in low or "/search?" in low or "/users/filter" in low:
        return False
    domain = _domain_of(url)
    if _host_matches(domain, _REJECTED_DOMAINS):
        return False
    return _host_matches(domain, _PROFESSIONAL_DOMAINS)


def corroborates_person(
    profile: ProfessionalProfile | dict,
    full_name: str,
    company_name: str = "",
    domain: str = "",
) -> bool:
    """Return True if profile metadata plausibly matches the target person/company."""
    if isinstance(profile, dict):
        disp = str(profile.get("display_name") or "").lower()
        bio = str(profile.get("bio") or "").lower()
    else:
        disp = (profile.display_name or "").lower()
        bio = (profile.bio or "").lower()

    comp = (company_name or "").strip().lower()
    dom_stem = (domain or "").strip().lower().split(".", 1)[0]
    text = f"{disp} {bio}"
    if comp and len(comp) >= 3 and comp in text:
        return True
    if dom_stem and len(dom_stem) >= 4 and dom_stem in text:
        return True

    tokens = [t.lower() for t in full_name.split() if len(t) >= 2]
    if len(tokens) >= 2 and all(tok in disp for tok in tokens):
        return True
    return False


class MaigretClient:
    """Filter Maigret output to professional profiles."""

    def __init__(self, timeout_s: int = 30) -> None:
        self.timeout_s = timeout_s

    def find_professional_profiles(
        self, username_candidates: list[str]
    ) -> list[ProfessionalProfile]:
        results: list[ProfessionalProfile] = []
        seen_urls: set[str] = set()
        for handle in username_candidates:
            if not handle or len(handle) < 3:
                continue
            raw = self._run(handle)
            for hit in raw:
                url = hit.get("url") or ""
                if not _is_professional(url) or url in seen_urls:
                    continue
                seen_urls.add(url)
                results.append(
                    ProfessionalProfile(
                        platform=hit.get("site", ""),
                        url=url,
                        display_name=hit.get("fullname"),
                        bio=hit.get("bio"),
                    )
                )
        return results

    def _run(self, username: str) -> list[dict]:
        binary = resolve_binary("maigret")
        if not binary:
            logger.warning("maigret binary not found; skipping")
            return []

        with tempfile.TemporaryDirectory(prefix="konnekt_maigret_") as tmp:
            cmd = [
                binary, username,
                "--json", "simple",
                "--timeout", "6",
                "--retries", "0",
                "--no-recursion",
                "--no-color",
                "--no-progressbar",
                "--folderoutput", tmp,
            ]
            for site in _MAIGRET_PROFESSIONAL_SITES:
                cmd.extend(["--site", site])
            try:
                proc = subprocess.run(
                    cmd, capture_output=True, text=True,
                    timeout=self.timeout_s,
                )
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
                logger.warning("maigret run failed for %s: %s", username, e)
                return []

            if proc.returncode != 0:
                logger.debug(
                    "maigret non-zero (%s) for %s: %s",
                    proc.returncode, username, (proc.stderr or "")[:200],
                )

            report_path = Path(tmp) / f"report_{username}_simple.json"
            if not report_path.exists():
                return []
            try:
                data = json.loads(report_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as e:
                logger.warning("maigret JSON parse failed: %s", e)
                return []

        if isinstance(data, dict):
            out: list[dict] = []
            for site, info in data.items():
                if isinstance(info, dict) and info.get("url_user"):
                    ids = ((info.get("status") or {}).get("ids") or {})
                    if not isinstance(ids, dict):
                        ids = {}
                    fullname = (
                        info.get("fullname")
                        or ids.get("fullname")
                        or ids.get("name")
                    )
                    bio_parts = [
                        str(v).strip()
                        for v in (
                            info.get("bio"),
                            ids.get("bio"),
                            ids.get("company"),
                            ids.get("work"),
                            ids.get("occupation"),
                        )
                        if v
                    ]
                    out.append({
                        "site": site,
                        "url": info.get("url_user"),
                        "fullname": fullname,
                        "bio": " | ".join(bio_parts) if bio_parts else None,
                    })
            return out
        if isinstance(data, list):
            return [d for d in data if isinstance(d, dict)]
        return []