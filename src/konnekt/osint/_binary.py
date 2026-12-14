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