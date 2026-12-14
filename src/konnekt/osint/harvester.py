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