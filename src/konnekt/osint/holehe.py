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