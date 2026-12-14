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

_DEFAULT_SOURCES = "duckduckgo,crtsh,hackertarget"
_ROLE_LOCAL_PARTS = frozenset({
    "info", "hello", "contact", "careers", "career", "jobs", "job", "hr",
    "support", "sales", "help", "privacy", "legal", "security", "press",
    "media", "marketing", "admin", "billing", "feedback", "noreply",
    "no-reply", "team", "office", "recruitment", "recruiting", "talent",
})


class HarvesterClient:
    """Passive-only domain footprint via theHarvester."""

    def __init__(self, timeout_s: int = 120, sources: str = _DEFAULT_SOURCES) -> None:
        self.timeout_s = timeout_s
        self.sources = sources

    def inspect_domain(self, domain: str) -> dict:
        """Run theHarvester once and return emails, hosts, and inferred patterns."""
        raw = self._run(domain)
        emails = list(raw.get("emails") or [])
        hosts = list(raw.get("hosts") or [])
        return {
            "emails": emails,
            "hosts": hosts,
            "patterns": self._patterns_from_emails(domain, emails),
        }

    def passive_emails(self, domain: str) -> list[str]:
        return self._run(domain).get("emails", [])

    def passive_subdomains(self, domain: str) -> list[str]:
        return self._run(domain).get("hosts", [])

    def email_patterns(self, domain: str) -> dict[str, float]:
        emails = self.passive_emails(domain)
        return self._patterns_from_emails(domain, emails)

    def _patterns_from_emails(self, domain: str, emails: list[str]) -> dict[str, float]:
        target = domain.strip().lower().rstrip(".")
        counts: dict[str, int] = {}
        for email in emails:
            local, _, dom = email.strip().partition("@")
            dlow = dom.lower().rstrip(".")
            if dlow != target and not dlow.endswith("." + target):
                continue
            low_local = local.lower()
            if low_local in _ROLE_LOCAL_PARTS or low_local.endswith(
                ("support", "noreply", "no-reply")
            ):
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
            cmd = [
                binary, "-d", domain,
                "-b", self.sources,
                "-f", "harvester",
                "-l", "100",
            ]
            try:
                proc = subprocess.run(
                    cmd, capture_output=True, text=True,
                    timeout=self.timeout_s,
                    cwd=tmp,
                )
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
                logger.warning("theHarvester run failed for %s: %s", domain, e)
                return {}

            if proc.returncode != 0:
                logger.debug(
                    "theHarvester non-zero (%s): %s",
                    proc.returncode, (proc.stderr or "")[:200],
                )

            out_file = Path(tmp) / "harvester.json"
            if not out_file.exists():
                candidates = list(Path(tmp).glob("*.json"))
                if not candidates:
                    return {}
                out_file = candidates[0]
            try:
                data = json.loads(out_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as e:
                logger.warning("theHarvester JSON parse failed: %s", e)
                return {}

        return {
            "emails": list(data.get("emails") or []),
            "hosts": list(data.get("hosts") or []),
        }