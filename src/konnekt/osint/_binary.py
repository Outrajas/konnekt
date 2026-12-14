"""Cross-platform binary resolution for external OSINT tools."""

from __future__ import annotations

import logging
import os
import shutil
import sys
from pathlib import Path

logger = logging.getLogger(__name__)


def resolve_binary(name: str) -> str | None:
    """Resolve an executable name to a full path, with env and venv fallback.

    Order:
    1) KONNEKT_<NAME>_PATH / KONNEKT_HARVESTER_PATH explicit override
    2) shutil.which (PATH)
    3) current Python's bin directory (works when invoked from venv)
    4) isolated sibling venv for theHarvester (if present)
    5) None
    """
    env_candidates = [f"KONNEKT_{name.upper()}_PATH"]
    if name.lower() == "theharvester":
        env_candidates.append("KONNEKT_HARVESTER_PATH")
    for env_var in env_candidates:
        raw = (os.getenv(env_var) or "").strip()
        if raw:
            p = Path(raw)
            if p.exists():
                return str(p)

    exe = shutil.which(name)
    if exe:
        return exe

    python_dir = Path(sys.executable).parent
    candidates = [python_dir / name]
    if sys.platform == "win32":
        candidates.append(python_dir / f"{name}.exe")
        candidates.append(python_dir / f"{name}.cmd")
    if name.lower() == "theharvester":
        iso_root = Path.home() / "Downloads" / "theHarvester" / ".venv-harvester"
        iso_bin = iso_root / ("Scripts" if sys.platform == "win32" else "bin")
        candidates.append(iso_bin / ("theHarvester.exe" if sys.platform == "win32" else name))

    for c in candidates:
        if c.exists():
            return str(c)

    logger.debug("osint binary not found: %s", name)
    return None