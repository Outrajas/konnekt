"""Live terminal telemetry stream for visible pipeline execution."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime

from rich.console import Console

_CONSOLE = Console(stderr=False, highlight=False)
_LOCK = threading.Lock()
_LIVE_OVERRIDE: bool | None = None
_LISTENERS: list[Callable[[str, str, dict[str, object]], None]] = []

_TAG_STYLES: dict[str, str] = {
    "STAGE": "bold cyan",
    "FETCH": "yellow",
    "TIER1": "cyan",
    "TIER2": "blue",
    "TIER3": "bold magenta",
    "BROWSER": "magenta",
    "BUDGET": "dim",
    "CACHE": "dim green",
    "BLOCKED": "bold red",
    "SEARCH": "cyan",
    "HIT": "dim",
    "LLM": "blue",
    "PERSON": "magenta",
    "EMAIL": "green",
    "SMTP": "green",
    "JOB": "green",
    "DRAFT": "bold green",
    "WARN": "yellow",
    "ERROR": "bold red",
}


def is_live() -> bool:
    if _LIVE_OVERRIDE is not None:
        return _LIVE_OVERRIDE
    val = (
        os.environ.get("KONNEKT_LIVE_TERMINAL")
        or os.environ.get("LEADFORGE_LIVE_TERMINAL")
        or ""
    ).strip().lower()
    return val in {"1", "true", "yes", "on"}


def set_live(enabled: bool | None) -> None:
    global _LIVE_OVERRIDE
    _LIVE_OVERRIDE = enabled


@contextmanager
def live_mode(enabled: bool = True):
    prev = _LIVE_OVERRIDE
    set_live(enabled)
    try:
        yield
    finally:
        set_live(prev)


def register_listener(fn: Callable[[str, str, dict[str, object]], None]) -> None:
    with _LOCK:
        if fn not in _LISTENERS:
            _LISTENERS.append(fn)


def unregister_listener(fn: Callable[[str, str, dict[str, object]], None]) -> None:
    with _LOCK:
        if fn in _LISTENERS:
            _LISTENERS.remove(fn)


_EMIT_COUNT = 0


def get_line_count() -> int:
    """Return total telemetry lines emitted in this process."""
    return _EMIT_COUNT


def emit(tag: str, message: str, **fields: object) -> None:
    """Emit a live terminal telemetry event when live mode is active or listeners exist."""
    global _EMIT_COUNT
    listeners = list(_LISTENERS)
    live = is_live()
    if not live and not listeners:
        return
    clean_tag = tag.upper()
    if live:
        stamp = datetime.now().strftime("%H:%M:%S")
        style = _TAG_STYLES.get(clean_tag, "white")
        with _LOCK:
            _EMIT_COUNT += 1
            _CONSOLE.print(f"[dim]{stamp}[/] [{style}][{clean_tag}][/] {message}")
    for fn in listeners:
        try:
            fn(clean_tag, message, dict(fields))
        except Exception:  # noqa: BLE001
            pass
