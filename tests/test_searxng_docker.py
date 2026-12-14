"""Unit tests for automatic Docker + SearXNG pre-flight startup."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace


def test_is_local_searxng() -> None:
    from konnekt.web.searxng_docker import is_local_searxng

    assert is_local_searxng("http://127.0.0.1:8888")
    assert is_local_searxng("http://localhost:8888/")
    assert not is_local_searxng("https://search.example.com")
    assert not is_local_searxng(None)
    assert not is_local_searxng("")


def test_ensure_docker_searxng_returns_already_running(monkeypatch) -> None:
    from konnekt.web import searxng_docker as sd

    monkeypatch.setattr(sd, "probe_searxng", lambda url, timeout=1.5: True)
    ok, detail = sd.ensure_docker_searxng("http://127.0.0.1:8888")
    assert ok is True
    assert detail == "already running"


def test_ensure_docker_searxng_launches_desktop_and_compose(monkeypatch, tmp_path) -> None:
    from konnekt.web import searxng_docker as sd

    compose = tmp_path / "docker-compose.searxng.yml"
    compose.write_text("services: {}\n", encoding="utf-8")

    desktop = tmp_path / "Docker Desktop.exe"
    desktop.write_text("exe", encoding="utf-8")

    probe_calls = {"n": 0}

    def fake_probe(_url: str, *, timeout: float = 1.5) -> bool:
        probe_calls["n"] += 1
        return probe_calls["n"] >= 2

    info_calls = {"n": 0}

    def fake_daemon_ready(_docker: str) -> bool:
        info_calls["n"] += 1
        return info_calls["n"] >= 2

    launched: list[list[str]] = []
    compose_calls: list[list[str]] = []

    def fake_popen(cmd, **_kwargs):
        launched.append(cmd)
        return SimpleNamespace(pid=1234)

    def fake_run(cmd, **_kwargs):
        compose_calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sd, "probe_searxng", fake_probe)
    monkeypatch.setattr(sd, "_docker_daemon_ready", fake_daemon_ready)
    monkeypatch.setattr(sd, "find_docker_desktop_exe", lambda _d=None: desktop)
    monkeypatch.setattr(sd.shutil, "which", lambda _n: "C:/bin/docker.exe")
    monkeypatch.setattr(sd.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(sd.subprocess, "run", fake_run)
    monkeypatch.setattr(sd.time, "sleep", lambda _s: None)

    logs: list[str] = []
    ok, detail = sd.ensure_docker_searxng(
        "http://127.0.0.1:8888",
        compose_file=compose,
        daemon_wait_s=5.0,
        ready_wait_s=5.0,
        log=logs.append,
    )
    assert ok is True
    assert detail == "started via Docker"
    assert ["C:/bin/docker.exe", "desktop", "start", "-d"] in compose_calls
    assert not launched
    assert ["C:/bin/docker.exe", "compose", "-f", str(compose), "up", "-d"] in compose_calls
    assert any("Docker Desktop" in msg for msg in logs)


def test_start_docker_desktop_falls_back_to_launcher_exe(monkeypatch, tmp_path: Path) -> None:
    from konnekt.web import searxng_docker as sd

    desktop = tmp_path / "Docker Desktop.exe"
    desktop.write_text("exe", encoding="utf-8")
    launched: list[list[str]] = []

    monkeypatch.setattr(sd, "find_docker_desktop_exe", lambda _d=None: desktop)
    monkeypatch.setattr(
        sd.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="unavailable"),
    )
    monkeypatch.setattr(
        sd.subprocess,
        "Popen",
        lambda cmd, **_kw: launched.append(cmd) or SimpleNamespace(pid=99),
    )
    assert sd._start_docker_desktop("C:/bin/docker.exe", None) is True
    assert launched == [[str(desktop)]]


def test_ensure_docker_searxng_auto_start_disabled(monkeypatch, tmp_path: Path) -> None:
    from konnekt.web import searxng_docker as sd

    monkeypatch.setattr(sd, "probe_searxng", lambda url, timeout=1.5: False)
    ok, detail = sd.ensure_docker_searxng("http://127.0.0.1:8888", auto_start=False)
    assert ok is False
    assert detail == "auto-start disabled"


def test_cli_ensure_searxng_ready_skips_on_dry_run(monkeypatch) -> None:
    from konnekt import cli
    from konnekt.config import Settings

    called = {"n": 0}
    monkeypatch.setattr(
        "konnekt.web.searxng_docker.ensure_docker_searxng",
        lambda *a, **k: (called.__setitem__("n", called["n"] + 1) or (True, "ok")),
    )
    s = Settings(searxng_base_url="http://127.0.0.1:8888", _env_file=None)
    assert cli._ensure_searxng_ready(s, dry_run=True) is False
    assert called["n"] == 0
    assert cli._ensure_searxng_ready(s, dry_run=False) is True
    assert called["n"] == 1
