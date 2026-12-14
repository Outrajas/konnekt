"""Auto-initialize local Docker + SearXNG container before search-driven runs."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import httpx

_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_local_searxng(base_url: str | None) -> bool:
    """Return True if *base_url* targets a local SearXNG instance."""
    if not base_url:
        return False
    try:
        host = (urlsplit(base_url).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in _LOCAL_HOSTS


def probe_searxng(base_url: str, *, timeout: float = 1.5) -> bool:
    """Return True if the SearXNG endpoint accepts TCP connections and HTTP GET."""
    try:
        parts = urlsplit(base_url)
    except ValueError:
        return False
    host = parts.hostname
    if not host:
        return False
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
    except OSError:
        return False
    try:
        resp = httpx.get(
            base_url.rstrip("/") + "/",
            timeout=timeout,
            follow_redirects=True,
        )
        return resp.status_code < 500
    except httpx.HTTPError:
        return False


def find_docker_desktop_exe(docker_bin: str | None = None) -> Path | None:
    """Locate the primary Docker Desktop executable on Windows if installed."""
    if os.name != "nt":
        return None
    candidates: list[Path] = []
    local_app = os.environ.get("LOCALAPPDATA", "")
    prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    if local_app:
        candidates.append(Path(local_app) / "Programs" / "DockerDesktop" / "Docker Desktop.exe")
    candidates.append(Path(prog_files) / "Docker" / "Docker" / "Docker Desktop.exe")
    if docker_bin:
        # Prefer outer launcher dirs before inner resources/ sub-binaries.
        for parent in reversed(Path(docker_bin).resolve().parents):
            cand = parent / "Docker Desktop.exe"
            if cand.parent.name.lower() != "resources":
                candidates.append(cand)
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _docker_daemon_ready(docker_bin: str) -> bool:
    try:
        proc = subprocess.run(
            [docker_bin, "info"],
            capture_output=True,
            text=True,
            timeout=6,
        )
        return proc.returncode == 0
    except (subprocess.SubprocessError, OSError):
        return False


def _start_docker_desktop(docker_bin: str, log: Callable[[str], None] | None) -> bool:
    """Ask Docker Desktop CLI plugin (preferred) or launcher exe to start Docker."""
    if log:
        log("Docker daemon offline; starting Docker Desktop...")
    try:
        cli_start = subprocess.run(
            [docker_bin, "desktop", "start", "-d"],
            capture_output=True,
            text=True,
            timeout=25,
        )
        if cli_start.returncode == 0:
            return True
    except (subprocess.SubprocessError, OSError):
        pass

    desktop_exe = find_docker_desktop_exe(docker_bin)
    if desktop_exe is None:
        return False
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        subprocess.Popen(
            [str(desktop_exe)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            start_new_session=True,
        )
        return True
    except OSError:
        return False


def ensure_docker_searxng(
    base_url: str | None,
    *,
    compose_file: Path | None = None,
    auto_start: bool = True,
    daemon_wait_s: float = 120.0,
    ready_wait_s: float = 35.0,
    log: Callable[[str], None] | None = None,
) -> tuple[bool, str]:
    """Ensure local Docker + SearXNG container is running; start them if offline."""
    if not is_local_searxng(base_url):
        return False, "not a local SearXNG URL"
    assert base_url is not None

    if probe_searxng(base_url):
        return True, "already running"

    if not auto_start:
        return False, "auto-start disabled"

    compose = (compose_file or (Path.cwd() / "docker-compose.searxng.yml")).resolve()
    if not compose.is_file():
        return False, f"compose file missing: {compose}"

    docker_bin = shutil.which("docker")
    if not docker_bin:
        return False, "docker CLI not found"

    if not _docker_daemon_ready(docker_bin):
        if not _start_docker_desktop(docker_bin, log):
            return False, "docker daemon offline and Docker Desktop failed to launch"

        deadline = time.monotonic() + max(1.0, daemon_wait_s)
        while time.monotonic() < deadline:
            if _docker_daemon_ready(docker_bin):
                break
            time.sleep(2.0)
        else:
            return False, f"docker daemon did not start within {int(daemon_wait_s)}s"

    if log:
        log(f"Starting SearXNG container ({compose.name})...")
    try:
        up = subprocess.run(
            [docker_bin, "compose", "-f", str(compose), "up", "-d"],
            cwd=str(compose.parent),
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return False, f"docker compose failed: {exc}"

    if up.returncode != 0:
        detail = (up.stderr or up.stdout or "").strip()[:160]
        return False, f"docker compose up failed: {detail or up.returncode}"

    ready_deadline = time.monotonic() + max(1.0, ready_wait_s)
    while time.monotonic() < ready_deadline:
        if probe_searxng(base_url, timeout=1.5):
            return True, "started via Docker"
        time.sleep(1.0)
    return False, f"SearXNG container started but did not respond within {int(ready_wait_s)}s"
