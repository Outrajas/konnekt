"""Self-contained OSINT settings - env-var based, no main Settings dependency."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _read_env_file(env_file: Path | str | None) -> dict[str, str]:
    if not env_file:
        return {}
    path = Path(env_file)
    if not path.is_file():
        return {}
    from dotenv import dotenv_values

    return {k: v for k, v in dotenv_values(path).items() if v is not None}


def _env_val(name: str, env_map: dict[str, str]) -> str | None:
    raw = os.getenv(name)
    if raw is not None:
        return raw
    return env_map.get(name)


def _env_bool(name: str, default: bool, env_map: dict[str, str]) -> bool:
    raw = _env_val(name, env_map)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, env_map: dict[str, str]) -> int:
    raw = _env_val(name, env_map)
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
    def from_env(cls, *, env_file: Path | str | None = None) -> OSINTSettings:
        env_map = _read_env_file(env_file)
        return cls(
            enabled=_env_bool("KONNEKT_OSINT_ENABLED", False, env_map),
            maigret_enabled=_env_bool("KONNEKT_OSINT_MAIGRET_ENABLED", True, env_map),
            holehe_enabled=_env_bool("KONNEKT_OSINT_HOLEHE_ENABLED", False, env_map),
            harvester_enabled=_env_bool("KONNEKT_OSINT_HARVESTER_ENABLED", True, env_map),
            timeout_s=_env_int("KONNEKT_OSINT_TIMEOUT_S", 30, env_map),
        )
