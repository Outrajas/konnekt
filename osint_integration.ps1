# ============================================================================
# Konnekt OSINT Integration - 2026-12-14
# Creates professional-profile OSINT modules, CLI verbs, and tandem test.
# Feature-flagged OFF by default. Safe to run once.
# ============================================================================
$ErrorActionPreference = "Stop"

function Write-File {
    param([string]$Path, [string]$Content)
    $full = Join-Path (Get-Location) $Path
    $dir = Split-Path $full -Parent
    if ($dir -and -not (Test-Path $dir)) {
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
    }
    [System.IO.File]::WriteAllText($full, $Content, [System.Text.UTF8Encoding]::new($false))
    Write-Host "  wrote $Path"
}

function Append-File {
    param([string]$Path, [string]$Content)
    $full = Join-Path (Get-Location) $Path
    $existing = if (Test-Path $full) { [System.IO.File]::ReadAllText($full, [System.Text.UTF8Encoding]::new($false)) } else { "" }
    [System.IO.File]::WriteAllText($full, $existing + $Content, [System.Text.UTF8Encoding]::new($false))
    Write-Host "  appended $Path"
}

# ---------------------------------------------------------------------------
# PART 1: Pre-flight - commit anything pending before adding new code
# ---------------------------------------------------------------------------
Write-Host "`n[1/8] Pre-flight check..." -ForegroundColor Cyan
$dirty = git status --porcelain
if ($dirty) {
    Write-Host "  uncommitted changes found - committing pre-OSINT snapshot"
    git add -A
    git commit -m "chore: pre-OSINT snapshot (auto-committed before OSINT integration)"
}
$lastCommit = git rev-parse --short HEAD
Write-Host "  HEAD: $lastCommit"

# Resolve python
$python = ".\.venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    $python = ".\.venv-agent\Scripts\python.exe"
    if (-not (Test-Path $python)) { $python = "python" }
}
Write-Host "  python: $python"

# ---------------------------------------------------------------------------
# PART 2: Write osint package
# ---------------------------------------------------------------------------
Write-Host "`n[2/8] Writing src\konnekt\osint\..." -ForegroundColor Cyan

Write-File "src\konnekt\osint\__init__.py" @'
"""Professional-profile OSINT integrations.

Scope: professional identity verification and work-email discovery
for job-outreach personalization.

Explicitly excluded: personal social platforms, data brokers, breach
databases, credential scraping, robots.txt bypass, automated login.

All three tools are read-only HTTP existence checks. Feature-flagged
off by default (KONNEKT_OSINT_ENABLED=false). Import-safe: no external
dependencies required at import time; missing binaries are handled
gracefully at runtime.
"""

from konnekt.osint.maigret import MaigretClient, ProfessionalProfile
from konnekt.osint.holehe import HoleheClient
from konnekt.osint.harvester import HarvesterClient
from konnekt.osint._settings import OSINTSettings

__all__ = [
    "MaigretClient",
    "ProfessionalProfile",
    "HoleheClient",
    "HarvesterClient",
    "OSINTSettings",
]
'@

Write-File "src\konnekt\osint\_settings.py" @'
"""Self-contained OSINT settings - env-var based, no main Settings dependency."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class OSINTSettings:
    """OSINT feature flags - all off by default for compatibility."""

    enabled: bool = False
    maigret_enabled: bool = True
    holehe_enabled: bool = True
    harvester_enabled: bool = True
    timeout_s: int = 60

    @classmethod
    def from_env(cls) -> "OSINTSettings":
        return cls(
            enabled=_env_bool("KONNEKT_OSINT_ENABLED", False),
            maigret_enabled=_env_bool("KONNEKT_OSINT_MAIGRET_ENABLED", True),
            holehe_enabled=_env_bool("KONNEKT_OSINT_HOLEHE_ENABLED", True),
            harvester_enabled=_env_bool("KONNEKT_OSINT_HARVESTER_ENABLED", True),
            timeout_s=_env_int("KONNEKT_OSINT_TIMEOUT_S", 60),
        )
'@

Write-File "src\konnekt\osint\_binary.py" @'
"""Cross-platform binary resolution for external OSINT tools."""

from __future__ import annotations

import logging
import shutil
import sys
from pathlib import Path

logger = logging.getLogger(__name__)


def resolve_binary(name: str) -> str | None:
    """Resolve an executable name to a full path, with venv fallback.

    Order: 1) shutil.which (PATH), 2) current Python's bin directory
    (works when invoked from venv), 3) None.
    """
    exe = shutil.which(name)
    if exe:
        return exe

    python_dir = Path(sys.executable).parent
    candidates = [python_dir / name]
    if sys.platform == "win32":
        candidates.append(python_dir / f"{name}.exe")
        candidates.append(python_dir / f"{name}.cmd")

    for c in candidates:
        if c.exists():
            return str(c)

    logger.debug("osint binary not found: %s", name)
    return None
'@

Write-File "src\konnekt\osint\maigret.py" @'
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
    host = low.split("/", 1)[0]
    return host[4:] if host.startswith("www.") else host


def _is_professional(url: str) -> bool:
    if not url:
        return False
    domain = _domain_of(url)
    if any(r in domain for r in _REJECTED_DOMAINS):
        return False
    return any(p in domain for p in _PROFESSIONAL_DOMAINS)


class MaigretClient:
    """Filter Maigret output to professional profiles."""

    def __init__(self, timeout_s: int = 60) -> None:
        self.timeout_s = timeout_s

    def find_professional_profiles(
        self, username_candidates: list[str]
    ) -> list[ProfessionalProfile]:
        results: list[ProfessionalProfile] = []
        for handle in username_candidates:
            if not handle or len(handle) < 3:
                continue
            raw = self._run(handle)
            for hit in raw:
                url = hit.get("url") or ""
                if not _is_professional(url):
                    continue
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
                "--timeout", "10",
                "--no-color",
                "--no-progressbar",
                "--folderoutput", tmp,
            ]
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
                    out.append({
                        "site": site,
                        "url": info.get("url_user"),
                        "fullname": info.get("fullname"),
                        "bio": info.get("bio"),
                    })
            return out
        if isinstance(data, list):
            return [d for d in data if isinstance(d, dict)]
        return []
'@

Write-File "src\konnekt\osint\holehe.py" @'
"""Holehe integration - professional-email validation only.

Holehe checks whether an email is registered on platforms via
password-reset probes (using only endpoints the platforms publish
for that purpose). We restrict output to professional/developer
platforms. Personal social hits are discarded.
"""

from __future__ import annotations

import logging
import re
import subprocess

from konnekt.osint._binary import resolve_binary

logger = logging.getLogger(__name__)

_PROFESSIONAL_PLATFORMS: tuple[str, ...] = (
    "github", "gitlab", "bitbucket",
    "stackoverflow", "kaggle", "huggingface",
    "medium", "devto", "hashnode",
    "notion", "figma", "canva",
    "docker", "npm", "pypi",
)

_REJECTED_PLATFORMS: tuple[str, ...] = (
    "facebook", "instagram", "twitter", "tiktok",
    "snapchat", "reddit", "pinterest", "tumblr",
    "spotify", "netflix", "duolingo", "adobe",
    "microsoft", "outlook", "hotmail",
)

_HIT_RE = re.compile(r"^\[\+\]\s*(\S+)", re.MULTILINE)


class HoleheClient:
    """Check whether work-email candidates exist on professional platforms."""

    def __init__(self, timeout_s: int = 45) -> None:
        self.timeout_s = timeout_s

    def professional_registrations(self, email: str) -> dict[str, bool]:
        raw = self._run(email)
        found: dict[str, bool] = {}
        for name in raw:
            low = name.lower()
            if any(r in low for r in _REJECTED_PLATFORMS):
                continue
            if any(p in low for p in _PROFESSIONAL_PLATFORMS):
                found[name] = True
        return found

    def is_likely_real_work_email(
        self, email: str, threshold: int = 1
    ) -> bool:
        return len(self.professional_registrations(email)) >= threshold

    def _run(self, email: str) -> list[str]:
        binary = resolve_binary("holehe")
        if not binary:
            logger.warning("holehe binary not found; skipping")
            return []

        cmd = [binary, email, "--no-color", "--no-clear", "--only-used"]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True,
                timeout=self.timeout_s,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
            logger.warning("holehe run failed for %s: %s", email, e)
            return []

        if proc.returncode != 0:
            logger.debug(
                "holehe non-zero (%s) for %s: %s",
                proc.returncode, email, (proc.stderr or "")[:200],
            )

        hits = _HIT_RE.findall(proc.stdout or "")
        return [h.strip() for h in hits if h.strip()]
'@

Write-File "src\konnekt\osint\harvester.py" @'
"""theHarvester integration - passive company-domain OSINT only.

Runs theHarvester with passive-only sources (bing, duckduckgo).
Never touches the target's servers directly. Returns public emails
and subdomains that passive sources already indexed.

Used to infer email patterns from real emails found in press
releases and public docs.
"""

from __future__ import annotations

import json
import logging
import subprocess
import tempfile
from pathlib import Path

from konnekt.osint._binary import resolve_binary

logger = logging.getLogger(__name__)


class HarvesterClient:
    """Passive-only domain footprint via theHarvester."""

    def __init__(self, timeout_s: int = 120) -> None:
        self.timeout_s = timeout_s

    def passive_emails(self, domain: str) -> list[str]:
        return self._run(domain).get("emails", [])

    def passive_subdomains(self, domain: str) -> list[str]:
        return self._run(domain).get("hosts", [])

    def email_patterns(self, domain: str) -> dict[str, float]:
        emails = self.passive_emails(domain)
        counts: dict[str, int] = {}
        for email in emails:
            local, _, dom = email.partition("@")
            if dom.lower() != domain.lower():
                continue
            pattern = self._classify(local)
            counts[pattern] = counts.get(pattern, 0) + 1
        total = sum(counts.values())
        if total == 0:
            return {}
        return {k: v / total for k, v in counts.items()}

    @staticmethod
    def _classify(local: str) -> str:
        if not local:
            return "other"
        alpha = "".join(c for c in local if c.isalpha())
        if not alpha:
            return "other"
        if "." in local:
            return "first.last"
        if "_" in local:
            return "first_last"
        if "-" in local:
            return "first-last"
        return "firstlast_or_first"

    def _run(self, domain: str) -> dict:
        binary = resolve_binary("theHarvester")
        if not binary:
            logger.warning("theHarvester binary not found; skipping")
            return {}

        with tempfile.TemporaryDirectory(prefix="konnekt_harvester_") as tmp:
            out_file = Path(tmp) / "harvester.json"
            cmd = [
                binary, "-d", domain,
                "-b", "bing,duckduckgo",
                "-f", str(out_file),
                "-l", "100",
            ]
            try:
                proc = subprocess.run(
                    cmd, capture_output=True, text=True,
                    timeout=self.timeout_s,
                )
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
                logger.warning("theHarvester run failed for %s: %s", domain, e)
                return {}

            if proc.returncode != 0:
                logger.debug(
                    "theHarvester non-zero (%s): %s",
                    proc.returncode, (proc.stderr or "")[:200],
                )

            if not out_file.exists():
                return {}
            try:
                data = json.loads(out_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as e:
                logger.warning("theHarvester JSON parse failed: %s", e)
                return {}

        return {
            "emails": list(data.get("emails") or []),
            "hosts": list(data.get("hosts") or []),
        }
'@

# ---------------------------------------------------------------------------
# PART 3: Write osint_enrich stage
# ---------------------------------------------------------------------------
Write-Host "`n[3/8] Writing stages\osint_enrich.py..." -ForegroundColor Cyan

Write-File "src\konnekt\stages\osint_enrich.py" @'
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
from datetime import datetime, timezone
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
        "generated_at": datetime.now(timezone.utc).isoformat(),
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
        "generated_at": datetime.now(timezone.utc).isoformat(),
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
        "generated_at": datetime.now(timezone.utc).isoformat(),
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
'@

# ---------------------------------------------------------------------------
# PART 4: Write cli_osint.py and register in cli.py
# ---------------------------------------------------------------------------
Write-Host "`n[4/8] Writing cli_osint.py + patching cli.py..." -ForegroundColor Cyan

Write-File "src\konnekt\cli_osint.py" @'
"""OSINT CLI commands - registered via cli.py import hook."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import typer

from konnekt.osint import (
    HarvesterClient,
    HoleheClient,
    MaigretClient,
    OSINTSettings,
)

logger = logging.getLogger(__name__)


def _handle_candidates(name: str) -> list[str]:
    parts = [p.lower() for p in name.strip().split() if p.isalpha()]
    if not parts:
        return []
    handles = ["".join(parts)]
    if len(parts) >= 2:
        handles.append(f"{parts[0]}.{parts[-1]}")
        handles.append(f"{parts[0]}{parts[-1][0]}")
    return handles


def register_osint_commands(app: typer.Typer) -> None:
    """Register `osint` and `osint-enrich` verbs on the main Typer app."""

    @app.command("osint")
    def osint_command(
        target: str = typer.Argument(
            ..., help="Person name or email to investigate"
        ),
        domain: str | None = typer.Option(
            None, "--domain", help="Company domain for theHarvester"
        ),
    ) -> None:
        """Professional-profile OSINT (maigret + holehe + theHarvester).

        Never touches personal social, data brokers, or breach databases.
        """
        s = OSINTSettings.from_env()
        typer.echo(
            f"osint enabled={s.enabled} "
            "(set KONNEKT_OSINT_ENABLED=true to fully activate)"
        )

        if "@" in target:
            client = HoleheClient(timeout_s=s.timeout_s)
            regs = client.professional_registrations(target)
            if regs:
                typer.echo(f"Professional registrations for {target}:")
                for platform in regs:
                    typer.echo(f"  OK {platform}")
            else:
                typer.echo(f"No professional registrations found for {target}")
        else:
            handles = _handle_candidates(target)
            client = MaigretClient(timeout_s=s.timeout_s)
            profiles = client.find_professional_profiles(handles)
            if profiles:
                typer.echo(f"Professional profiles for {target}:")
                for p in profiles:
                    typer.echo(f"  {p.platform}: {p.url}")
            else:
                typer.echo(f"No professional profiles found for {target}")

        if domain:
            hv = HarvesterClient(timeout_s=s.timeout_s)
            typer.echo(f"\ntheHarvester results for {domain}:")
            typer.echo(f"  patterns: {hv.email_patterns(domain)}")
            typer.echo(f"  emails: {hv.passive_emails(domain)[:5]}")
            typer.echo(f"  subdomains: {hv.passive_subdomains(domain)[:5]}")

    @app.command("osint-enrich")
    def osint_enrich_command(
        domain: str = typer.Argument(..., help="Company domain"),
        people: str = typer.Option("", "--people", help="Comma-separated names"),
        emails: str = typer.Option("", "--emails", help="Comma-separated emails"),
    ) -> None:
        """Run the full OSINT enrichment stage for a domain.

        Writes results to data/cache/osint/<domain>/.
        """
        settings = OSINTSettings.from_env()
        if not settings.enabled:
            typer.echo(
                "OSINT is disabled. Set KONNEKT_OSINT_ENABLED=true to enable.",
                err=True,
            )
            raise typer.Exit(code=2)

        from konnekt.stages.osint_enrich import (
            enrich_domain_osint,
            enrich_email_osint,
            enrich_people_osint,
        )

        typer.echo(f"Enriching {domain}...")

        domain_data = enrich_domain_osint(domain, settings=settings)
        typer.echo(f"  patterns: {domain_data.get('patterns', {})}")

        people_list = [
            SimpleNamespace(name=n.strip())
            for n in people.split(",")
            if n.strip()
        ]
        if people_list:
            enrich_people_osint(people_list, domain, settings=settings)

        email_list = [
            SimpleNamespace(email=a.strip())
            for a in emails.split(",")
            if "@" in a
        ]
        if email_list:
            enrich_email_osint(email_list, domain, settings=settings)

        typer.echo(f"OSINT results cached under data/cache/osint/{domain}/")
'@

# Patch cli.py - safe append at end, wrapped in try/except
$cliContent = [System.IO.File]::ReadAllText((Join-Path (Get-Location) "src\konnekt\cli.py"), [System.Text.UTF8Encoding]::new($false))
if ($cliContent -notmatch 'cli_osint') {
    Append-File "src\konnekt\cli.py" @'

# ============================================================================
# OSINT CLI registration (appended 2026-12-14)
# Feature-flagged; wrapped in try/except so failures never break the CLI.
# ============================================================================
try:
    from konnekt.cli_osint import register_osint_commands as _register_osint
    _register_osint(app)
except Exception as _e:  # pragma: no cover
    import logging as _logging
    _logging.getLogger(__name__).debug("osint CLI registration skipped: %s", _e)
'@
} else {
    Write-Host "  cli.py already has cli_osint registration - skipping"
}

# ---------------------------------------------------------------------------
# PART 5: Update pyproject.toml + .env.example
# ---------------------------------------------------------------------------
Write-Host "`n[5/8] Updating pyproject.toml and .env.example..." -ForegroundColor Cyan

$pyprojectPath = Join-Path (Get-Location) "pyproject.toml"
$pyproject = [System.IO.File]::ReadAllText($pyprojectPath, [System.Text.UTF8Encoding]::new($false))
if ($pyproject -notmatch 'osint\s*=') {
    if ($pyproject -match '\[project\.optional-dependencies\]') {
        $pyproject = $pyproject -replace '(?m)^(\[project\.optional-dependencies\])\s*$', "`$1`nosint = [`"maigret>=0.5.0`", `"holehe>=1.61`", `"theHarvester>=4.6.0`"]"
    } else {
        $pyproject += "`n`n[project.optional-dependencies]`nosint = [`"maigret>=0.5.0`", `"holehe>=1.61`", `"theHarvester>=4.6.0`"]`n"
    }
    [System.IO.File]::WriteAllText($pyprojectPath, $pyproject, [System.Text.UTF8Encoding]::new($false))
    Write-Host "  pyproject.toml: added osint extra"
} else {
    Write-Host "  pyproject.toml already has osint extra - skipping"
}

$envExamplePath = Join-Path (Get-Location) ".env.example"
if ((Test-Path $envExamplePath)) {
    $envContent = [System.IO.File]::ReadAllText($envExamplePath, [System.Text.UTF8Encoding]::new($false))
    if ($envContent -notmatch 'KONNEKT_OSINT_ENABLED') {
        $addition = @"

# OSINT (professional-profile only; feature-flagged off by default)
KONNEKT_OSINT_ENABLED=false
KONNEKT_OSINT_MAIGRET_ENABLED=true
KONNEKT_OSINT_HOLEHE_ENABLED=true
KONNEKT_OSINT_HARVESTER_ENABLED=true
KONNEKT_OSINT_TIMEOUT_S=60
"@
        [System.IO.File]::WriteAllText($envExamplePath, $envContent + $addition, [System.Text.UTF8Encoding]::new($false))
        Write-Host "  .env.example: added OSINT env vars"
    } else {
        Write-Host "  .env.example already has OSINT vars - skipping"
    }
}

# ---------------------------------------------------------------------------
# PART 6: Write tandem integration test
# ---------------------------------------------------------------------------
Write-Host "`n[6/8] Writing tests\test_osint_integration.py..." -ForegroundColor Cyan

Write-File "tests\test_osint_integration.py" @'
"""Integration tests for the OSINT additions.

Verifies that:
1. OSINT is disabled by default (existing pipeline unaffected).
2. All OSINT modules import cleanly.
3. Missing binaries are handled gracefully.
4. Professional-only filtering works (no personal social).
5. CLI verbs are registered.
6. Mocked subprocess paths exercise real code.
7. Tandem operation: enabled OSINT works end-to-end with mocked binaries.
"""

from __future__ import annotations

import importlib
import json
import subprocess

import pytest


# ---------------------------------------------------------------------------
# 1. Feature flag default
# ---------------------------------------------------------------------------

def test_osint_disabled_by_default():
    from konnekt.osint._settings import OSINTSettings
    assert OSINTSettings.from_env().enabled is False


def test_osint_enabled_via_env(monkeypatch):
    monkeypatch.setenv("KONNEKT_OSINT_ENABLED", "true")
    from konnekt.osint._settings import OSINTSettings
    assert OSINTSettings.from_env().enabled is True


# ---------------------------------------------------------------------------
# 2. Modules importable (no external deps required at import time)
# ---------------------------------------------------------------------------

def test_osint_modules_importable():
    mod = importlib.import_module("konnekt.osint")
    for attr in ("MaigretClient", "HoleheClient", "HarvesterClient", "OSINTSettings"):
        assert hasattr(mod, attr), f"missing {attr}"


def test_stage_module_importable():
    importlib.import_module("konnekt.stages.osint_enrich")


def test_cli_module_importable():
    importlib.import_module("konnekt.cli_osint")


# ---------------------------------------------------------------------------
# 3. Missing binary graceful handling
# ---------------------------------------------------------------------------

def test_maigret_missing_binary(monkeypatch):
    from konnekt.osint import maigret as _m
    monkeypatch.setattr(_m, "resolve_binary", lambda name: None)
    client = _m.MaigretClient()
    assert client.find_professional_profiles(["testuser"]) == []


def test_holehe_missing_binary(monkeypatch):
    from konnekt.osint import holehe as _h
    monkeypatch.setattr(_h, "resolve_binary", lambda name: None)
    client = _h.HoleheClient()
    assert client.professional_registrations("x@example.com") == {}


def test_harvester_missing_binary(monkeypatch):
    from konnekt.osint import harvester as _hv
    monkeypatch.setattr(_hv, "resolve_binary", lambda name: None)
    client = _hv.HarvesterClient()
    assert client.passive_emails("example.com") == []
    assert client.email_patterns("example.com") == {}


# ---------------------------------------------------------------------------
# 4. Professional-only filtering
# ---------------------------------------------------------------------------

def test_maigret_professional_filter():
    from konnekt.osint.maigret import _is_professional
    assert _is_professional("https://github.com/umeshsachdev")
    assert _is_professional("https://kaggle.com/umesh")
    assert _is_professional("https://stackoverflow.com/users/123")
    assert not _is_professional("https://facebook.com/umesh")
    assert not _is_professional("https://instagram.com/umesh")
    assert not _is_professional("https://tiktok.com/@umesh")
    assert not _is_professional("https://randomblog.example.com/foo")
    assert not _is_professional("")


def test_holehe_professional_filter(monkeypatch):
    from konnekt.osint.holehe import HoleheClient
    client = HoleheClient()
    monkeypatch.setattr(client, "_run", lambda email: [
        "github", "kaggle", "facebook", "spotify", "instagram",
    ])
    regs = client.professional_registrations("x@uniphore.com")
    assert "github" in regs
    assert "kaggle" in regs
    assert "facebook" not in regs
    assert "spotify" not in regs
    assert "instagram" not in regs


# ---------------------------------------------------------------------------
# 5. Mocked subprocess path exercises real code
# ---------------------------------------------------------------------------

def test_maigret_mocked_subprocess(monkeypatch, tmp_path):
    from konnekt.osint import maigret as _m

    monkeypatch.setattr(_m, "resolve_binary", lambda name: "maigret")
    captured = {}

    def fake_run(cmd, **kwargs):
        # Find --folderoutput
        folder = None
        for i, arg in enumerate(cmd):
            if arg == "--folderoutput" and i + 1 < len(cmd):
                folder = cmd[i + 1]
                break
        username = cmd[1]
        captured["username"] = username
        captured["folder"] = folder
        report = {
            "GitHub": {
                "url_user": f"https://github.com/{username}",
                "fullname": "Test User",
                "bio": "Engineer",
            },
            "Facebook": {
                "url_user": f"https://facebook.com/{username}",
                "fullname": "Test User",
                "bio": None,
            },
        }
        from pathlib import Path
        dest = Path(folder) / f"report_{username}_simple.json"
        dest.write_text(json.dumps(report), encoding="utf-8")

        class P:
            returncode = 0
            stdout = ""
            stderr = ""

        return P()

    monkeypatch.setattr(subprocess, "run", fake_run)

    client = _m.MaigretClient()
    results = client.find_professional_profiles(["testuser"])
    platforms = [p.platform for p in results]
    assert "GitHub" in platforms
    assert "Facebook" not in platforms


def test_harvester_patterns(monkeypatch):
    from konnekt.osint.harvester import HarvesterClient
    client = HarvesterClient()
    monkeypatch.setattr(client, "_run", lambda domain: {
        "emails": [
            "john.doe@example.com",
            "jane.smith@example.com",
            "admin@example.com",
        ],
        "hosts": ["api.example.com"],
    })
    patterns = client.email_patterns("example.com")
    assert patterns.get("first.last", 0) > 0


# ---------------------------------------------------------------------------
# 6. CLI verbs registered
# ---------------------------------------------------------------------------

def test_osint_cli_verbs_registered():
    from typer.testing import CliRunner
    from konnekt.cli import app
    runner = CliRunner()
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0, f"CLI help failed: {result.output[:200]}"
    assert "osint" in result.output
    assert "osint-enrich" in result.output


# ---------------------------------------------------------------------------
# 7. Tandem operation
# ---------------------------------------------------------------------------

def test_tandem_osint_off_returns_empty(monkeypatch):
    """With OSINT off, stage functions return empty - no external calls."""
    monkeypatch.delenv("KONNEKT_OSINT_ENABLED", raising=False)
    from konnekt.stages.osint_enrich import (
        enrich_domain_osint,
        enrich_email_osint,
        enrich_people_osint,
    )
    assert enrich_domain_osint("example.com") == {}
    assert enrich_people_osint([], "example.com") == {}
    assert enrich_email_osint([], "example.com") == {}


def test_tandem_osint_enabled_with_missing_binaries(monkeypatch, tmp_path):
    """With OSINT on but no binaries, graceful empty results + cache dirs written."""
    monkeypatch.setenv("KONNEKT_OSINT_ENABLED", "true")
    monkeypatch.setattr("konnekt.osint._binary.resolve_binary", lambda n: None)

    from konnekt.stages import osint_enrich as _oe
    monkeypatch.setattr(_oe, "_OSINT_CACHE_ROOT", tmp_path)

    from konnekt.osint._settings import OSINTSettings
    s = OSINTSettings.from_env()
    assert s.enabled is True

    domain_data = _oe.enrich_domain_osint("test.com", settings=s)
    assert domain_data["domain"] == "test.com"
    assert (tmp_path / "test.com").exists()
    assert _oe.load_cached_profiles("test.com") == {}
'@

# ---------------------------------------------------------------------------
# PART 7: Run tests
# ---------------------------------------------------------------------------
Write-Host "`n[7/8] Running tests..." -ForegroundColor Cyan

Write-Host "  ruff check src tests"
& $python -m ruff check src tests
$ruffExit = $LASTEXITCODE

Write-Host "  pytest tests/test_osint_integration.py"
& $python -m pytest tests/test_osint_integration.py -q
$osintExit = $LASTEXITCODE

Write-Host "  pytest -q (full suite)"
& $python -m pytest -q
$fullExit = $LASTEXITCODE

# ---------------------------------------------------------------------------
# PART 8: Commit if green
# ---------------------------------------------------------------------------
Write-Host "`n[8/8] Commit decision..." -ForegroundColor Cyan

$allGreen = ($ruffExit -eq 0) -and ($osintExit -eq 0) -and ($fullExit -eq 0)

if ($allGreen) {
    git add src/konnekt/osint src/konnekt/cli_osint.py src/konnekt/stages/osint_enrich.py tests/test_osint_integration.py pyproject.toml .env.example src/konnekt/cli.py
    git commit -m "feat(osint): professional-profile OSINT (maigret, holehe, theHarvester); CLI verbs; tandem tests"
    git push
    Write-Host "  COMMITTED and PUSHED" -ForegroundColor Green
} else {
    Write-Host "  NOT COMMITTED - fix failures above first" -ForegroundColor Red
}

# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
Write-Host "`n============================================================" -ForegroundColor Cyan
Write-Host " OSINT INTEGRATION REPORT" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

Write-Host "`nFiles created:"
@(
    "  src\konnekt\osint\__init__.py",
    "  src\konnekt\osint\_settings.py",
    "  src\konnekt\osint\_binary.py",
    "  src\konnekt\osint\maigret.py",
    "  src\konnekt\osint\holehe.py",
    "  src\konnekt\osint\harvester.py",
    "  src\konnekt\stages\osint_enrich.py",
    "  src\konnekt\cli_osint.py",
    "  tests\test_osint_integration.py"
) | ForEach-Object { Write-Host $_ }

Write-Host "`nFiles modified:"
@(
    "  src\konnekt\cli.py  (appended OSINT CLI registration)",
    "  pyproject.toml      (added osint extra)",
    "  .env.example        (added OSINT env vars)"
) | ForEach-Object { Write-Host $_ }

Write-Host "`nTest results:"
Write-Host "  ruff check:         exit=$ruffExit"
Write-Host "  osint tests:        exit=$osintExit"
Write-Host "  full suite:         exit=$fullExit"

$status = if ($allGreen) { "COMMITTED" } else { "NOT COMMITTED - fix failures" }
Write-Host "`nStatus: $status" -ForegroundColor $(if ($allGreen) { "Green" } else { "Red" })

Write-Host "`n--- Optional: install actual OSINT tools ---"
Write-Host "  $python -m pip install -e '.[osint]'"

Write-Host "`n--- Optional: test the CLI ---"
Write-Host "  `$env:KONNEKT_OSINT_ENABLED = 'true'"
Write-Host "  .\.venv\Scripts\konnekt.exe osint 'Umesh Sachdev' --domain uniphore.com"
Write-Host "  .\.venv\Scripts\konnekt.exe osint 'frank.pettersen@uniphore.com'"
Write-Host "  .\.venv\Scripts\konnekt.exe osint-enrich uniphore.com --people 'Umesh Sachdev,Frank Pettersen'"

Write-Host "`n--- Manual stage integration (for personalized drafts) ---"
Write-Host "  In src\konnekt\stages\draft_e2e.py, before the LLM prompt is built:"
Write-Host "    from konnekt.osint._settings import OSINTSettings"
Write-Host "    from konnekt.stages.osint_enrich import load_cached_profiles"
Write-Host "    if OSINTSettings.from_env().enabled:"
Write-Host "        profiles = load_cached_profiles(company_domain).get(person.name, [])"
Write-Host "        if profiles:"
Write-Host "            hint = '\n'.join(f'- {p[\"platform\"]}: {p[\"url\"]}' for p in profiles[:3])"
Write-Host "            prompt = f'Target profiles:\n{hint}\n\n{prompt}'"

Write-Host "`n============================================================" -ForegroundColor Cyan