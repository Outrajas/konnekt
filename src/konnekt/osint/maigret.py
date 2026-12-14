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
import re
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx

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


_EMAIL_RE = re.compile(r"[a-z0-9._%+-]+@([a-z0-9.-]+\.[a-z]{2,})", re.IGNORECASE)
_LINKEDIN_SLUG_RE = re.compile(r"linkedin\.com/in/([a-z0-9._-]+)", re.IGNORECASE)
_ROLE_STOPWORDS = frozenset(
    {"and", "the", "for", "with", "of", "at", "in", "to", "a", "an", "or", "head", "vp"}
)


def _linkedin_slug(value: str) -> str:
    if not value:
        return ""
    m = _LINKEDIN_SLUG_RE.search(value)
    if m:
        return m.group(1).strip("/").lower()
    return ""


def _github_username(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host != "github.com":
        return ""
    segs = [s for s in parts.path.split("/") if s]
    if len(segs) != 1:
        return ""
    user = segs[0].strip()
    if user.lower() in {"topics", "orgs", "settings", "explore", "marketplace"}:
        return ""
    return user


def fetch_github_corroboration(
    profile_url: str,
    *,
    domain: str = "",
    company_name: str = "",
    timeout_s: float = 5.0,
) -> dict[str, object]:
    """Fetch public GitHub user profile + orgs for corroboration (graceful on failure)."""
    username = _github_username(profile_url)
    if not username:
        return {}
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "konnekt-osint",
    }
    info: dict[str, object] = {}
    orgs: list[str] = []
    try:
        resp = httpx.get(
            f"https://api.github.com/users/{username}",
            headers=headers,
            timeout=timeout_s,
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict):
                bio_parts = [
                    str(v).strip()
                    for v in (data.get("bio"), data.get("company"), data.get("blog"))
                    if v
                ]
                info = {
                    "display_name": data.get("name") or None,
                    "bio": " | ".join(bio_parts) if bio_parts else None,
                    "email": data.get("email") or None,
                }
        org_resp = httpx.get(
            f"https://api.github.com/users/{username}/orgs",
            headers=headers,
            timeout=timeout_s,
        )
        if org_resp.status_code == 200 and isinstance(org_resp.json(), list):
            for item in org_resp.json():
                if isinstance(item, dict) and item.get("login"):
                    orgs.append(str(item["login"]).lower())
        dom_stem = (domain or "").strip().lower().split(".", 1)[0]
        comp_slug = re.sub(r"[^a-z0-9-]", "", (company_name or "").strip().lower())
        for slug in {s for s in (dom_stem, comp_slug) if len(s) >= 4}:
            if slug in orgs:
                continue
            mem = httpx.get(
                f"https://api.github.com/orgs/{slug}/public_members/{username}",
                headers=headers,
                timeout=timeout_s,
            )
            if mem.status_code == 204:
                orgs.append(slug)
    except (httpx.HTTPError, ValueError):
        return {}
    if orgs:
        info["github_orgs"] = orgs
    return info


def corroborates_person(
    profile: ProfessionalProfile | dict,
    full_name: str,
    company_name: str = "",
    domain: str = "",
    *,
    role_title: str = "",
    linkedin_url: str = "",
    github_orgs: Iterable[str] = (),
    profile_email: str = "",
) -> bool:
    """Return True if profile metadata plausibly matches the target person/company."""
    if isinstance(profile, dict):
        url = str(profile.get("url") or "")
        disp = str(profile.get("display_name") or "").lower()
        bio = str(profile.get("bio") or "").lower()
        p_email = str(profile_email or profile.get("email") or "").lower()
        orgs_raw = github_orgs or profile.get("github_orgs") or ()
    else:
        url = profile.url or ""
        disp = (profile.display_name or "").lower()
        bio = (profile.bio or "").lower()
        p_email = (profile_email or "").lower()
        orgs_raw = github_orgs

    comp = (company_name or "").strip().lower()
    dom_norm = (domain or "").strip().lower().rstrip(".")
    dom_stem = dom_norm.split(".", 1)[0] if dom_norm else ""
    text = f"{disp} {bio} {p_email}"

    # 1. Company or domain token match in display name / bio / public email
    if comp and len(comp) >= 3 and comp in text:
        return True
    if dom_norm and f"@{dom_norm}" in text:
        return True
    if dom_stem and len(dom_stem) >= 4 and dom_stem in text:
        return True

    # 2. Public email domain match
    for match in _EMAIL_RE.finditer(text):
        em_dom = match.group(1).lower().rstrip(".")
        if dom_norm and (em_dom == dom_norm or em_dom.endswith("." + dom_norm)):
            return True

    # 3. Full name tokens in profile display_name
    name_tokens = [t.lower() for t in full_name.split() if len(t) >= 2]
    if len(name_tokens) >= 2 and all(tok in disp for tok in name_tokens):
        return True

    # 4. Known LinkedIn URL handle match against Maigret's linkedin.com profile hit
    known_li = _linkedin_slug(linkedin_url)
    hit_li = _linkedin_slug(url)
    if known_li and hit_li and known_li == hit_li:
        return True

    # 5. GitHub org membership match
    comp_slug = re.sub(r"[^a-z0-9-]", "", comp)
    orgs_low = {str(o).strip().lower() for o in orgs_raw if o}
    for slug in {s for s in (dom_stem, comp_slug) if len(s) >= 3}:
        if slug in orgs_low:
            return True

    # 6. Bio / title role token match (excluding person's own name words)
    if role_title and text.strip():
        clean_title = role_title.lower()
        for tok in name_tokens:
            clean_title = re.sub(rf"\b{re.escape(tok)}\b", " ", clean_title)
        role_tokens = [
            tok
            for tok in re.findall(r"[a-z0-9-]{3,}", clean_title)
            if tok not in _ROLE_STOPWORDS
        ]
        if len(role_tokens) >= 2 and sum(1 for tok in role_tokens if tok in text) >= 2:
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