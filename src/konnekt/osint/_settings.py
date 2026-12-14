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
    holehe_enabled: bool = False
    harvester_enabled: bool = True
    timeout_s: int = 30

    @classmethod
    def from_env(cls) -> OSINTSettings:
        return cls(
            enabled=_env_bool("KONNEKT_OSINT_ENABLED", False),
            maigret_enabled=_env_bool("KONNEKT_OSINT_MAIGRET_ENABLED", True),
            holehe_enabled=_env_bool("KONNEKT_OSINT_HOLEHE_ENABLED", False),
            harvester_enabled=_env_bool("KONNEKT_OSINT_HARVESTER_ENABLED", True),
            timeout_s=_env_int("KONNEKT_OSINT_TIMEOUT_S", 30),
        )