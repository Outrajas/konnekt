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

from konnekt.osint._settings import OSINTSettings
from konnekt.osint.harvester import HarvesterClient
from konnekt.osint.holehe import HoleheClient
from konnekt.osint.maigret import (
    MaigretClient,
    ProfessionalProfile,
    corroborates_person,
    fetch_github_corroboration,
)

__all__ = [
    "MaigretClient",
    "ProfessionalProfile",
    "corroborates_person",
    "fetch_github_corroboration",
    "HoleheClient",
    "HarvesterClient",
    "OSINTSettings",
]