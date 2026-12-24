import asyncio
import csv
import functools
import json
import os
import sqlite3
import subprocess
import sys
import sys as _sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, cast

import dns.resolver
import typer
from rich.console import Console
from rich.table import Table

from konnekt import __version__, telemetry
from konnekt.config import Settings, setting_env_name, setting_env_names, settings
from konnekt.db import connect, init_schema, schema_version
from konnekt.draft_quality import quality_issues
from konnekt.llm import LLMNotConfigured, LLMOutputError, chat_json
from konnekt.llm.prompts import PROMPT_VERSION, SYSTEM_PROMPT
from konnekt.llm.schemas import PingResponse
from konnekt.models import Contact, EmailCandidate, OperatorProfile
from konnekt.outreach import daily_cap, is_suppressed_or_contacted, sent_today
from konnekt.scoring import is_sendable
from konnekt.sources.search import (
    DuckDuckGoProvider,
    ReplaySearchProvider,
    SearchProvider,
    SearxngProvider,
    dedupe_people,
    parse_person_snippet,
    person_query,
)
from konnekt.stages.discovery import (
    discover_company_jobs,
    discover_hn_signals,
    persist_invite_signals,
    plan_discovery,
    read_companies,
    save_jobs,
)
from konnekt.stages.import_pages import parse_saved_page, persist_import, saved_page_paths
from konnekt.stages.pattern_learn import is_established, record_pattern_sample
from konnekt.stages.profile import extract_profile, read_resume, save_profile
from konnekt.stages.replay import ReplayFetcher
from konnekt.stages.run_summary import export_run_summary
from konnekt.stages.seed_companies import seed_sync
from konnekt.stages.walk import FetchFn as WalkFetchFn
from konnekt.stages.walk import WalkBudget, WalkResult, seed_urls, walk_person
from konnekt.tools.smtp_verify import (
    Port25Status,
    check_port25_status,
    smtp_mail_from_problem,
    verify_candidates,
)
from konnekt.web.denylist import load_denylist
from konnekt.web.errors import FetchError
from konnekt.web.fetcher import Fetcher
from konnekt.web.policy import DomainPolicy
from konnekt.web.tiers.http import tier1_backend


def _ensure_utf8_output() -> None:
    """Force UTF-8 stdout/stderr on Windows so Rich renders unicode arrows."""
    if _sys.platform != "win32":
        return
    for stream in (_sys.stdout, _sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_ensure_utf8_output()


app = typer.Typer(
    name="konnekt",
    help="Self-hosted email enrichment pipeline.",
    no_args_is_help=True,
)
profile_app = typer.Typer(help="Inspect and edit operator profile inputs.")
app.add_typer(profile_app, name="profile")
domains_app = typer.Typer(help="Manage host pauses.")
app.add_typer(domains_app, name="domains")
console = Console()


@app.command()
def version() -> None:
    """Print the current version."""
    console.print(f"konnekt [bold cyan]{__version__}[/]")


def _tcp_probe(endpoint: str | None, default_port: int) -> str:
    """Return a short reachability status string for an HTTP(S) endpoint."""
    if not endpoint:
        return "not configured"
    import socket
    from urllib.parse import urlsplit

    parsed = urlsplit(endpoint)
    host = parsed.hostname
    if not host:
        return "invalid URL"
    port = parsed.port or default_port
    try:
        with socket.create_connection((host, port), timeout=0.8):
            return f"reachable ({host}:{port})"
    except OSError:
        return f"offline ({host}:{port})"


def _probe_ollama_models(base_url: str | None) -> list[str] | None:
    """Return installed Ollama model names from /api/tags, or None if unreachable."""
    if not base_url:
        return None
    import httpx

    root = base_url.strip().rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    try:
        resp = httpx.get(f"{root}/api/tags", timeout=2.0)
        if resp.status_code >= 400:
            return None
        payload = resp.json()
        return [
            str(item.get("name", ""))
            for item in payload.get("models", [])
            if isinstance(item, dict) and item.get("name")
        ]
    except Exception:  # noqa: BLE001 - diagnostic probe only
        return None


def _ollama_has_model(installed: list[str], required: str) -> bool:
    if required in installed:
        return True
    if ":" not in required and f"{required}:latest" in installed:
        return True
    return False


@app.command()
def doctor(
    require_browser: bool = typer.Option(
        False,
        "--require-browser",
        help="Fail unless a configured browser engine is importable.",
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit non-zero when required operator inputs (companies.csv) are missing.",
    ),
) -> None:
    """Check Python, dependencies, and local configuration."""
    console.print(f"[bold]Python:[/] {sys.version.split()[0]}")
    console.print("[bold]Environments:[/] operator uses .\\.venv; agent uses .\\.venv-agent")
    console.print(f"[bold]Data dir:[/] {settings.data_dir.resolve()}")
    console.print(f"[bold]SMTP verify mode:[/] {settings.smtp_verify_mode}")
    mail_from_name = setting_env_name("smtp_mail_from")
    console.print(f"[bold]SMTP MAIL FROM variable:[/] {mail_from_name or '(not set)'}")
    if settings.smtp_verify_mode == "domain":
        mail_from_problem = smtp_mail_from_problem(settings.smtp_mail_from)
        if mail_from_problem:
            console.print(f"[bold yellow]Warning:[/] {mail_from_problem}")
    dns_nameservers = settings.dns_nameservers or dns.resolver.get_default_resolver().nameservers
    dns_source = "configured" if settings.dns_nameservers else "system"
    dns_names = setting_env_name("dns_nameservers")
    console.print(
        f"[bold]DNS resolver (as seen from this process):[/] "
        f"{', '.join(map(str, dns_nameservers))} ({dns_source}; "
        f"variable={dns_names or '(not set)'})"
    )
    console.print(f"[bold]Min confidence:[/] {settings.min_confidence_to_emit}")
    console.print(
        f"[bold]Outreach sender:[/] {settings.operator_email or '(not set)'} "
        f"(manual_send={'enabled' if settings.smtp_send_enabled else 'disabled'})"
    )
    console.print(f"[bold]Scraper email:[/] {settings.scraper_email or '(not set)'}")
    for field_name, label in (
        ("llm_base_url", "LLM base URL variable"),
        ("llm_api_key", "LLM API key variable"),
        ("llm_model", "LLM model variable"),
        ("obscura_path", "Obscura path variable"),
    ):
        console.print(f"[bold]{label}:[/] {setting_env_name(field_name) or '(not set)'}")
    for field_name in (
        "smtp_mail_from",
        "dns_nameservers",
        "obscura_path",
        "obscura_stealth",
        "obscura_timeout_seconds",
        "llm_base_url",
        "llm_api_key",
        "llm_model",
        "llm_max_input_chars",
        "llm_timeout_seconds",
        "llm_requests_per_minute",
        "llm_daily_cap",
    ):
        names = setting_env_names(field_name)
        legacy = [name for name in names if not name.startswith("KONNEKT_")]
        preferred = [name for name in names if name.startswith("KONNEKT_")]
        if legacy:
            console.print(
                f"[bold yellow]Warning:[/] legacy environment variable name supplied: "
                f"{', '.join(legacy)}"
            )
        if legacy and preferred:
            console.print(
                f"[bold yellow]Warning:[/] both legacy and prefixed names are set for "
                f"{field_name}: {', '.join((*legacy, *preferred))}"
            )
    policy = DomainPolicy.load(settings.domain_policy_path, settings)
    console.print(f"[bold]Tier 1 backend:[/] {tier1_backend()}")
    obscura = settings.obscura_path
    if obscura and obscura.is_file():
        console.print(f"[bold]Obscura:[/] {_obscura_version(obscura)} (configured)")
        console.print("[bold]Tier 2:[/] enabled")
    else:
        bundled_obscura = Path("bin/obscura/obscura.exe")
        if bundled_obscura.is_file():
            console.print(
                f"[bold]Obscura binary:[/] {_obscura_version(bundled_obscura)} "
                f"(not configured: {bundled_obscura.resolve()})"
            )
        console.print("[bold]Tier 2:[/] disabled (OBSCURA_PATH not set)")
    try:
        from scrapling.fetchers import Fetcher as _ScraplingFetcher  # noqa: F401

        scrapling_available = True
    except ImportError:
        scrapling_available = False
    console.print(f"[bold]Scrapling importable:[/] {'yes' if scrapling_available else 'no'}")
    console.print(
        f"[bold]Domain policy:[/] "
        f"{'loaded' if settings.domain_policy_path.exists() else 'missing'} "
        f"({len(policy.rules)} host rules)"
    )
    denylist_count = len(load_denylist(settings.denylist_hosts_path))
    console.print(f"[bold]Denylist:[/] {denylist_count} hosts")
    _show_platform_budgets()
    try:
        port25_status = asyncio.run(check_port25_status(timeout_seconds=5.0))
    except Exception as exc:
        console.print(f"[bold]Port 25 (as seen from this process):[/] check failed ({exc})")
    else:
        console.print(f"[bold]Port 25 (as seen from this process):[/] {port25_status.value}")
        if port25_status is Port25Status.DNS_FAILED:
            console.print(
                f"  Resolver in use: {', '.join(map(str, dns_nameservers))} ({dns_source})"
            )
            console.print(
                "  Remedy: Check DNS resolution and network egress, then retry konnekt doctor."
            )
        elif port25_status is Port25Status.BLOCKED:
            console.print(
                "  Remedy: Run SMTP verification on a network that permits outbound port 25."
            )
        else:
            console.print("  Remedy: No action needed; outbound port 25 is reachable.")
    from konnekt.web.tiers.browser import engine_status

    browser_state = engine_status(settings.browser_engine)
    console.print(
        f"[bold]Tier 3 browser:[/] "
        f"{'enabled' if settings.browser_enabled else 'disabled'} "
        f"(engine={browser_state['engine'] or 'none'}, "
        f"{'headed' if settings.browser_headed else 'headless'})"
    )
    if settings.browser_enabled and not browser_state["available"]:
        console.print(f"[bold yellow]Warning:[/] {browser_state['detail']}")
    if require_browser and not browser_state["available"]:
        console.print(
            "[bold red]Browser unavailable:[/] install Playwright or Patchright "
            "and its browser runtime before starting a headed run."
        )
        raise typer.Exit(code=2)
    from konnekt.web.proxy import redact

    raw_proxy = settings.proxy_url.get_secret_value() if settings.proxy_url else None
    tiers_on = ",".join(
        name
        for name, on in (
            ("1", settings.proxy_tier1),
            ("2", settings.proxy_tier2),
            ("3", settings.proxy_tier3),
        )
        if on
    )
    console.print(
        f"[bold]Proxy:[/] {redact(raw_proxy)}"
        + (f" (tiers {tiers_on})" if raw_proxy else " (direct)")
    )
    proxy_pool_count = 0
    if settings.proxy_file and settings.proxy_file.exists():
        raw_proxies = settings.proxy_file.read_text(encoding="utf-8", errors="replace")
        proxy_pool_count = sum(
            1 for line in raw_proxies.splitlines() if line.split("#", 1)[0].strip()
        )
    console.print(f"[bold]Proxy pool file:[/] {settings.proxy_file} ({proxy_pool_count} entries)")

    try:
        import ddgs as _ddgs  # noqa: F401

        ddgs_available = True
    except ImportError:
        ddgs_available = False
    console.print(f"[bold]ddgs search client:[/] {'yes' if ddgs_available else 'no'}")

    from konnekt.sources.crawl4ai_adapter import crawl4ai_available

    console.print(
        f"[bold]Markdown pipeline:[/] trafilatura+jina=yes, "
        f"crawl4ai={'yes' if crawl4ai_available() else 'optional-not-installed'}"
    )
    wayback_rule = policy.resolve("web.archive.org")
    console.print(
        f"[bold]Wayback fallback:[/] {'enabled' if wayback_rule.enabled else 'disabled'} "
        f"(cap {wayback_rule.daily_cap}/day)"
    )

    searxng_state = _tcp_probe(settings.searxng_base_url, 80)
    auto_note = (
        "auto-start=on" if getattr(settings, "searxng_auto_start", True) else "auto-start=off"
    )
    console.print(
        f"[bold]SearXNG:[/] {settings.searxng_base_url or '(not set)'} "
        f"({searxng_state}; {auto_note})"
    )
    if settings.searxng_base_url and "offline" in searxng_state:
        console.print(
            "  Auto-starts on live commands "
            "(or: docker compose -f docker-compose.searxng.yml up -d)"
        )
    ollama_state = _tcp_probe(settings.llm_local_base_url, 11434)
    console.print(
        f"[bold]Local Ollama:[/] {settings.llm_local_base_url or '(not set)'} ({ollama_state})"
    )
    required_ollama: list[str] = []
    if settings.llm_local_base_url:
        for candidate in (
            settings.llm_local_model,
            settings.llm_fast_model,
            settings.llm_reasoning_model,
            settings.llm_draft_model,
        ):
            if candidate and candidate not in required_ollama:
                required_ollama.append(candidate)
    installed_ollama: list[str] | None = (
        _probe_ollama_models(settings.llm_local_base_url)
        if settings.llm_local_base_url and "reachable" in ollama_state
        else None
    )
    missing_ollama = (
        [m for m in required_ollama if not _ollama_has_model(installed_ollama, m)]
        if installed_ollama is not None
        else []
    )
    if missing_ollama:
        console.print(
            f"  [bold red]Missing local model(s):[/] {', '.join(missing_ollama)} "
            f"(run: ollama pull {missing_ollama[0]})"
        )

    companies_csv = settings.input_dir / "companies.csv"
    company_rows = 0
    if companies_csv.is_file():
        lines = [
            ln.strip()
            for ln in companies_csv.read_text(encoding="utf-8", errors="replace").splitlines()
            if ln.strip()
        ]
        company_rows = max(0, len(lines) - 1)
    companies_ok = companies_csv.is_file() and company_rows >= 1

    resumes = sorted(settings.input_dir.glob("*.pdf")) if settings.input_dir.is_dir() else []
    profile_json = settings.data_dir / "profile.json"
    bench_file = settings.input_dir / "benchmark_domains.txt"
    obscura_bin = settings.obscura_path or Path("bin/obscura/obscura.exe")

    preflight = Table(title="Pre-flight Checks", show_header=True)
    preflight.add_column("Check", style="cyan")
    preflight.add_column("Status", justify="center")
    preflight.add_column("Detail")
    preflight.add_row(
        "companies.csv",
        "[green]OK[/]" if companies_ok else "[red]MISSING[/]",
        f"{companies_csv} ({company_rows} rows)"
        if companies_ok
        else f"{companies_csv} missing or empty (run 'konnekt setup')",
    )
    preflight.add_row(
        "Resume / profile",
        "[green]OK[/]" if (resumes or profile_json.is_file()) else "[yellow]WARN[/]",
        f"{len(resumes)} PDF(s), profile.json={'yes' if profile_json.is_file() else 'no'}",
    )
    preflight.add_row(
        "Proxy pool",
        "[green]OK[/]" if (proxy_pool_count > 0 or raw_proxy) else "[yellow]WARN[/]",
        f"{proxy_pool_count} entries in {settings.proxy_file}"
        if (proxy_pool_count > 0 or raw_proxy)
        else "proxies.txt empty; Tier 1/2 will run direct",
    )
    preflight.add_row(
        "Benchmark domains",
        "[green]OK[/]" if bench_file.is_file() else "[yellow]WARN[/]",
        str(bench_file)
        if bench_file.is_file()
        else "absent (benchmark_tiers.py falls back to benchmark_domains.template.txt)",
    )
    preflight.add_row(
        "Obscura binary",
        "[green]OK[/]" if obscura_bin.is_file() else "[yellow]WARN[/]",
        str(obscura_bin) if obscura_bin.is_file() else f"not found ({obscura_bin})",
    )
    preflight.add_row(
        "SearXNG",
        "[green]OK[/]" if "reachable" in searxng_state else "[yellow]WARN[/]",
        searxng_state,
    )
    preflight.add_row(
        "Local Ollama",
        "[green]OK[/]" if "reachable" in ollama_state else "[yellow]WARN[/]",
        ollama_state,
    )
    if not settings.llm_local_base_url:
        ollama_models_status = "[yellow]WARN[/]"
        ollama_models_detail = "llm_local_base_url not configured"
    elif installed_ollama is None:
        ollama_models_status = "[yellow]WARN[/]"
        ollama_models_detail = f"Ollama unreachable; expected {', '.join(required_ollama)}"
    elif missing_ollama:
        ollama_models_status = "[red]MISSING[/]"
        ollama_models_detail = (
            f"missing {', '.join(missing_ollama)} (ollama pull {missing_ollama[0]})"
        )
    else:
        ollama_models_status = "[green]OK[/]"
        ollama_models_detail = f"installed: {', '.join(required_ollama)}"
    preflight.add_row("Local LLM models", ollama_models_status, ollama_models_detail)
    preflight.add_row(
        "Denylist",
        "[green]OK[/]" if denylist_count > 0 else "[yellow]WARN[/]",
        f"{denylist_count} hosts" if denylist_count > 0 else "0 hosts (empty denylist)",
    )
    from konnekt.osint import OSINTSettings
    from konnekt.osint._binary import resolve_binary

    osint_cfg = OSINTSettings.from_env(env_file=Path(".env"))
    hv_bin = resolve_binary("theHarvester")
    mg_bin = resolve_binary("maigret")
    osint_ok = bool(osint_cfg.enabled and hv_bin and mg_bin)
    osint_status = "[green]OK[/]" if osint_ok else "[yellow]WARN[/]"
    preflight.add_row(
        "OSINT",
        osint_status,
        (
            f"enabled={osint_cfg.enabled}, harvester={'yes' if hv_bin else 'no'}, "
            f"maigret={'yes' if mg_bin else 'no'}, holehe={osint_cfg.holehe_enabled}"
        ),
    )
    console.print(preflight)
    console.print()
    if strict and (not companies_ok or missing_ollama):
        raise typer.Exit(code=2)


@app.command("setup")
def setup_command(
    force_companies: bool = typer.Option(
        False, "--force-companies", help="Rewrite companies.csv from the starter list."
    ),
    check_dns: bool = typer.Option(
        False, "--check-dns", help="Also resolve every company domain (network)."
    ),
) -> None:
    """Make a fresh checkout runnable: .env, directories, starter companies, checks."""
    from konnekt.bootstrap import run_setup

    report = run_setup(settings, root=Path.cwd(), force_companies=force_companies)
    if report.created_env:
        console.print("[green]created[/] .env from .env.free.example")
    if report.created_companies:
        console.print(
            f"[green]companies[/] {report.created_companies} starter rows in "
            f"{report.companies_path}"
        )
    for note in report.notes:
        console.print(f"  [dim]{note}[/]")

    if check_dns:
        import asyncio as _asyncio

        from konnekt.stages.domains_resolve import resolve_synthetic_domains

        resolved = _asyncio.run(resolve_synthetic_domains(settings, limit=100, dry_run=True))
        console.print(
            f"[cyan]domain check:[/] {resolved.attempted} placeholders, "
            f"{resolved.resolved} provable"
        )

    if report.missing:
        console.print("\n[bold yellow]Still needed:[/]")
        for item in report.missing:
            console.print(f"  - {item}")
        raise typer.Exit(code=1)
    console.print("\n[green]Ready.[/] Run: konnekt run-all")


@app.command("resolve-domains")
def resolve_domains_command(
    limit: int = typer.Option(25, "--limit", min=1),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Prove domains but do not rewrite the database."
    ),
) -> None:
    """Turn board placeholders (acme.wwr) into proven real domains."""
    import asyncio as _asyncio

    from konnekt.stages.domains_resolve import resolve_synthetic_domains

    report = _asyncio.run(resolve_synthetic_domains(settings, limit=limit, dry_run=dry_run))
    table = Table(title="Domain resolution", show_header=True)
    table.add_column("company", style="cyan")
    table.add_column("placeholder")
    table.add_column("resolved")
    table.add_column("why", overflow="fold", max_width=44)
    for row in report.results:
        table.add_row(
            row.company,
            row.placeholder,
            f"[green]{row.domain}[/]" if row.domain else "[dim]-[/]",
            row.reason,
        )
    console.print(table)
    console.print(
        f"[bold]{report.resolved}[/] of {report.attempted} placeholders resolved"
        + (" (dry-run, database untouched)" if dry_run else "")
    )


def _configure_runtime(
    *,
    live: bool = False,
    headed: bool | None = None,
    browser: bool | None = None,
    bangalore: bool = False,
    jan_start: bool = False,
) -> None:
    if live:
        telemetry.set_live(True)
    if browser is not None:
        settings.browser_enabled = browser
    if headed is True:
        settings.browser_enabled = True
        settings.browser_headed = True
        settings.browser_compact = True
    elif headed is False:
        settings.browser_headed = False
    settings.bangalore_only = bangalore
    settings.january_start_only = jan_start


def _ensure_searxng_ready(active_settings: Settings, *, dry_run: bool = False) -> bool:
    """Auto-start local Docker + SearXNG before live commands run; degrade gracefully."""
    if dry_run:
        return False
    base_url = getattr(active_settings, "searxng_base_url", None)
    if not base_url:
        return False
    from konnekt.web.searxng_docker import ensure_docker_searxng, is_local_searxng

    if not is_local_searxng(base_url):
        return _tcp_probe(base_url, 80).startswith("reachable")

    ok, detail = ensure_docker_searxng(
        base_url,
        compose_file=Path.cwd() / "docker-compose.searxng.yml",
        auto_start=bool(getattr(active_settings, "searxng_auto_start", True)),
        log=lambda msg: console.print(f"[cyan]searxng:[/] {msg}"),
    )
    if ok:
        if detail != "already running":
            console.print(f"[green]SearXNG:[/] {detail} ({base_url})")
        return True
    console.print(
        f"[yellow]search warning:[/] SearXNG unavailable ({detail}); falling back to DDG/ddgs/Bing"
    )
    return False


def _apply_bangalore_to_profile(op_profile: OperatorProfile, *, bangalore: bool) -> OperatorProfile:
    if not bangalore:
        return op_profile
    locs = list(op_profile.location_preferences or [])
    if not any("bangalore" in loc.lower() or "bengaluru" in loc.lower() for loc in locs):
        locs = ["Bangalore", "Bengaluru", *locs]
    return op_profile.model_copy(update={"location_preferences": locs})


@app.command("prepare-existing")
def prepare_existing_command(
    profile: Annotated[str, typer.Option("--profile")] = "ai_ml",
    max_companies: Annotated[int, typer.Option("--max-companies", min=1)] = 15,
    max_people: Annotated[int, typer.Option("--max-people", min=1)] = 5,
    max_drafts: Annotated[int, typer.Option("--max-drafts", min=1)] = 10,
    headed: bool | None = typer.Option(
        None,
        "--headed/--headless",
        help="Toggle compact visible browser window (enables Tier-3 browser).",
    ),
    browser: bool | None = typer.Option(
        None,
        "--browser/--no-browser",
        help="Enable or disable Tier-3 browser escalation.",
    ),
    live: bool = typer.Option(
        True,
        "--live/--quiet",
        help="Stream every fetch, search, browser, LLM, and SMTP step in terminal.",
    ),
    require_verified: bool = typer.Option(
        False,
        "--require-verified",
        help="Only draft contacts with verified ('send') email addresses.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without network or DB writes."),
) -> None:
    """Resolve domains and run full job/person/email/draft enrichment on jobs already in DB."""
    import asyncio as _asyncio

    from konnekt.stages.domains_resolve import resolve_synthetic_domains
    from konnekt.stages.e2e import run_full_e2e

    _configure_runtime(
        live=live,
        headed=headed,
        browser=browser,
        bangalore=False,
        jan_start=False,
    )
    if not dry_run:
        res = _asyncio.run(resolve_synthetic_domains(settings, limit=max_companies * 3))
        if res.resolved:
            console.print(f"[cyan]domains:[/] {res.resolved}/{res.attempted} placeholders resolved")

    result = _asyncio.run(
        run_full_e2e(
            settings,
            profile_id=profile,
            board=None,
            max_companies=max_companies,
            max_people=max_people,
            max_drafts=max_drafts,
            dry_run=dry_run,
            use_search=True,
            use_research=True,
            include_unverified=not require_verified,
        )
    )
    table = Table(title=f"prepare-existing (profile={profile})", show_header=True)
    table.add_column("stage", style="cyan")
    table.add_column("ok", justify="center")
    table.add_column("detail", overflow="fold", max_width=60)
    for stage in result.stages:
        table.add_row(stage.name, "[green]yes[/]" if stage.ok else "[red]no[/]", stage.detail)
    console.print(table)
    if result.review_csv:
        console.print(f"[bold]Review CSV:[/] {result.review_csv}")
    if not result.ok:
        raise typer.Exit(code=1)


@app.command("import-consolidated")
def import_consolidated_command(
    profile: Annotated[str, typer.Option("--profile")] = "ai_ml",
    neopat_csv: Annotated[
        Path | None, typer.Option("--neopat", help="Path to NeoPAT consolidated CSV.")
    ] = None,
    roles_csv: Annotated[
        Path | None, typer.Option("--roles", help="Path to research roles.csv.")
    ] = None,
    include_roles: bool = typer.Option(
        True, "--include-roles/--neopat-only", help="Also import curated research roles.csv."
    ),
    bangalore: bool = typer.Option(
        True, "--bangalore/--all-locations", help="Filter consolidated jobs to Bangalore/Bengaluru."
    ),
    jan_start: bool = typer.Option(
        True, "--jan-start/--any-start", help="Filter out summer/non-January start conflicts."
    ),
    include_ineligible: bool = typer.Option(
        False, "--include-ineligible", help="Include rows marked Not Eligible in NeoPAT."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview matched rows without DB writes."
    ),
) -> None:
    """Import NeoPAT consolidated internships and researched roles for Bangalore Jan-start."""
    from konnekt.job_persist import persist_jobs
    from konnekt.sources.consolidated import (
        ConsolidatedArchiveMissing,
        filter_bangalore_january,
        load_neopat_jobs,
        load_research_roles,
    )

    op_profile = _load_profile_for_discover(profile)
    op_profile = _apply_bangalore_to_profile(op_profile, bangalore=bangalore)

    try:
        loaded = load_neopat_jobs(
            neopat_csv,
            bangalore_only=bangalore,
            include_ineligible=include_ineligible,
            profile=op_profile,
            settings=settings,
        )
        if include_roles:
            loaded.extend(
                load_research_roles(
                    roles_csv,
                    bangalore_only=bangalore,
                    profile=op_profile,
                    settings=settings,
                )
            )
    except ConsolidatedArchiveMissing as exc:
        console.print(f"[red]error:[/] {exc}")
        raise typer.Exit(code=2) from exc
    filtered = filter_bangalore_january(
        loaded,
        bangalore_only=bangalore,
        entry_only=True,
        require_january_signal=False if not jan_start else False,
    )
    if jan_start:
        from konnekt.sources.consolidated import is_january_compatible

        filtered = [j for j in filtered if is_january_compatible(j)]
    filtered.sort(key=lambda j: j.match_score, reverse=True)

    table = Table(title=f"Consolidated Bangalore Jobs (profile={profile}, total={len(filtered)})")
    table.add_column("Company", style="cyan")
    table.add_column("Domain")
    table.add_column("Role", overflow="fold", max_width=40)
    table.add_column("Location")
    table.add_column("Score", justify="right")
    table.add_column("Source")
    for job in filtered[:25]:
        table.add_row(
            job.company,
            job.domain,
            job.title,
            job.location or "",
            f"{job.match_score:.2f}",
            job.source,
        )
    console.print(table)
    if dry_run:
        console.print("[dim]dry-run: no jobs persisted[/]")
        return
    url_map, stats = persist_jobs(filtered, settings, profile_id=profile)
    console.print(
        f"[green]Persisted[/] {len(url_map)} consolidated jobs "
        f"(new={stats.jobs_created}, updated={stats.jobs_updated}) under profile={profile}"
    )


@app.command("run-all")
def run_all_command(
    profile: Annotated[str, typer.Option("--profile")] = "ai_ml",
    companies: Annotated[
        Path | None, typer.Option("--companies", help="CSV with name,domain rows.")
    ] = None,
    board: Annotated[
        list[str] | None,
        typer.Option("--board", help="Job board(s) to scrape (repeatable, or 'all')."),
    ] = None,
    include_consolidated: bool = typer.Option(
        False,
        "--include-consolidated",
        help="Also ingest NeoPAT consolidated jobs + researched roles before enrichment.",
    ),
    bangalore: bool = typer.Option(
        False,
        "--bangalore/--all-locations",
        help="Limit discovery and research to Bangalore/Bengaluru.",
    ),
    jan_start: bool = typer.Option(
        False,
        "--jan-start/--any-start",
        help="Keep entry/internship roles compatible with a January start.",
    ),
    headed: bool | None = typer.Option(
        None,
        "--headed/--headless",
        help="Toggle compact visible browser window (also enables Tier-3 browser).",
    ),
    browser: bool | None = typer.Option(
        None,
        "--browser/--no-browser",
        help="Enable or disable Tier-3 browser escalation.",
    ),
    max_companies: Annotated[int, typer.Option("--max-companies", min=1)] = 10,
    max_people: Annotated[int, typer.Option("--max-people", min=1)] = 5,
    max_drafts: Annotated[int, typer.Option("--max-drafts", min=1)] = 5,
    resolve: bool = typer.Option(
        True, "--resolve/--no-resolve", help="Prove real domains for board placeholders."
    ),
    search: bool = typer.Option(
        True, "--search/--no-search", help="Use the search provider during people discovery."
    ),
    research: bool = typer.Option(
        True,
        "--research/--no-research",
        help="Run bounded multi-query research before people discovery.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="No network, no LLM, no writes."),
    require_verified: bool = typer.Option(
        False,
        "--require-verified",
        help="Only draft contacts with verified ('send') email addresses.",
    ),
    osint: bool = typer.Option(
        False,
        "--osint",
        help="Run professional-profile OSINT enrichment (theHarvester + Maigret).",
    ),
    live: bool = typer.Option(
        False,
        "--live",
        help="Stream stages, fetches, browser actions, LLM calls, and clues in terminal.",
    ),
) -> None:
    """Run setup -> boards/consolidated -> domains -> research -> people -> email -> draft."""
    import asyncio as _asyncio

    from konnekt.bootstrap import missing_inputs, run_setup
    from konnekt.job_persist import persist_jobs
    from konnekt.stages.discovery import discover_company_jobs, read_companies

    _configure_runtime(
        live=live,
        headed=headed,
        browser=browser,
        bangalore=bangalore,
        jan_start=jan_start,
    )

    effective_boards = list(board) if board else (["all"] if companies is None else [])

    if not dry_run and (research or search or effective_boards or resolve):
        _ensure_searxng_ready(settings, dry_run=dry_run)

    report = run_setup(settings, root=Path.cwd())
    if report.created_companies:
        console.print(f"[green]seeded[/] {report.created_companies} starter companies")

    missing = missing_inputs(settings)
    for item in missing:
        console.print(f"[yellow]missing:[/] {item}")

    if not dry_run and settings.llm_local_base_url:
        from konnekt.llm.client import LLMClient

        if not _asyncio.run(LLMClient(settings).warm_up_local()):
            console.print(
                f"[yellow]llm warning:[/] local Ollama warm-up failed for "
                f"{settings.llm_local_model}"
            )

    op_profile = _apply_bangalore_to_profile(
        _load_profile_for_discover(profile), bangalore=bangalore
    )

    if include_consolidated and not dry_run:
        from konnekt.sources.consolidated import (
            ConsolidatedArchiveMissing,
            filter_bangalore_january,
            load_neopat_jobs,
            load_research_roles,
        )

        try:
            cons_jobs = load_neopat_jobs(
                bangalore_only=bangalore, profile=op_profile, settings=settings
            )
            cons_jobs.extend(
                load_research_roles(bangalore_only=bangalore, profile=op_profile, settings=settings)
            )
        except ConsolidatedArchiveMissing as exc:
            console.print(f"[red]error:[/] {exc}")
            raise typer.Exit(code=2) from exc
        if bangalore or jan_start:
            cons_jobs = filter_bangalore_january(cons_jobs, bangalore_only=bangalore)
        if cons_jobs:
            _, c_stats = persist_jobs(cons_jobs, settings, profile_id=profile)
            console.print(
                f"[cyan]consolidated:[/] {len(cons_jobs)} matched jobs "
                f"(new={c_stats.jobs_created}, updated={c_stats.jobs_updated})"
            )

    if effective_boards and not dry_run:
        board_jobs = _asyncio.run(
            _discover_selected_boards(
                effective_boards,
                op_profile,
                Fetcher(settings),
                bangalore=bangalore,
                jan_start=jan_start,
            )
        )
        if board_jobs:
            _, b_stats = persist_jobs(board_jobs, settings, profile_id=profile)
            console.print(
                f"[cyan]boards:[/] {len(board_jobs)} jobs "
                f"(new={b_stats.jobs_created}, updated={b_stats.jobs_updated})"
            )

    if resolve and not dry_run:
        from konnekt.stages.domains_resolve import resolve_synthetic_domains

        res = _asyncio.run(resolve_synthetic_domains(settings, limit=max_companies * 3))
        if res.resolved:
            console.print(f"[cyan]domains:[/] {res.resolved}/{res.attempted} placeholders resolved")

    companies_path = companies or (settings.input_dir / "companies.csv")
    discovered = 0
    if companies_path.exists() and not dry_run:
        rows = read_companies(companies_path)[:max_companies]
        console.print(f"[cyan]discovering[/] {len(rows)} companies from {companies_path.name}")
        shared_fetcher = Fetcher(settings)
        for company in rows:
            try:
                jobs = _asyncio.run(
                    discover_company_jobs(company, op_profile, fetcher=shared_fetcher)
                )
            except Exception as exc:  # noqa: BLE001 - one company must not stop the run
                console.print(f"  {company.domain}: {type(exc).__name__}")
                continue
            if bangalore or jan_start:
                from konnekt.sources.consolidated import filter_bangalore_january

                jobs = filter_bangalore_january(jobs, bangalore_only=bangalore)
            if jobs:
                persist_jobs(jobs, settings, profile_id=profile)
                discovered += len(jobs)
                console.print(f"  {company.domain}: {len(jobs)} jobs")
                if live:
                    for job in jobs:
                        from konnekt.job_intel import extract_salary

                        salary = extract_salary(job.description or "")
                        console.print(
                            f"    [green]job[/] {job.title} | "
                            f"{job.location or 'location unknown'} | "
                            f"{job.employment_type or 'type unknown'} | "
                            f"pay={salary.raw if salary else 'not published'} | "
                            f"{job.source} | {job.url}"
                        )
            else:
                from konnekt import clock as _clock
                from konnekt.db import connect as _connect
                from konnekt.db import init_schema as _init_schema

                _conn = _connect(settings.db_path)
                try:
                    _init_schema(_conn)
                    _conn.execute(
                        "INSERT INTO company(name,domain,source,created_at) "
                        "VALUES(?,?,?,?) ON CONFLICT(domain) DO NOTHING",
                        (company.name, company.domain, "csv", _clock.utcnow_iso()),
                    )
                    _conn.commit()
                finally:
                    _conn.close()
        console.print(f"[cyan]discovered[/] {discovered} jobs")
    elif dry_run:
        console.print("[cyan]discovery[/] skipped (dry-run)")
    else:
        console.print(f"[yellow]no companies file at {companies_path}[/] - run 'konnekt setup'")

    from konnekt.stages.e2e import run_full_e2e

    def live_progress(kind: str, payload: dict[str, object]) -> None:
        if kind == "stage_start":
            console.print(f"\n[bold cyan]>> {payload.get('message', '')}[/]")
        elif kind == "stage_end":
            console.print(f"[green]OK[/] {payload.get('message', '')}")
        elif kind == "research_start":
            console.print(
                f"[bold]research[/] {payload.get('company', '')} "
                f"({payload.get('domain', '')}) run={payload.get('run_id', '')}"
            )
        elif kind == "query":
            console.print(
                f"[cyan]query {payload.get('number')}/{payload.get('budget')}[/] "
                f"{payload.get('query')}"
            )
        elif kind == "search_hit":
            console.print(
                f"  [dim]hit {payload.get('number')}/{payload.get('budget')}[/] "
                f"{payload.get('title', '')} -> {payload.get('url', '')}"
            )
        elif kind == "fetch":
            console.print(
                f"  [yellow]fetch {payload.get('number')}/{payload.get('budget')}[/] "
                f"{payload.get('url', '')}"
            )
        elif kind == "person_clue":
            console.print(
                f"  [magenta]person clue[/] {payload.get('name', '')} ({payload.get('title', '')})"
            )
        elif kind == "email_clue":
            console.print(
                f"  [magenta]contact clue[/] {payload.get('email', '')} "
                f"for {payload.get('person', '')}"
            )
        elif kind == "salary_clue":
            console.print(
                f"  [green]pay clue[/] {payload.get('raw', '')} "
                f"({payload.get('currency', '')}/{payload.get('period', '')})"
            )
        elif kind == "job_enriched":
            salary = payload.get("salary") or "salary not found"
            console.print(
                f"  [green]job intelligence[/] job={payload.get('job_id')} "
                f"pay={salary} techs={payload.get('tech_count', 0)}"
            )
        elif kind == "research_stop":
            console.print(
                f"[green]research stop[/] reason={payload.get('reason', '')} "
                f"people={payload.get('people', 0)} emails={payload.get('emails', 0)}"
            )

    result = _asyncio.run(
        run_full_e2e(
            settings,
            profile_id=profile,
            board=None,
            max_companies=max_companies,
            max_people=max_people,
            max_drafts=max_drafts,
            dry_run=dry_run,
            use_search=search,
            use_research=research,
            include_unverified=not require_verified,
            osint_enabled=True if osint else None,
            progress=live_progress if live else None,
        )
    )
    table = Table(title=f"run-all (profile={profile})", show_header=True)
    table.add_column("stage", style="cyan")
    table.add_column("ok", justify="center")
    table.add_column("detail", overflow="fold", max_width=60)
    for stage in result.stages:
        table.add_row(stage.name, "[green]yes[/]" if stage.ok else "[red]no[/]", stage.detail)
    console.print(table)
    if result.review_csv:
        console.print(f"[bold]Review CSV:[/] {result.review_csv}")
    if not result.ok:
        raise typer.Exit(code=1)


@app.command("domain-check")
def domain_check_command(
    domain: Annotated[
        str, typer.Option("--domain", help="Domain to check; defaults to the SMTP identity.")
    ] = "",
) -> None:
    """Is the sending domain ready for real outreach? MX, SPF, DMARC, DKIM."""
    from konnekt.email_identity import check_domain, sending_address

    target = domain.strip()
    if not target:
        address = sending_address(settings)
        target = address.split("@")[-1] if "@" in address else ""
    if not target:
        console.print(
            "[red]no domain[/] - set KONNEKT_SMTP_MAIL_FROM or "
            "KONNEKT_OPERATOR_EMAIL, or pass --domain"
        )
        raise typer.Exit(code=2)

    result = check_domain(target)
    table = Table(title=f"Email identity: {target}", show_header=True)
    table.add_column("record", style="cyan")
    table.add_column("found")
    table.add_column("value", overflow="fold", max_width=58)
    table.add_row(
        "MX (receive)",
        "[green]yes[/]" if result["mx"] else "[red]no[/]",
        "; ".join(result["mx"][:2]) or "-",
    )
    table.add_row(
        "SPF (send)",
        "[green]yes[/]" if result["spf"] else "[red]no[/]",
        "; ".join(result["spf"][:1]) or "-",
    )
    table.add_row(
        "DMARC",
        "[green]yes[/]" if result["dmarc"] else "[red]no[/]",
        "; ".join(result["dmarc"][:1]) or "-",
    )
    table.add_row(
        "DKIM (default)",
        "[green]yes[/]" if result["dkim_default"] else "[yellow]no[/]",
        "selector default._domainkey",
    )
    table.add_row("A", "yes" if result["a"] else "no", ", ".join(result["a"][:2]) or "-")
    console.print(table)

    if result["guidance"]:
        console.print("[bold]To fix:[/]")
        for tip in result["guidance"]:
            console.print(f"  - {tip}")
    else:
        console.print("[green]All required records present.[/]")
    console.print(
        f"\n[bold]Verification mode:[/] {settings.smtp_verify_mode}   "
        f"[bold]MAIL FROM:[/] {settings.smtp_mail_from or '(unset)'}"
    )


def _show_platform_budgets() -> None:
    try:
        conn = connect(settings.db_path)
        rows = conn.execute("SELECT host, count_today, day FROM domain_state").fetchall()
        conn.close()
    except Exception:
        rows = []
    platforms = ("linkedin.com", "indeed.com", "glassdoor.com")
    today = datetime.now(UTC).date().isoformat()
    console.print("[bold]Daily platform budget used:[/]")
    for platform in platforms:
        used = sum(
            int(row["count_today"])
            for row in rows
            if row["day"] == today
            and (row["host"] == platform or row["host"].endswith("." + platform))
        )
        rule = DomainPolicy.load(settings.domain_policy_path, settings).resolve(platform)
        console.print(f"  {platform}: {used}/{rule.daily_cap}")


def _obscura_version(executable: Path) -> str:
    try:
        completed = subprocess.run(
            [str(executable), "--version"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "version unavailable"
    version_text = completed.stdout.strip() or completed.stderr.strip()
    return version_text or "version unavailable"


@app.command()
def fetch(
    url: str,
    tier: int = typer.Option(1, min=1, max=3),
    no_cache: bool = typer.Option(False, "--no-cache"),
    text: bool = typer.Option(False, "--text"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Fetch one URL through the router; --dry-run never makes a request."""
    if dry_run:
        from urllib.parse import urlsplit

        host = urlsplit(url).hostname or "(invalid URL)"
        rule = DomainPolicy.load(settings.domain_policy_path, settings).resolve(host)
        console.print(
            f"Would fetch {url} through policy: enabled={rule.enabled}, "
            f"daily_cap={rule.daily_cap}, max_tier={rule.max_tier}; no request made"
        )
        return
    try:
        result = asyncio.run(Fetcher(settings).fetch(url, min_tier=tier, use_cache=not no_cache))
    except FetchError as exc:
        console.print(f"[red]Fetch failed:[/] {exc}")
        raise typer.Exit(code=1) from exc
    from konnekt.web.detect import classify_response

    classification = classify_response(result.status or 0, {}, result.html)
    console.print(
        f"final_url={result.final_url} status={result.status} tier={result.tier} "
        f"blocked={classification in {'blocked', 'challenge', 'rate_limited'}} "
        f"from_cache={result.from_cache}"
    )
    if text:
        from bs4 import BeautifulSoup

        cleaned = " ".join(BeautifulSoup(result.html, "lxml").get_text(" ").split())
        console.print(_terminal_safe_text(cleaned[:500]) if cleaned else "empty body")


@app.command("import-pages")
def import_pages(
    dry_run: bool = typer.Option(False, "--dry-run"),
    delete_after: bool = typer.Option(False, "--delete-after"),
) -> None:
    """Import operator-saved HTML/MHTML/text pages without making network calls."""
    directory = settings.input_dir / "saved_pages"
    if dry_run:
        replay_settings = _replay_settings(settings)
        replay_db = connect(replay_settings.db_path)
        try:
            init_schema(replay_db)
        finally:
            replay_db.close()
    pages = [parse_saved_page(path) for path in saved_page_paths(directory)]
    if not pages:
        console.print(f"No saved pages found in {directory}")
        return
    recognized = [page for page in pages if page.status == "recognized"]
    for page in pages:
        console.print(f"{page.path.name}: {page.kind} -> {page.status}")
        for field_name, value in page.evidence:
            console.print(f"  {field_name}: {value}")
    if dry_run:
        console.print(
            f"Would import {len(recognized)} of {len(pages)} saved pages; "
            "no files or records changed"
        )
        return
    for page in recognized:
        persist_import(page, settings)
        if delete_after:
            page.path.unlink()
    console.print(f"Imported {len(recognized)} of {len(pages)} saved pages")


@app.command("seed-companies")
def seed_companies(
    target: int = typer.Option(25, "--target", min=8, max=25),
    dry_run: bool = typer.Option(False, "--dry-run"),
    from_cache: bool = typer.Option(False, "--from-cache"),
    sources: str = typer.Option("hn,ats,ddg", "--sources"),
    max_minutes: float = typer.Option(20.0, "--max-minutes", min=0.1),
) -> None:
    """Seed matching companies from public hiring sources or the local page cache."""
    try:
        companies, stats = seed_sync(
            target=target,
            dry_run=dry_run,
            from_cache=from_cache,
            sources=sources.split(","),
            max_minutes=max_minutes,
        )
    except KeyboardInterrupt:
        console.print("Seeding stopped; completed source results were kept.")
        return
    except Exception as exc:
        console.print(f"[red]Seed failed:[/] {type(exc).__name__}: {exc}")
        raise typer.Exit(code=1) from exc
    if dry_run:
        return
    if len(companies) < 8:
        console.print("STOP: fewer than 8 companies passed the acceptance checks")
        for source, item in stats.items():
            console.print(
                f"  {source}: pages={item.pages}, companies={item.companies}, "
                f"blocks={item.blocks}, robots_refusals={item.robots_refusals}"
            )
        return
    console.print(
        f"Seeded {len(companies)} accepted companies (target {target}); "
        "company rows and matching jobs were written"
    )
    for source, item in stats.items():
        console.print(
            f"  {source}: pages={item.pages}, companies={item.companies}, "
            f"blocks={item.blocks}, robots_refusals={item.robots_refusals}, "
            f"unrecognised={item.unrecognised}"
        )


@profile_app.command("ingest")
def profile_ingest(
    resume: Path,
    track: str = typer.Option(
        None,
        "--track",
        help="Profile track (data_analyst, swe, ai_ml). Also persists to the profiles table.",
    ),
) -> None:
    """Extract a deterministic, editable profile from a resume document."""
    if not resume.is_file():
        console.print(f"[red]Resume not found:[/] {resume}")
        raise typer.Exit(code=2)
    profile = extract_profile(read_resume(resume))
    if track:
        from konnekt.stages.profile import apply_track_defaults

        profile = apply_track_defaults(profile, track)
    output_path = settings.data_dir / "profile.json"
    save_profile(profile, output_path)
    console.print(output_path.read_text(encoding="utf-8"))
    if track:
        _persist_profile_row(track, resume, profile)


def _persist_profile_row(track: str, resume: Path, profile: OperatorProfile) -> None:
    """Persist a profiles-table row for this track (idempotent per track)."""
    import sqlite3

    from konnekt import profiles as _profiles

    db_path = settings.data_dir / "cache" / "konnekt.db"
    if not db_path.exists():
        console.print(
            f"[yellow]warning:[/] database missing at {db_path}; "
            f"profile '{track}' was written to data/profile.json only. "
            f"Run 'konnekt init-db' then re-run with --track."
        )
        return
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        _profiles.ensure_schema(conn)
        row = _profiles.Profile(
            profile_id=track,
            track=track,
            resume_path=str(resume),
            resume_sha256=_profiles.resume_sha256(resume),
            skills=list(profile.skills),
            target_titles=list(profile.target_titles),
            localities=list(getattr(profile, "location_preferences", [])),
        )
        saved = _profiles.upsert_profile(conn, row)
        console.print(
            f"[green]saved profile:[/] profile_id={saved.profile_id} "
            f"track={saved.track} skills={len(saved.skills)} "
            f"titles={len(saved.target_titles)}"
        )
    finally:
        conn.close()


@profile_app.command("list")
def profile_list() -> None:
    """List all operator profiles."""
    import sqlite3
    from pathlib import Path as _Path

    from konnekt import profiles as _profiles

    db_path = _Path("data/cache/konnekt.db")
    if not db_path.exists():
        typer.echo("no database; run 'konnekt init-db' first", err=True)
        raise typer.Exit(code=1)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        _profiles.ensure_schema(conn)
        profiles = _profiles.list_profiles(conn)
        if not profiles:
            typer.echo(
                "no profiles yet. Ingest one: konnekt profile ingest <resume> --track <track>"
            )
            return
        for p in profiles:
            typer.echo(
                f"{p.profile_id:<16}  track={p.track:<12}  "
                f"titles={len(p.target_titles):<2}  "
                f"skills={len(p.skills):<2}  "
                f"localities={len(p.localities):<2}"
            )
    finally:
        conn.close()


@profile_app.command("show")
def profile_show(
    track: str = typer.Argument(..., help="profile_id or track alias"),
) -> None:
    """Show a specific profile's full contents."""
    import sqlite3
    from pathlib import Path as _Path

    from konnekt import profiles as _profiles

    db_path = _Path("data/cache/konnekt.db")
    if not db_path.exists():
        typer.echo("no database; run 'konnekt init-db' first", err=True)
        raise typer.Exit(code=1)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        _profiles.ensure_schema(conn)
        try:
            profile_id = _profiles.resolve_profile_arg(conn, track)
        except ValueError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=1) from None
        p = _profiles.get_profile(conn, profile_id)
        if p is None:
            typer.echo(f"error: profile '{track}' not found", err=True)
            raise typer.Exit(code=1)
        typer.echo(f"profile_id:       {p.profile_id}")
        typer.echo(f"track:            {p.track}")
        typer.echo(f"seniority:        {p.seniority}")
        if p.years_experience is not None:
            typer.echo(f"years_experience: {p.years_experience}")
        typer.echo(f"resume_path:      {p.resume_path or '(none)'}")
        typer.echo(f"skills:           {', '.join(p.skills) if p.skills else '(none)'}")
        titles = ", ".join(p.target_titles) if p.target_titles else "(none)"
        typer.echo(f"target_titles:    {titles}")
        typer.echo(f"localities:       {', '.join(p.localities) if p.localities else '(none)'}")
        if p.notes:
            typer.echo(f"notes:            {p.notes}")
        typer.echo(f"created_at:       {p.created_at}")
        typer.echo(f"updated_at:       {p.updated_at}")
    finally:
        conn.close()


def _load_profile_for_discover(track: str | None) -> OperatorProfile:
    """Load an OperatorProfile for the discover command.

    If `track` is given, read from the profiles table (multi-profile mode).
    Otherwise fall back to data/profile.json (legacy single-profile mode).
    """
    if track is None:
        profile_path = settings.data_dir / "profile.json"
        if not profile_path.is_file():
            console.print(f"[red]error:[/] {profile_path} not found and no --profile given")
            raise typer.Exit(code=2)
        return OperatorProfile.model_validate_json(profile_path.read_text(encoding="utf-8"))

    import sqlite3

    from konnekt import profiles as _profiles

    db_path = settings.data_dir / "cache" / "konnekt.db"
    if not db_path.exists():
        console.print(f"[red]error:[/] database missing: {db_path} (run 'konnekt init-db')")
        raise typer.Exit(code=2)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        _profiles.ensure_schema(conn)
        try:
            profile_id = _profiles.resolve_profile_arg(conn, track)
        except ValueError as exc:
            console.print(f"[red]error:[/] {exc}")
            raise typer.Exit(code=2) from None
        row = _profiles.get_profile(conn, profile_id)
        if row is None:
            console.print(f"[red]error:[/] profile '{track}' not found")
            raise typer.Exit(code=2)
        kwargs: dict = {
            "skills": list(row.skills),
            "target_titles": list(row.target_titles),
        }
        if "location_preferences" in OperatorProfile.model_fields:
            kwargs["location_preferences"] = list(row.localities)
        return OperatorProfile(**kwargs)
    finally:
        conn.close()


def _board_dispatch(
    *,
    board_india: bool = True,
    board_entry_level: str = "lenient",
    board_india_entry: bool = True,
):
    from konnekt.sources.wellfound import fetch_wellfound_jobs

    async def _wellfound(profile, *, fetcher):
        return await fetch_wellfound_jobs(
            profile,
            fetcher=fetcher,
            india=board_india,
            entry_level_mode=board_entry_level,
            india_requires_entry=board_india_entry,
        )

    async def _instahyre(profile, *, fetcher):
        from konnekt.sources.instahyre import fetch_instahyre_jobs

        return await fetch_instahyre_jobs(profile, fetcher=fetcher)

    async def _remotive(profile, *, fetcher):
        from konnekt.sources.remotive import fetch_remotive_jobs

        return await fetch_remotive_jobs(profile, fetcher=fetcher)

    async def _remoteok(profile, *, fetcher):
        from konnekt.sources.remoteok import fetch_remoteok_jobs

        return await fetch_remoteok_jobs(profile, fetcher=fetcher)

    async def _himalayas(profile, *, fetcher):
        from konnekt.sources.himalayas import fetch_himalayas_jobs

        return await fetch_himalayas_jobs(profile, fetcher=fetcher)

    async def _unstop(profile, *, fetcher):
        from konnekt.sources.unstop import fetch_unstop_jobs

        return await fetch_unstop_jobs(profile, fetcher=fetcher)

    async def _weworkremotely(profile, *, fetcher):
        from konnekt.sources.weworkremotely import fetch_wwr_jobs

        return await fetch_wwr_jobs(profile, fetcher=fetcher)

    async def _hirist(profile, *, fetcher):
        from konnekt.sources.hirist import fetch_hirist_jobs

        return await fetch_hirist_jobs(profile, fetcher=fetcher)

    async def _cutshort(profile, *, fetcher):
        from konnekt.sources.cutshort import fetch_cutshort_jobs

        return await fetch_cutshort_jobs(profile, fetcher=fetcher)

    async def _foundit(profile, *, fetcher):
        from konnekt.sources.foundit import fetch_foundit_jobs

        return await fetch_foundit_jobs(profile, fetcher=fetcher)

    async def _hn(profile, *, fetcher):
        from konnekt.sources.hn import fetch_hn_jobs

        return await fetch_hn_jobs(profile, fetcher=fetcher)

    async def _yc(profile, *, fetcher):
        from konnekt.sources.yc import fetch_yc_jobs

        return await fetch_yc_jobs(profile, fetcher=fetcher)

    async def _wtj(profile, *, fetcher):
        from konnekt.sources.wtj import fetch_wtj_jobs

        return await fetch_wtj_jobs(profile, fetcher=fetcher)

    async def _naukri(profile, *, fetcher):
        from konnekt.sources.naukri import fetch_naukri_jobs

        return await fetch_naukri_jobs(profile, fetcher=fetcher)

    async def _startup_jobs(profile, *, fetcher):
        from konnekt.sources.startup_jobs import fetch_startup_jobs

        return await fetch_startup_jobs(profile, fetcher=fetcher)

    async def _serp_jobs(profile, *, fetcher):
        from konnekt.sources.search_jobs import fetch_serp_jobs

        return await fetch_serp_jobs(profile, fetcher=fetcher)

    async def _linkedin(profile, *, fetcher):
        from konnekt.sources.linkedin import fetch_linkedin_jobs

        return await fetch_linkedin_jobs(profile, fetcher=fetcher)

    async def _indeed(profile, *, fetcher):
        from konnekt.sources.indeed import fetch_indeed_jobs

        return await fetch_indeed_jobs(profile, fetcher=fetcher)

    async def _glassdoor(profile, *, fetcher):
        from konnekt.sources.glassdoor import fetch_glassdoor_jobs

        return await fetch_glassdoor_jobs(profile, fetcher=fetcher)

    return {
        "wellfound": _wellfound,
        "instahyre": _instahyre,
        "remotive": _remotive,
        "remoteok": _remoteok,
        "himalayas": _himalayas,
        "unstop": _unstop,
        "weworkremotely": _weworkremotely,
        "hirist": _hirist,
        "cutshort": _cutshort,
        "foundit": _foundit,
        "hn": _hn,
        "yc": _yc,
        "wtj": _wtj,
        "naukri": _naukri,
        "startup.jobs": _startup_jobs,
        "serp-jobs": _serp_jobs,
        "linkedin": _linkedin,
        "indeed": _indeed,
        "glassdoor": _glassdoor,
    }


async def _discover_selected_boards(
    board: list[str],
    op_profile: OperatorProfile,
    fetcher: Fetcher,
    *,
    board_india: bool = True,
    board_entry_level: str = "lenient",
    board_india_entry: bool = True,
    bangalore: bool = False,
    jan_start: bool = False,
) -> list:
    from konnekt.job_intel import extract_salary, passes_pay_floor
    from konnekt.sources.consolidated import filter_bangalore_january
    from konnekt.sources.wellfound import filter_jobs_for_operator as _filter_ops
    from konnekt.stages.matching import match_job

    board_fetchers = _board_dispatch(
        board_india=board_india,
        board_entry_level=board_entry_level,
        board_india_entry=board_india_entry,
    )
    boards_to_run = list(board_fetchers.keys()) if "all" in board else list(board)
    from konnekt.web.tiers.browser import close_session

    collected: list = []
    try:
        for board_name in boards_to_run:
            fetcher_fn = board_fetchers.get(board_name)
            if fetcher_fn is None:
                console.print(f"[yellow]unknown board:[/] {board_name}")
                continue
            telemetry.emit("STAGE", f"scraping board={board_name}")
            try:
                board_jobs = await fetcher_fn(op_profile, fetcher=fetcher)
                raw_count = len(board_jobs)
                board_jobs = _filter_ops(
                    board_jobs,
                    entry_level_mode=board_entry_level,
                    india_requires_entry_level=board_india_entry,
                )
                if bangalore or jan_start:
                    board_jobs = filter_bangalore_january(board_jobs, bangalore_only=bangalore)
                scored_jobs = []
                for j in board_jobs:
                    sal = extract_salary(j.description or "")
                    if not passes_pay_floor(sal, min_monthly_inr=30_000):
                        continue
                    scored_jobs.append(match_job(j, op_profile))
                collected.extend(scored_jobs)
                console.print(
                    f"  {board_name}: {len(scored_jobs)} jobs"
                    + (f" (filtered from {raw_count})" if raw_count != len(scored_jobs) else "")
                )
            except Exception as exc:  # noqa: BLE001
                console.print(f"  {board_name}: error {type(exc).__name__}: {exc}")
    finally:
        await close_session()
    seen: set[str] = set()
    unique: list = []
    for j in collected:
        if j.url not in seen:
            seen.add(j.url)
            unique.append(j)
    unique.sort(key=lambda j: (bool(j.remote), float(j.match_score)), reverse=True)
    return unique


@app.command("discover")
def discover(
    companies: Annotated[
        Path | None,
        typer.Option(
            "--companies",
            exists=True,
            dir_okay=False,
            help="Company list CSV (name,domain). Omit with --skip-companies.",
        ),
    ] = None,
    dry_run: bool = typer.Option(False, "--dry-run"),
    include_hn: bool = typer.Option(False, "--include-hn"),
    limit: Annotated[int | None, typer.Option("--limit", min=1)] = None,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="Profile track or profile_id (reads from profiles table). "
            "Omit for legacy data/profile.json.",
        ),
    ] = None,
    intel: bool = typer.Option(
        False,
        "--intel",
        help="Persist jobs, enrich salary/tech, and score company reputation.",
    ),
    board: Annotated[
        list[str] | None,
        typer.Option(
            "--board",
            help="Board source to scrape (repeatable, or 'all').",
        ),
    ] = None,
    skip_companies: bool = typer.Option(
        False,
        "--skip-companies",
        help="Run board-only discovery without a companies CSV.",
    ),
    board_india: bool = typer.Option(
        True,
        "--board-india/--no-board-india",
        help="Scope board results to India (default: on).",
    ),
    bangalore: bool = typer.Option(
        False,
        "--bangalore/--all-locations",
        help="Limit board/company jobs to Bangalore/Bengaluru.",
    ),
    jan_start: bool = typer.Option(
        False,
        "--jan-start/--any-start",
        help="Keep entry/internship roles compatible with a January start.",
    ),
    headed: bool | None = typer.Option(
        None,
        "--headed/--headless",
        help="Toggle compact visible browser window (enables Tier-3 browser).",
    ),
    browser: bool | None = typer.Option(
        None,
        "--browser/--no-browser",
        help="Enable or disable Tier-3 browser escalation.",
    ),
    live: bool = typer.Option(
        False,
        "--live",
        help="Stream every fetch, search, browser, and LLM event in terminal.",
    ),
    board_entry_level: Annotated[
        str,
        typer.Option(
            "--board-entry-level",
            help="Entry-level matching: strict or lenient (default: lenient).",
        ),
    ] = "lenient",
    board_india_entry: bool = typer.Option(
        True,
        "--board-india-entry/--no-board-india-entry",
        help="Also require entry-level titles for India jobs (default: on).",
    ),
    strict_entry: bool = typer.Option(
        False,
        "--strict-entry",
        help="Only accept jobs whose title explicitly says Junior/Entry/Intern/Grad.",
    ),
    smart: bool = typer.Option(
        False,
        "--smart",
        help="Use LLM to classify each job (level, india_eligible, resume_match). "
        "Slower (~1s/job) but reads descriptions. Requires Groq configured.",
    ),
) -> None:
    """Find public jobs from company sites, HN, and/or boards; dry-run makes no requests."""
    _configure_runtime(
        live=live,
        headed=headed,
        browser=browser,
        bangalore=bangalore,
        jan_start=jan_start,
    )

    if board is None:
        board = []

    if board_entry_level not in ("strict", "lenient"):
        console.print(
            f"[red]error:[/] --board-entry-level must be strict or lenient "
            f"(got {board_entry_level!r})"
        )
        raise typer.Exit(code=2)
    # --strict-entry is a convenience override
    if strict_entry:
        board_entry_level = "strict"

    if companies is None and not skip_companies:
        console.print("[red]error:[/] --companies is required unless --skip-companies is set")
        raise typer.Exit(code=2)

    company_rows: list = []
    if companies is not None:
        company_rows = read_companies(companies)
        if limit is not None:
            company_rows = company_rows[:limit]

    if dry_run:
        console.print("Discovery plan (no requests made):")
        if profile is not None:
            console.print(f"  profile: {profile}")
        if company_rows:
            for item in plan_discovery(company_rows, settings):
                console.print(f"  {item}")
        for b in board:
            console.print(
                f"  board: {b} india={board_india} bangalore={bangalore} "
                f"india_entry={board_india_entry} "
                f"entry_level={board_entry_level}"
            )
        if include_hn and company_rows:
            rule = DomainPolicy.load(settings.domain_policy_path, settings).resolve(
                "hacker-news.firebaseio.com"
            )
            console.print(
                f"  https://hacker-news.firebaseio.com/v0/user/whoishiring.json "
                f"cap={rule.daily_cap} enabled={rule.enabled}"
            )
        return

    if company_rows:
        _require_operator_inputs()
        if (
            companies is not None
            and companies.resolve() != (settings.input_dir / "companies.csv").resolve()
        ):
            console.print(
                "[red]Discovery refused:[/] live company runs require data/input/companies.csv."
            )
            raise typer.Exit(code=2)

    op_profile = _apply_bangalore_to_profile(
        _load_profile_for_discover(profile), bangalore=bangalore
    )
    fetcher = Fetcher(settings)

    async def run_discovery():
        collected = []
        if company_rows and not skip_companies:
            for company in company_rows:
                collected.extend(await discover_company_jobs(company, op_profile, fetcher=fetcher))
            if include_hn:
                collected.extend(await discover_hn_signals(company_rows, op_profile))

        board_fetchers = _board_dispatch(
            board_india=board_india,
            board_entry_level=board_entry_level,
            board_india_entry=board_india_entry,
        )

        # Expand 'all' to every registered board (use new name to avoid shadowing)
        _boards_to_run = list(board_fetchers.keys()) if "all" in board else list(board)

        for board_name in _boards_to_run:
            fetcher_fn = board_fetchers.get(board_name)
            if fetcher_fn is None:
                console.print(f"[yellow]unknown board:[/] {board_name}")
                continue
            try:
                board_jobs = await fetcher_fn(op_profile, fetcher=fetcher)
                raw_count = len(board_jobs)
                if smart:
                    # --smart: no pre-filter. LLM classifies first, then SQL
                    # filter in _run_job_intel picks the accepted subset.
                    if bangalore or jan_start:
                        from konnekt.sources.consolidated import filter_bangalore_january

                        board_jobs = filter_bangalore_january(
                            board_jobs, bangalore_only=bangalore, entry_only=False
                        )
                    collected.extend(board_jobs)
                    console.print(f"  {board_name}: {len(board_jobs)} jobs (LLM will filter)")
                else:
                    # Non-smart: regex filter (existing behavior)
                    from konnekt.sources.wellfound import (
                        filter_jobs_for_operator as _filter_ops,
                    )

                    board_jobs = _filter_ops(
                        board_jobs,
                        entry_level_mode=board_entry_level,
                        india_requires_entry_level=board_india_entry,
                    )
                    if bangalore or jan_start:
                        from konnekt.sources.consolidated import filter_bangalore_january

                        board_jobs = filter_bangalore_january(board_jobs, bangalore_only=bangalore)
                    collected.extend(board_jobs)
                    if raw_count != len(board_jobs):
                        console.print(
                            f"  {board_name}: {len(board_jobs)} jobs (filtered from {raw_count})"
                        )
                    else:
                        console.print(f"  {board_name}: {len(board_jobs)} jobs")
            except Exception as exc:  # noqa: BLE001
                console.print(f"  {board_name}: error {type(exc).__name__}: {exc}")
        seen: set[str] = set()
        unique: list = []
        for j in collected:
            if j.url in seen:
                continue
            seen.add(j.url)
            unique.append(j)
        return unique

    jobs = asyncio.run(run_discovery())
    persist_invite_signals(jobs, settings)
    output_path = settings.output_dir / "discovered_jobs.csv"
    save_jobs(jobs, output_path)
    console.print(f"Discovered {len(jobs)} jobs -> {output_path}")

    if intel:
        _run_job_intel(jobs, profile or "default", settings, smart=smart)


def _run_job_intel(jobs: list, profile_id: str, settings, *, smart: bool = False) -> None:
    """Persist + enrich + reputation-score the given jobs; print a ranked table.

    Order matters:
      1. persist_jobs        -> creates job rows, returns id mapping
      2. LLM classification  -> updates seniority / india_eligible on those rows
      3. enrich_job_row      -> regex extraction (salary, tech)
      4. compute reputation  -> arithmatic
      5. query + display     -> reads final state
    """
    import json

    from rich.table import Table

    from konnekt.db import connect
    from konnekt.job_enrich import enrich_job_row
    from konnekt.job_persist import persist_jobs
    from konnekt.job_reputation import compute_company_reputation, is_acceptable

    url_to_id, stats = persist_jobs(jobs, settings, profile_id=profile_id)
    if not url_to_id:
        console.print("[yellow]intel: no jobs to enrich[/]")
        return

    job_ids = list(url_to_id.values())

    # Step 2: LLM classification on the JUST-PERSISTED job IDs
    if smart:
        console.print("[cyan]LLM classification running...[/]")
        try:
            import asyncio as _asyncio

            from konnekt.stages.job_intel_llm import enrich_jobs_with_llm

            llm_stats = _asyncio.run(
                enrich_jobs_with_llm(
                    settings,
                    profile_id=profile_id,
                    job_ids=job_ids,
                    max_jobs=len(job_ids),
                )
            )
            console.print(
                f"  LLM classified {llm_stats['classified']} jobs ({llm_stats['errors']} errors)"
            )
        except Exception as exc:  # noqa: BLE001
            console.print(f"[yellow]LLM classification failed:[/] {exc}")

    # Step 3: Regex extraction (salary, tech stack) - runs after LLM
    for jid in job_ids:
        enrich_job_row(jid, settings)

    domains = sorted({j.domain.strip().lower() for j in jobs if j.domain})
    by_domain = {d: compute_company_reputation(d, settings) for d in domains}

    conn = connect(settings.db_path)
    try:
        placeholders = ",".join("?" * len(url_to_id))
        if smart:
            # Filter by LLM classification: junior/mid + India-eligible
            rows = conn.execute(
                f"SELECT j.*, c.domain AS company_domain, c.name AS company_name "
                f"FROM job j JOIN company c ON c.id = j.company_id "
                f"WHERE j.id IN ({placeholders}) "
                f"AND j.seniority IN ('intern','entry','mid') "
                f"AND j.india_eligible = 1 "
                f"ORDER BY j.resume_match_score DESC, j.reputation_score DESC",
                list(url_to_id.values()),
            ).fetchall()
            total_fetched = len(url_to_id)
            console.print(
                f"[cyan]LLM filter:[/] {len(rows)} of {total_fetched} jobs pass "
                f"(level in intern/entry/mid AND india_eligible=yes)"
            )
        else:
            rows = conn.execute(
                f"SELECT j.*, c.domain AS company_domain, c.name AS company_name "
                f"FROM job j JOIN company c ON c.id = j.company_id "
                f"WHERE j.id IN ({placeholders}) "
                f"ORDER BY j.reputation_score DESC, j.salary_min DESC",
                list(url_to_id.values()),
            ).fetchall()
    finally:
        conn.close()

    table = Table(
        title=f"Job intel (profile={profile_id})",
        show_header=True,
        header_style="bold",
    )
    table.add_column("title", style="cyan", overflow="fold", max_width=40)
    table.add_column("company", style="green")
    table.add_column("level", justify="center", width=8)
    table.add_column("IN", justify="center", width=3)
    if smart:
        table.add_column("match", justify="right", width=6)
    table.add_column("salary", justify="right")
    table.add_column("tech", justify="right")
    table.add_column("rep", justify="right")
    table.add_column("accept", justify="center")
    table.add_column("reason")

    accepted = 0
    for row in rows:
        domain = row["company_domain"]
        rep = by_domain.get(domain)

        if row["salary_min"] is None:
            salary_str = "-"
        elif row["salary_min"] == row["salary_max"]:
            salary_str = f"{row['salary_currency'] or ''}{row['salary_min']:,}"
        else:
            salary_str = (
                f"{row['salary_currency'] or ''}{row['salary_min']:,}-{row['salary_max']:,}"
            )

        try:
            tech = json.loads(row["tech_stack_json"] or "[]")
        except json.JSONDecodeError:
            tech = []

        rep_str = f"{(row['reputation_score'] or 0.0):.2f}"

        if rep is None:
            ok, reason = False, "no-reputation"
        else:
            ok, reason = is_acceptable(row, rep)

        # --smart: allow good LLM matches even when salary/reputation are missing
        if smart and not ok:
            try:
                match = row["resume_match_score"]
                india_ok = row["india_eligible"]
            except (IndexError, KeyError):
                match, india_ok = None, None
            if match is not None and match >= 0.65 and india_ok == 1:
                ok = True
                reason = f"llm_match:{match:.2f}"

        if ok:
            accepted += 1

        # Fetch LLM/seniority fields
        try:
            level = row["seniority"] if "seniority" in row.keys() else "?"
        except (IndexError, KeyError):
            level = "?"
        try:
            india_ok = row["india_eligible"] if "india_eligible" in row.keys() else None
        except (IndexError, KeyError):
            india_ok = None
        india_mark = "yes" if india_ok == 1 else ("no" if india_ok == 0 else "?")
        if smart:
            try:
                match_val = row["resume_match_score"]
                match_str = f"{match_val:.2f}" if match_val is not None else "-"
            except (IndexError, KeyError):
                match_str = "-"
            table.add_row(
                row["title"],
                row["company_name"],
                level or "?",
                india_mark,
                match_str,
                salary_str,
                str(len(tech)),
                rep_str,
                "yes" if ok else "no",
                reason,
            )
        else:
            table.add_row(
                row["title"],
                row["company_name"],
                level or "?",
                india_mark,
                salary_str,
                str(len(tech)),
                rep_str,
                "yes" if ok else "no",
                reason,
            )

    console.print(table)
    console.print(
        f"[bold]Intel summary:[/] {len(rows)} jobs, {accepted} acceptable, "
        f"{len(domains)} companies "
        f"({stats.jobs_created} new, {stats.jobs_updated} updated)"
    )


@app.command("job-intel")
def job_intel_command(
    domain: Annotated[
        str | None,
        typer.Option("--domain", help="Company domain to enrich"),
    ] = None,
    all_jobs: bool = typer.Option(False, "--all", help="Enrich every un-enriched job in the DB"),
    limit: Annotated[int | None, typer.Option("--limit", min=1)] = None,
) -> None:
    """Enrich existing DB jobs with salary/tech; score company reputation."""
    from konnekt.db import connect
    from konnekt.job_enrich import enrich_job_row
    from konnekt.job_reputation import compute_company_reputation

    if not domain and not all_jobs:
        console.print("[red]job-intel requires --domain X or --all[/]")
        raise typer.Exit(code=2)

    conn = connect(settings.db_path)
    try:
        if domain:
            d = domain.strip().lower()
            rows = conn.execute(
                "SELECT j.id FROM job j JOIN company c ON c.id=j.company_id WHERE c.domain=?",
                (d,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT id FROM job WHERE enriched_at IS NULL").fetchall()
            if limit:
                rows = rows[:limit]
    finally:
        conn.close()

    if not rows:
        console.print("[yellow]no jobs matched[/]")
        return

    enriched = 0
    for r in rows:
        result = enrich_job_row(cast(int, r["id"]), settings)
        if result and not result.skipped:
            enriched += 1

    domains: set[str] = set()
    if domain:
        domains.add(domain.strip().lower())
    else:
        ids = [cast(int, r["id"]) for r in rows]
        if ids:
            conn = connect(settings.db_path)
            try:
                placeholders = ",".join("?" * len(ids))
                for row in conn.execute(
                    f"SELECT DISTINCT c.domain FROM job j "
                    f"JOIN company c ON c.id=j.company_id "
                    f"WHERE j.id IN ({placeholders})",
                    ids,
                ):
                    domains.add(row["domain"])
            finally:
                conn.close()

    for d in sorted(domains):
        rep = compute_company_reputation(d, settings)
        console.print(f"  {d}: reputation={rep.score:.2f} signals={rep.signals}")

    console.print(f"[green]enriched {enriched} jobs across {len(domains)} domains[/]")


@app.command("people-e2e")
def people_e2e_command(
    profile: Annotated[
        str,
        typer.Option("--profile", help="Profile track to filter jobs by."),
    ] = "ai_ml",
    max_companies: Annotated[int | None, typer.Option("--max-companies", min=1)] = 5,
    use_llm: bool = typer.Option(
        True,
        "--use-llm/--no-llm",
        help="Use LLM-guided agent fallback when walker returns 0.",
    ),
    use_search: bool = typer.Option(
        True,
        "--search/--no-search",
        help="Use DDG search for LinkedIn/public profiles when walker returns 0.",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Do everything except persist person rows."
    ),
) -> None:
    """Run people discovery for companies with jobs. Writes to `person` table."""
    import asyncio as _asyncio

    from konnekt.stages.people_e2e import run_people_e2e

    if use_search:
        _ensure_searxng_ready(settings, dry_run=dry_run)

    result = _asyncio.run(
        run_people_e2e(
            settings,
            profile_id=profile,
            max_companies=max_companies,
            dry_run=dry_run,
            llm_client=None if use_llm else False,
            use_search=use_search,
            use_llm=use_llm,
        )
    )

    table = Table(title=f"People E2E (profile={profile})", show_header=True)
    table.add_column("company", style="cyan")
    table.add_column("domain", style="green")
    table.add_column("people", justify="right")
    table.add_column("persisted", justify="right")
    table.add_column("source")
    table.add_column("note", overflow="fold", max_width=40)

    for c in result.companies:
        table.add_row(
            c.company,
            c.real_domain,
            str(c.people_found),
            str(c.persisted),
            c.source,
            c.note or "",
        )

    console.print(table)
    console.print(
        f"[bold]Total:[/] {result.total_found} people found, "
        f"{result.total_persisted} new rows persisted across "
        f"{len(result.companies)} companies"
    )


@app.command("research")
def research_command(
    company: Annotated[str, typer.Option("--company", help="Company name to research.")],
    domain: Annotated[str, typer.Option("--domain", help="Verified company domain.")],
    role: Annotated[str, typer.Option("--role", help="Role/title to use in searches.")] = "",
    profile: Annotated[
        str, typer.Option("--profile", help="Profile track to attach to discovered people.")
    ] = "ai_ml",
    max_queries: Annotated[int, typer.Option("--max-queries", min=1)] = 8,
    max_hits: Annotated[int, typer.Option("--max-hits", min=1)] = 60,
    max_fetches: Annotated[int, typer.Option("--max-fetches", min=1)] = 16,
    max_llm_tokens: Annotated[int, typer.Option("--max-llm-tokens", min=1)] = 20_000,
    wall_clock_seconds: Annotated[int, typer.Option("--wall-clock-seconds", min=1)] = 300,
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Research and record no people/email rows."
    ),
) -> None:
    """Search, follow public clues, and persist the full research trajectory."""
    import asyncio as _asyncio

    from konnekt.sources.domains import is_synthetic_domain
    from konnekt.stages.research import ResearchBudget, research_company

    if is_synthetic_domain(domain):
        console.print(f"[red]Research refused:[/] {domain} is not a proven real domain")
        raise typer.Exit(code=2)

    _ensure_searxng_ready(settings, dry_run=dry_run)

    result = _asyncio.run(
        research_company(
            settings,
            company,
            domain,
            role=role,
            profile_id=profile,
            budget=ResearchBudget(
                max_queries=max_queries,
                max_hits=max_hits,
                max_fetches=max_fetches,
                max_llm_tokens=max_llm_tokens,
                wall_clock_seconds=wall_clock_seconds,
            ),
            dry_run=dry_run,
        )
    )
    console.print(
        f"[bold]Research run:[/] {result.run_id}\n"
        f"  company={result.company} role={role or '(any target role)'}\n"
        f"  jobs/role context is retained in the existing job table\n"
        f"  queries={result.queries_used} hits={result.hits_seen} "
        f"pages={result.pages_fetched} llm_tokens={result.llm_tokens}\n"
        f"  people={len(result.people)} emails={len(result.emails)} "
        f"stop={result.stop_reason}\n"
        "  no email was sent"
    )


@app.command("research-all")
def research_all_command(
    profile: Annotated[
        str, typer.Option("--profile", help="Profile track to attach to discovered people.")
    ] = "ai_ml",
    max_companies: Annotated[int | None, typer.Option("--max-companies", min=1)] = 10,
    max_queries: Annotated[int, typer.Option("--max-queries", min=1)] = 8,
    max_hits: Annotated[int, typer.Option("--max-hits", min=1)] = 60,
    max_fetches: Annotated[int, typer.Option("--max-fetches", min=1)] = 16,
    max_llm_tokens: Annotated[int, typer.Option("--max-llm-tokens", min=1)] = 20_000,
    wall_clock_seconds: Annotated[int, typer.Option("--wall-clock-seconds", min=1)] = 300,
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Research every real-domain company represented by discovered jobs."""
    import asyncio as _asyncio

    from konnekt.stages.research import ResearchBudget, run_research

    _ensure_searxng_ready(settings, dry_run=dry_run)

    results = _asyncio.run(
        run_research(
            settings,
            profile_id=profile,
            max_companies=max_companies,
            budget=ResearchBudget(
                max_queries=max_queries,
                max_hits=max_hits,
                max_fetches=max_fetches,
                max_llm_tokens=max_llm_tokens,
                wall_clock_seconds=wall_clock_seconds,
            ),
            dry_run=dry_run,
        )
    )
    for result in results:
        console.print(
            f"{result.company}: jobs={len(result.jobs)} people={len(result.people)} "
            f"emails={len(result.emails)} queries={result.queries_used} "
            f"stop={result.stop_reason} run={result.run_id}"
        )
    console.print(f"[bold]Completed:[/] {len(results)} company research runs; no email was sent")


@app.command("email-e2e")
def email_e2e_command(
    profile: Annotated[
        str,
        typer.Option("--profile", help="Profile track to filter persons by."),
    ] = "ai_ml",
    max_companies: Annotated[int | None, typer.Option("--max-companies", min=1)] = 3,
    max_people_per_company: Annotated[int, typer.Option("--max-people-per-company", min=1)] = 10,
    smtp: bool = typer.Option(
        True,
        "--smtp/--no-smtp",
        help="Enable SMTP verification. --no-smtp produces pattern-only candidates.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Do everything except persist to DB."),
) -> None:
    """Run email discovery for persons with real domains. Writes to email_candidate."""
    import asyncio as _asyncio

    from konnekt.stages.email_e2e import run_email_e2e

    result = _asyncio.run(
        run_email_e2e(
            settings,
            profile_id=profile,
            max_companies=max_companies,
            max_people_per_company=max_people_per_company,
            smtp_enabled=smtp,
            dry_run=dry_run,
        )
    )

    table = Table(title=f"Email E2E (profile={profile})", show_header=True)
    table.add_column("company", style="cyan")
    table.add_column("person")
    table.add_column("best email", style="green")
    table.add_column("gen", justify="right")
    table.add_column("send", justify="right")
    table.add_column("sendable", justify="right")
    table.add_column("conf", justify="right")
    table.add_column("note", overflow="fold", max_width=30)

    for pe in result.people:
        table.add_row(
            pe.company,
            pe.name,
            pe.best_email or "-",
            str(pe.candidates_generated),
            str(pe.candidates_verified_send),
            str(pe.candidates_sendable),
            f"{pe.best_confidence:.2f}" if pe.best_email else "-",
            pe.note or "",
        )

    console.print(table)
    console.print(
        f"[bold]Total:[/] {result.total_candidates} candidates, "
        f"{result.total_sendable} sendable, "
        f"{result.total_persisted} new rows persisted across "
        f"{len(result.people)} people"
    )


@app.command("draft-e2e")
def draft_e2e_command(
    profile: Annotated[
        str, typer.Option("--profile", help="Profile track to filter persons by.")
    ] = "ai_ml",
    max_people: Annotated[int, typer.Option("--max-people", min=1)] = 10,
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Template draft (no LLM call); useful for offline tests.",
    ),
    require_verified: bool = typer.Option(
        False,
        "--require-verified",
        help="Only draft contacts with verified ('send') email addresses.",
    ),
) -> None:
    """Draft personalized outreach for discovered contacts."""
    import asyncio as _asyncio

    from konnekt.stages.draft_e2e import run_draft_e2e

    result = _asyncio.run(
        run_draft_e2e(
            settings,
            profile_id=profile,
            max_people=max_people,
            dry_run=dry_run,
            include_unverified=not require_verified,
        )
    )

    table = Table(title=f"Draft E2E (profile={profile})", show_header=True)
    table.add_column("company", style="cyan")
    table.add_column("person")
    table.add_column("email", style="green")
    table.add_column("subject", overflow="fold", max_width=40)
    table.add_column("chars", justify="right")
    table.add_column("evid", justify="right")
    table.add_column("bad", justify="right")
    table.add_column("note", overflow="fold", max_width=25)

    for pe in result.people:
        table.add_row(
            pe.company,
            pe.name,
            pe.email or "-",
            pe.subject or "-",
            str(pe.body_chars),
            str(pe.evidence_used),
            str(len(pe.hallucinated)),
            pe.note or "",
        )

    console.print(table)
    console.print(
        f"[bold]Total:[/] {result.total_drafted} drafts, "
        f"{result.total_persisted} persisted to draft table + data/output/drafts/"
    )


@app.command("e2e")
def e2e_command(
    profile: Annotated[str, typer.Option("--profile", help="Profile track.")] = "ai_ml",
    board: Annotated[
        str | None,
        typer.Option("--board", help="Optional board for discovery (wellfound)."),
    ] = None,
    max_companies: Annotated[int, typer.Option("--max-companies", min=1)] = 3,
    max_people: Annotated[int, typer.Option("--max-people", min=1)] = 5,
    max_drafts: Annotated[int, typer.Option("--max-drafts", min=1)] = 5,
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Run offline (no network/LLM), skip persistence."
    ),
    require_verified: bool = typer.Option(
        False,
        "--require-verified",
        help="Only draft contacts with verified ('send') email addresses.",
    ),
) -> None:
    """Run the full pipeline: discover -> intel -> people -> email -> draft -> review CSV."""
    import asyncio as _asyncio

    from konnekt.stages.e2e import run_full_e2e

    _ensure_searxng_ready(settings, dry_run=dry_run)

    result = _asyncio.run(
        run_full_e2e(
            settings,
            profile_id=profile,
            board=board,
            max_companies=max_companies,
            max_people=max_people,
            max_drafts=max_drafts,
            dry_run=dry_run,
            include_unverified=not require_verified,
        )
    )

    table = Table(title=f"E2E pipeline (profile={profile})", show_header=True)
    table.add_column("stage", style="cyan")
    table.add_column("ok", justify="center")
    table.add_column("detail", overflow="fold", max_width=60)

    for s in result.stages:
        table.add_row(
            s.name,
            "[green]yes[/]" if s.ok else "[red]no[/]",
            s.detail,
        )

    console.print(table)

    if result.review_csv:
        console.print(f"[bold]Review CSV:[/] {result.review_csv}")
    if not result.ok:
        raise typer.Exit(code=1)


@app.command("classify-pending")
def classify_pending_command(
    profile: Annotated[str, typer.Option("--profile")] = "ai_ml",
    max_jobs: Annotated[int, typer.Option("--max", min=1)] = 200,
    batch_size: Annotated[int, typer.Option("--batch", min=1, max=20)] = 5,
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """LLM-classify pending jobs (seniority=unknown AND not yet classified).

    Batches multiple jobs per LLM call to stay under free-tier limits.
    Idempotent: re-runs skip already-classified jobs via llm_classified_at.
    """
    import asyncio as _asyncio

    from konnekt.stages.job_intel_llm import enrich_jobs_with_llm

    if dry_run:
        # Show how many are pending
        conn = connect(settings.db_path)
        try:
            init_schema(conn)
            pending = conn.execute(
                "SELECT COUNT(*) FROM job WHERE profile_id=? "
                "AND seniority='unknown' AND llm_classified_at IS NULL",
                (profile,),
            ).fetchone()[0]
        finally:
            conn.close()
        console.print(f"[bold]Pending:[/] {pending} jobs need LLM classification")
        console.print(
            f"[bold]Would use:[/] ~{(pending + batch_size - 1) // batch_size} "
            f"LLM calls (batch={batch_size})"
        )
        return

    console.print(f"[cyan]Classifying up to {max_jobs} jobs (batch={batch_size})[/]")
    stats = _asyncio.run(
        enrich_jobs_with_llm(
            settings,
            profile_id=profile,
            max_jobs=max_jobs,
            batch_size=batch_size,
        )
    )
    console.print(
        f"[bold]Done:[/] {stats['classified']} classified, "
        f"{stats['errors']} errors, {stats['batches']} LLM calls"
    )


@app.command("e2e-shortlist")
def e2e_shortlist_command(
    profile: Annotated[str, typer.Option("--profile")] = "ai_ml",
    levels: Annotated[str, typer.Option("--levels", help="Comma-separated")] = "intern,entry,mid",
    min_match: Annotated[float, typer.Option("--min-match", min=0.0, max=1.0)] = 0.4,
    india_only: bool = typer.Option(True, "--india-only/--all-locations"),
    max_companies: Annotated[int, typer.Option("--max-companies", min=1)] = 10,
    max_people_per_company: Annotated[int, typer.Option("--max-people-per-company")] = 5,
    require_verified: bool = typer.Option(
        False,
        "--require-verified",
        help="Only draft contacts with verified ('send') email addresses.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Chain: filter jobs by LLM classification â†’ people â†’ email â†’ draft.

    Reads ONLY classified jobs (level + india + match). For each qualifying
    company, runs the people/email/draft pipeline in order.
    """
    import asyncio as _asyncio

    from konnekt.stages.draft_e2e import run_draft_e2e
    from konnekt.stages.email_e2e import run_email_e2e
    from konnekt.stages.people_e2e import run_people_e2e

    level_list = [x.strip() for x in levels.split(",") if x.strip()]
    placeholders = ",".join("?" * len(level_list))

    conn = connect(settings.db_path)
    try:
        init_schema(conn)
        where_india = " AND j.india_eligible = 1 " if india_only else ""
        query = (
            f"SELECT DISTINCT c.id, c.name, c.domain "
            f"FROM job j JOIN company c ON c.id=j.company_id "
            f"WHERE j.profile_id=? "
            f"AND j.seniority IN ({placeholders}) "
            f"AND j.resume_match_score >= ? "
            f"{where_india}"
            f"AND c.domain NOT LIKE '%.wellfound' "
            f"ORDER BY c.name LIMIT ?"
        )
        params = [profile] + level_list + [min_match] + [max_companies]
        companies = conn.execute(query, params).fetchall()

        # Stats
        total_matching = conn.execute(
            f"SELECT COUNT(*) FROM job j WHERE j.profile_id=? "
            f"AND j.seniority IN ({placeholders}) "
            f"AND j.resume_match_score >= ?" + (" AND j.india_eligible=1 " if india_only else ""),
            [profile] + level_list + [min_match],
        ).fetchone()[0]
    finally:
        conn.close()

    console.print(
        f"[cyan]Shortlist:[/] {len(companies)} companies with "
        f"{total_matching} matching jobs (levelâˆˆ{level_list}, "
        f"matchâ‰¥{min_match}{' , India-only' if india_only else ''})"
    )
    for c in companies:
        console.print(f"  - {c['name']} ({c['domain']})")

    if dry_run:
        console.print("[yellow]dry-run: stopping before people/email/draft[/]")
        return

    if not companies:
        console.print("[yellow]no companies passed filter â€” nothing to do[/]")
        return

    # Stage A: people
    console.print("\n[cyan]Stage A: people discovery[/]")
    p_res = _asyncio.run(
        run_people_e2e(
            settings,
            profile_id=profile,
            max_companies=max_companies,
            dry_run=False,
        )
    )
    console.print(f"  {p_res.total_found} found, {p_res.total_persisted} new")

    # Stage B: email
    console.print("\n[cyan]Stage B: email discovery[/]")
    e_res = _asyncio.run(
        run_email_e2e(
            settings,
            profile_id=profile,
            max_companies=max_companies,
            max_people_per_company=max_people_per_company,
            smtp_enabled=True,
            dry_run=False,
        )
    )
    console.print(f"  {e_res.total_candidates} candidates, {e_res.total_sendable} sendable")

    # Stage C: drafts
    console.print("\n[cyan]Stage C: draft generation[/]")
    d_res = _asyncio.run(
        run_draft_e2e(
            settings,
            profile_id=profile,
            max_people=max_companies * max_people_per_company,
            dry_run=False,
            include_unverified=not require_verified,
        )
    )
    console.print(f"  {d_res.total_drafted} drafted, {d_res.total_persisted} persisted")

    # Stage D: review
    console.print("\n[cyan]Stage D: review CSV[/]")
    from konnekt.stages.e2e import _make_review_csv

    path, n = _make_review_csv(settings, profile)
    console.print(f"  {n} rows -> {path}")


@app.command("people")
def people(
    company: str = typer.Option(..., "--company"),
    domain: str = typer.Option(..., "--domain"),
    max_people: Annotated[int, typer.Option("--max", min=1, max=50)] = 5,
    replay: Annotated[Path | None, typer.Option("--replay", exists=True, file_okay=False)] = None,
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Find candidate names from search snippets; result URLs are never fetched."""
    query = person_query(company, domain, settings)
    if dry_run:
        host = (
            "replay fixture"
            if replay
            else settings.searxng_base_url or "no live provider configured"
        )
        console.print(f"Would search {host} for: {query}; no request made")
        return
    provider: SearchProvider
    active_settings = _replay_settings(settings) if replay is not None else settings
    if replay is not None:
        provider = ReplaySearchProvider(replay)
    else:
        companies_path = settings.input_dir / "companies.csv"
        profile_path = settings.data_dir / "profile.json"
        if not companies_path.is_file() or not profile_path.is_file():
            console.print(
                "[red]Live people search refused:[/] provide data/input/companies.csv "
                "and ingest a resume first."
            )
            raise typer.Exit(code=2)
        _ensure_searxng_ready(settings, dry_run=dry_run)
        fetcher = Fetcher(settings)
        provider = (
            SearxngProvider(settings.searxng_base_url, fetcher=fetcher)
            if settings.searxng_base_url
            else DuckDuckGoProvider(fetcher=fetcher)
        )
    hits = asyncio.run(provider.search(query))
    candidates = dedupe_people(
        [candidate for hit in hits if (candidate := parse_person_snippet(hit, company))]
    )[:max_people]
    _persist_people(candidates, company, domain, active_settings)
    table = Table("Name", "Title", "Company", "Source URL")
    for candidate in candidates:
        table.add_row(candidate.name, candidate.title, candidate.company, candidate.url)
    console.print(table)
    console.print(f"People candidates: {len(candidates)}")


def _persist_people(candidates, company: str, domain: str, active_settings) -> None:
    if not candidates:
        return
    now = datetime.now(UTC).isoformat()
    conn = connect(active_settings.db_path)
    try:
        init_schema(conn)
        company_row = conn.execute(
            "SELECT id FROM company WHERE lower(domain)=lower(?)", (domain,)
        ).fetchone()
        if company_row:
            company_id = int(company_row["id"])
        else:
            cursor = conn.execute(
                "INSERT INTO company(name,domain,source,created_at) VALUES(?,?,?,?)",
                (company, domain.lower(), "people_search", now),
            )
            if cursor.lastrowid is None:
                raise RuntimeError("company insert did not return an id")
            company_id = cursor.lastrowid
        for candidate in candidates:
            parts = candidate.name.strip().split()
            if len(parts) < 2:
                continue
            first, last = parts[0], " ".join(parts[1:])
            person = conn.execute(
                "SELECT id FROM person WHERE company_id=? AND lower(first_name)=lower(?) "
                "AND lower(last_name)=lower(?) ORDER BY id LIMIT 1",
                (company_id, first, last),
            ).fetchone()
            if person:
                person_id = int(person["id"])
                conn.execute(
                    "UPDATE person SET title=?,updated_at=? WHERE id=?",
                    (candidate.title, now, person_id),
                )
            else:
                cursor = conn.execute(
                    "INSERT INTO person(company_id,first_name,last_name,title,status,"
                    "created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (company_id, first, last, candidate.title, "new", now, now),
                )
                if cursor.lastrowid is None:
                    raise RuntimeError("person insert did not return an id")
                person_id = cursor.lastrowid
            if candidate.snippet:
                conn.execute(
                    "INSERT INTO evidence(person_id,company_id,kind,value,professional,created_at) "
                    "SELECT ?,?,?,?,1,? WHERE NOT EXISTS (SELECT 1 FROM evidence WHERE "
                    "person_id=? AND kind='search_snippet' AND value=?)",
                    (
                        person_id,
                        company_id,
                        "search_snippet",
                        candidate.snippet,
                        now,
                        person_id,
                        candidate.snippet,
                    ),
                )
        conn.commit()
    finally:
        conn.close()


def _terminal_safe_text(value: str, encoding: str | None = None) -> str:
    """Replace characters the active Windows terminal encoding cannot display."""
    terminal_encoding = encoding or getattr(sys.stdout, "encoding", None) or "utf-8"
    return value.encode(terminal_encoding, errors="replace").decode(
        terminal_encoding, errors="replace"
    )


@app.command("llm-ping")
def llm_ping(dry_run: bool = typer.Option(False, "--dry-run")) -> None:
    """Check an explicitly configured OpenAI-compatible LLM endpoint."""
    if dry_run:
        console.print(f"Would ping model {settings.llm_model or '(unset)'}; no LLM request made")
        return
    try:
        result = asyncio.run(
            chat_json(
                "Return a JSON object with a boolean ok value.",
                'Reply with the JSON {"ok": true}',
                PingResponse,
                settings=settings,
                prompt_version=PROMPT_VERSION,
            )
        )
    except LLMNotConfigured:
        console.print("LLM not configured")
        return
    except LLMOutputError as exc:
        console.print(f"LLM ping failed: {exc}")
        raise typer.Exit(code=1) from exc
    console.print("LLM configured and responding" if result.ok else "LLM returned ok=false")


@app.command()
def verify(
    csv_path: Path,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    """Verify candidate addresses from a CSV without sending email."""
    if dry_run:
        with csv_path.open("r", encoding="utf-8-sig", newline="") as source:
            count = sum(1 for _ in csv.DictReader(source))
        console.print(f"Would check {count} candidate addresses; no SMTP requests made")
        return
    _require_smtp_mail_from()
    asyncio.run(_verify_csv(csv_path))


def _require_smtp_mail_from() -> None:
    if settings.smtp_verify_mode != "domain":
        return
    problem = smtp_mail_from_problem(settings.smtp_mail_from)
    if problem:
        console.print(f"[red]SMTP checks refused:[/] {problem}")
        raise typer.Exit(code=2)


@app.command("walk")
def walk_command(
    company_domain: str = typer.Option(..., "--company-domain"),
    first: str = typer.Option(..., "--first"),
    last: str = typer.Option(..., "--last"),
    title: str = typer.Option("", "--title"),
    replay: Annotated[Path | None, typer.Option("--replay", exists=True, file_okay=False)] = None,
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Run a bounded person walk; --replay serves fixture pages without network access."""
    contact = Contact(
        first_name=first,
        last_name=last,
        domain=company_domain,
        company=company_domain,
        title=title or None,
        source="walk",
    )
    if replay is not None:
        replay_fetcher = ReplayFetcher(replay)

        async def offline_llm(**kwargs):
            raise LLMNotConfigured("Replay mode uses deterministic link ranking")

        async def offline_verify(candidates):
            return candidates

        fetch_operation: WalkFetchFn = replay_fetcher
        llm_fn = offline_llm
        verify_fn = offline_verify
        starts = replay_fetcher.seeds or seed_urls(company_domain)
    else:
        if dry_run:
            console.print(
                f"Would walk {company_domain} from {', '.join(seed_urls(company_domain))}; "
                "no requests made"
            )
            return
        _require_operator_inputs()
        fetcher = Fetcher(settings)

        async def live_llm(**kwargs):
            from konnekt.llm.prompts import build_user_message
            from konnekt.llm.schemas import PageExtraction

            return await chat_json(
                SYSTEM_PROMPT,
                build_user_message(
                    person_name=contact.full_name,
                    company=contact.company or company_domain,
                    role=contact.title or "",
                    page_text=kwargs["page_text"],
                    candidate_links=kwargs["candidate_links"],
                ),
                PageExtraction,
                settings=settings,
                prompt_version=PROMPT_VERSION,
            )

        async def live_fetch(url: str):
            return await fetcher.fetch(url)

        fetch_operation = live_fetch

        llm_fn = live_llm

        async def verify_fn(candidates: list[EmailCandidate]):
            return await verify_candidates(contact, candidates, settings)

        starts = seed_urls(company_domain)
    try:
        result = asyncio.run(
            walk_person(
                person_id=0,
                contact=contact,
                fetch_fn=fetch_operation,
                llm_fn=llm_fn,
                verify_fn=verify_fn,
                budget=WalkBudget(
                    settings.walk_max_fetches,
                    settings.walk_max_depth,
                    settings.walk_stale_hops,
                    settings.walk_wall_clock_seconds,
                ),
                seed_urls_override=starts,
                denylist_hosts=load_denylist(settings.denylist_hosts_path),
                persist_fn=functools.partial(
                    _persist_walk_result,
                    active_settings=_replay_settings(settings) if replay is not None else settings,
                ),
                min_confidence_to_emit=settings.min_confidence_to_emit,
                established_pattern=(
                    None if replay is not None else _established_pattern(company_domain)
                ),
            )
        )
    except LLMNotConfigured:
        console.print("LLM not configured; heuristic walk unavailable for this page")
        raise typer.Exit(code=1) from None
    console.print(
        f"Walk {result.status}: stop={result.stop_reason}, "
        f"pages={len(result.pages_visited)}, candidates={len(result.candidates)}"
    )
    for candidate in result.candidates:
        console.print(
            f"  {candidate.email} tier={candidate.evidence_tier} "
            f"verdict={candidate.verification_verdict.value} confidence={candidate.confidence:.2f}"
        )


def _replay_settings(active_settings):
    """Return settings bound to the replay-only database."""
    return active_settings.model_copy(update={"db_path": active_settings.cache_dir / "replay.db"})


def _persist_walk_result(result: WalkResult, active_settings=None) -> None:
    """Upsert the person state and persist candidate/evidence provenance locally."""
    active_settings = active_settings or settings
    now = datetime.now(UTC).isoformat()
    conn = connect(active_settings.db_path)
    try:
        init_schema(conn)
        candidate = result.candidates[0] if result.candidates else None
        contact = result.contact or (candidate.contact if candidate else None)
        if contact is None:
            return
        company = conn.execute(
            "SELECT id FROM company WHERE domain=?", (contact.domain.lower(),)
        ).fetchone()
        if company:
            company_id = int(company["id"])
        else:
            cursor = conn.execute(
                "INSERT INTO company(name,domain,source,created_at) VALUES(?,?,?,?)",
                (contact.company or contact.domain, contact.domain.lower(), "walk", now),
            )
            if cursor.lastrowid is None:
                raise RuntimeError("company insert did not return an id")
            company_id = cursor.lastrowid
        person = conn.execute(
            "SELECT id FROM person WHERE company_id=? AND first_name=? AND last_name=? "
            "ORDER BY id LIMIT 1",
            (company_id, contact.first_name, contact.last_name),
        ).fetchone()
        if person:
            person_id = int(person["id"])
            conn.execute(
                "UPDATE person SET title=?,status=?,stop_reason=?,updated_at=? WHERE id=?",
                (contact.title, result.status, result.stop_reason, now, person_id),
            )
        else:
            cursor = conn.execute(
                """INSERT INTO person(company_id,first_name,last_name,title,status,stop_reason,
                   created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)""",
                (
                    company_id,
                    contact.first_name,
                    contact.last_name,
                    contact.title,
                    result.status,
                    result.stop_reason,
                    now,
                    now,
                ),
            )
            if cursor.lastrowid is None:
                raise RuntimeError("person insert did not return an id")
            person_id = cursor.lastrowid
        result.person_id = person_id
        conn.execute(
            "INSERT INTO run_log(ts,stage,level,message) VALUES(?,?,?,?)",
            (
                now,
                "enrich",
                "info",
                f"person_id={person_id} status={result.status} stop={result.stop_reason} "
                f"fetches={len(result.pages_visited)}",
            ),
        )
        for kind, value, professional in result.evidence:
            conn.execute(
                """INSERT INTO evidence(person_id,company_id,kind,value,professional,created_at)
                   VALUES(?,?,?,?,?,?)""",
                (person_id, company_id, kind, value, int(professional), now),
            )
        for item in result.candidates:
            if item.evidence_tier == "A":
                record_pattern_sample(conn, contact, item)
            conn.execute(
                """INSERT INTO email_candidate(person_id,email,pattern,source,evidence_tier,
                   found_on_web,catch_all_domain,verification_method,verification_verdict,
                   confidence,notes,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(person_id,email) DO UPDATE SET pattern=excluded.pattern,
                   source=excluded.source,evidence_tier=excluded.evidence_tier,
                   found_on_web=excluded.found_on_web,catch_all_domain=excluded.catch_all_domain,
                   verification_method=excluded.verification_method,
                   verification_verdict=excluded.verification_verdict,
                   confidence=excluded.confidence,notes=excluded.notes,created_at=excluded.created_at""",
                (
                    person_id,
                    item.email,
                    item.pattern,
                    item.source,
                    item.evidence_tier,
                    int(item.found_on_web),
                    int(item.catch_all_domain is True),
                    item.verification_method.value,
                    item.verification_verdict.value,
                    item.confidence,
                    item.notes,
                    now,
                ),
            )
        conn.commit()
    finally:
        conn.close()


@app.command("enrich")
def enrich(
    csv_path: Path,
    force: bool = typer.Option(False, "--force"),
    max_people: Annotated[int | None, typer.Option("--max-people", min=1)] = None,
    replay: Annotated[Path | None, typer.Option("--replay", exists=True, file_okay=False)] = None,
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Enrich contacts; replay mode is fully offline and bypasses SMTP/LLM."""
    contacts = _read_contacts(csv_path)
    if max_people is not None:
        contacts = contacts[:max_people]
    if dry_run:
        console.print(f"Would process {len(contacts)} contacts; no requests made")
        return
    active_settings = _replay_settings(settings) if replay is not None else settings
    if replay is None:
        _require_smtp_mail_from()
        _require_operator_inputs()
    from konnekt.pipeline import run_enrichment

    if replay is not None:
        replay_fetcher = ReplayFetcher(replay)
        fetch_operation: WalkFetchFn = replay_fetcher

        async def offline_llm(**kwargs):
            raise LLMNotConfigured("Replay mode uses deterministic extraction")

        async def offline_verify(candidates):
            return candidates

        llm_fn, verify_fn = offline_llm, offline_verify
    else:
        fetcher = Fetcher(settings)

        async def live_fetch(url: str):
            return await fetcher.fetch(url)

        async def live_llm(**kwargs):
            from konnekt.llm.prompts import build_user_message
            from konnekt.llm.schemas import PageExtraction

            return await chat_json(
                SYSTEM_PROMPT,
                build_user_message(
                    person_name=kwargs["contact"].full_name,
                    company=kwargs["contact"].company or kwargs["contact"].domain,
                    role=kwargs["contact"].title or "",
                    page_text=kwargs["page_text"],
                    candidate_links=kwargs["candidate_links"],
                ),
                PageExtraction,
                settings=settings,
                prompt_version=PROMPT_VERSION,
            )

        async def live_verify(candidates):
            if not candidates:
                return candidates
            return await verify_candidates(candidates[0].contact, candidates, settings)

        fetch_operation, llm_fn, verify_fn = live_fetch, live_llm, live_verify

    results = asyncio.run(
        run_enrichment(
            contacts,
            settings=active_settings,
            fetch_fn=fetch_operation,
            llm_fn=llm_fn,
            verify_fn=verify_fn,
            persist_fn=functools.partial(_persist_walk_result, active_settings=active_settings),
            force=force,
        )
    )
    _write_enrichment_outputs(results, active_settings)
    console.print(f"Processed {len(results)} contacts; outputs written to {settings.output_dir}")


@app.command("run-daily")
def run_daily(
    dry_run: bool = typer.Option(False, "--dry-run"),
    seed: bool = typer.Option(False, "--seed"),
) -> None:
    """Run the capped discover, people, enrich, and report stages with a resumable lock."""
    companies_path = settings.input_dir / "companies.csv"
    profile_path = settings.data_dir / "profile.json"
    seed_planned = _seed_companies_if_needed(companies_path, enabled=seed, dry_run=dry_run)
    if dry_run and seed_planned:
        console.print("run-daily plan after seed-companies (no network requests):")
        console.print("  discover seeded companies")
        console.print("  people: up to 3 per company within host budgets")
        console.print(
            f"  enrich: at most {min(20, _outreach_cap())} people with configured walk budgets"
        )
        console.print("  report")
        return
    if not companies_path.is_file() or not profile_path.is_file():
        console.print("run-daily requires data/input/companies.csv and data/profile.json")
        raise typer.Exit(code=2)
    companies = read_companies(companies_path)
    if dry_run:
        console.print("run-daily plan (no network requests):")
        for instruction in plan_discovery(companies, settings):
            console.print(f"  {instruction}")
        console.print("  people: up to 3 per company within host budgets")
        console.print(
            f"  enrich: at most {min(20, _outreach_cap())} people with configured walk budgets"
        )
        console.print("  report")
        return

    lock_path = settings.cache_dir / "run-daily.lock"
    try:
        descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        console.print("run-daily is already running (lock file exists)")
        raise typer.Exit(code=2) from None
    os.write(descriptor, f"pid={os.getpid()}\n".encode("ascii"))
    os.close(descriptor)
    state_path = settings.cache_dir / "run-daily-state.json"
    today_key = datetime.now(UTC).date().isoformat()
    try:
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        if state.get("date") != today_key:
            state = {"date": today_key, "completed": []}
        completed = set(state.get("completed", []))

        def finish_stage(name: str) -> None:
            completed.add(name)
            temporary = state_path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps({"date": today_key, "completed": sorted(completed)}),
                encoding="utf-8",
            )
            temporary.replace(state_path)

        try:
            if "discover" not in completed:
                discover(companies_path, dry_run=False, include_hn=True, limit=None)
                finish_stage("discover")
            if "people" not in completed:
                for company_row in companies:
                    people(
                        company_row.name,
                        company_row.domain,
                        max_people=3,
                        replay=None,
                        dry_run=False,
                    )
                finish_stage("people")
            if "enrich" not in completed:
                contacts_path = _daily_contacts_csv(settings, companies)
                if contacts_path is not None:
                    enrich(
                        contacts_path,
                        force=False,
                        max_people=min(20, _outreach_cap()),
                        replay=None,
                        dry_run=False,
                    )
                finish_stage("enrich")
            if "report" not in completed:
                report(since=30)
                finish_stage("report")
        except Exception as exc:
            from konnekt.web.errors import FetchError

            if isinstance(exc, FetchError):
                console.print(f"run-daily stopped on policy/fetch failure: {type(exc).__name__}")
            else:
                console.print(
                    f"run-daily stage failed: {type(exc).__name__}; completed stages are saved"
                )
            raise typer.Exit(code=1) from None
    finally:
        lock_path.unlink(missing_ok=True)


def _seed_companies_if_needed(companies_path: Path, *, enabled: bool, dry_run: bool) -> bool:
    has_companies = companies_path.is_file() and bool(read_companies(companies_path))
    if has_companies or not enabled:
        return False
    console.print("companies.csv is missing or empty; running seed-companies first")
    accepted, stats = seed_sync(target=25, dry_run=dry_run)
    if dry_run:
        return True
    if len(accepted) < 8:
        console.print("STOP: seed-companies accepted fewer than 8 companies")
        for source, item in stats.items():
            console.print(
                f"  {source}: pages={item.pages}, companies={item.companies}, "
                f"blocks={item.blocks}, robots_refusals={item.robots_refusals}"
            )
        raise typer.Exit(code=2)
    console.print(f"seed-companies accepted {len(accepted)} companies")
    return True


def _outreach_cap() -> int:
    conn = connect(settings.db_path)
    try:
        init_schema(conn)
        return daily_cap(conn)
    finally:
        conn.close()


def _daily_contacts_csv(active_settings, companies) -> Path | None:
    domains = [item.domain.lower() for item in companies]
    if not domains:
        return None
    placeholders = ",".join("?" for _ in domains)
    conn = connect(active_settings.db_path)
    try:
        init_schema(conn)
        rows = conn.execute(
            f"SELECT p.first_name,p.last_name,p.title,c.name,c.domain FROM person p "
            f"JOIN company c ON c.id=p.company_id WHERE lower(c.domain) IN ({placeholders}) "
            "AND p.first_name IS NOT NULL AND p.last_name IS NOT NULL ORDER BY p.id",
            domains,
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        return None
    path = active_settings.cache_dir / "run-daily-contacts.csv"
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(
            output, fieldnames=["first_name", "last_name", "domain", "company", "title"]
        )
        writer.writeheader()
        writer.writerows(
            {
                "first_name": row["first_name"],
                "last_name": row["last_name"],
                "domain": row["domain"],
                "company": row["name"],
                "title": row["title"] or "",
            }
            for row in rows
        )
    return path


def _read_contacts(csv_path: Path) -> list[Contact]:
    contacts = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as source:
        for row in csv.DictReader(source):
            contacts.append(
                Contact(
                    first_name=row["first_name"],
                    last_name=row["last_name"],
                    domain=row["domain"],
                    company=row.get("company") or None,
                    title=row.get("title") or None,
                    source="csv",
                )
            )
    return contacts


def _require_operator_inputs() -> None:
    if (
        not (settings.input_dir / "companies.csv").is_file()
        or not (settings.data_dir / "profile.json").is_file()
    ):
        console.print(
            "[red]Live discovery refused:[/] provide data/input/companies.csv and "
            "ingest a resume first."
        )
        raise typer.Exit(code=2)


def _write_enrichment_outputs(results, active_settings) -> None:
    draft_checks = _write_drafts(results, active_settings)
    active_settings.output_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    enriched_path = active_settings.output_dir / f"enriched_{timestamp}.csv"
    fields = [
        "first_name",
        "last_name",
        "company",
        "domain",
        "best_email",
        "evidence_tier",
        "confidence",
        "verdict",
        "catch_all",
        "sources",
        "stop_reason",
        "fetches_used",
        "provenance",
    ]
    with enriched_path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        for result in results:
            best = result.best_email
            writer.writerow(
                {
                    "first_name": result.contact.first_name,
                    "last_name": result.contact.last_name,
                    "company": result.contact.company or "",
                    "domain": result.contact.domain,
                    "best_email": best.email if best else "",
                    "evidence_tier": best.evidence_tier if best else "",
                    "confidence": f"{best.confidence:.2f}" if best else "",
                    "verdict": best.verification_verdict.value if best else "unknown",
                    "catch_all": best.catch_all_domain if best else "",
                    "sources": ";".join(sorted({c.source for c in result.all_candidates})),
                    "stop_reason": result.stop_reason or "",
                    "fetches_used": result.fetches_used,
                    "provenance": ";".join(result.provenance),
                }
            )
    review_path = active_settings.output_dir / "review.csv"
    review_fields = [
        "email",
        "company",
        "first_name",
        "last_name",
        "evidence_tier",
        "confidence",
        "provenance",
        "approved",
        "draft_quality",
        "draft_issues",
    ]
    with review_path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=review_fields)
        writer.writeheader()
        for result in results:
            for candidate in result.all_candidates:
                if is_sendable(candidate, active_settings) and not _candidate_blocked(
                    candidate, result.contact, active_settings
                ):
                    issues = draft_checks.get(candidate.email, ["NEEDS_MANUAL_PERSONALIZATION"])
                    writer.writerow(
                        {
                            "email": candidate.email,
                            "company": result.contact.company or result.contact.domain,
                            "first_name": result.contact.first_name,
                            "last_name": result.contact.last_name,
                            "evidence_tier": candidate.evidence_tier,
                            "confidence": f"{candidate.confidence:.2f}",
                            "provenance": ";".join(result.provenance),
                            "approved": "",
                            "draft_quality": "pass" if not issues else "fail",
                            "draft_issues": "; ".join(issues),
                        }
                    )
    _write_drafts(results, active_settings)
    console.print(f"Enriched CSV: {enriched_path}")
    console.print(f"Review CSV: {review_path}")


def _write_drafts(results, active_settings) -> dict[str, list[str]]:
    drafts_dir = active_settings.output_dir / "drafts"
    drafts_dir.mkdir(parents=True, exist_ok=True)
    checks: dict[str, list[str]] = {}
    for result in results:
        for candidate in result.all_candidates:
            if not is_sendable(candidate, active_settings) or _candidate_blocked(
                candidate, result.contact, active_settings
            ):
                continue
            safe_company = "".join(
                ch.lower() if ch.isalnum() else "_"
                for ch in (result.contact.company or result.contact.domain)
            )
            safe_last = "".join(
                ch.lower() if ch.isalnum() else "_" for ch in result.contact.last_name
            )
            path = drafts_dir / f"{safe_company}__{safe_last}.md"
            evidence = _draft_evidence(result.contact, active_settings, result.provenance)
            draft = _compose_draft(result.contact, candidate.email, evidence)
            path.write_text(draft, encoding="utf-8")
            checks[candidate.email] = quality_issues(draft)
    return checks


def _candidate_blocked(candidate: EmailCandidate, contact: Contact, active_settings) -> bool:
    conn = connect(active_settings.db_path)
    try:
        init_schema(conn)
        return is_suppressed_or_contacted(
            conn,
            candidate.email,
            first_name=contact.first_name,
            last_name=contact.last_name,
            domain=contact.domain,
        )
    finally:
        conn.close()


def _draft_evidence(contact: Contact, active_settings, provenance: list[str]):
    conn = connect(active_settings.db_path)
    try:
        init_schema(conn)
        row = conn.execute(
            "SELECT e.kind,e.value,pg.url FROM evidence e "
            "JOIN person p ON p.id=e.person_id JOIN company c ON c.id=p.company_id "
            "LEFT JOIN page pg ON pg.id=e.page_id WHERE e.professional=1 "
            "AND lower(p.first_name)=lower(?) AND lower(p.last_name)=lower(?) "
            "AND lower(c.domain)=lower(?) ORDER BY e.created_at DESC LIMIT 1",
            (contact.first_name, contact.last_name, contact.domain),
        ).fetchone()
        if row is None:
            return None
        url = row["url"]
        if not url and len(provenance) == 1:
            url = provenance[0]
        return (str(row["kind"]), str(row["value"]), str(url)) if url else None
    finally:
        conn.close()


def _compose_draft(contact: Contact, email: str, evidence) -> str:
    if not evidence:
        return "NEEDS_MANUAL_PERSONALIZATION\n"
    kind, value, url = evidence
    if not url.startswith(("https://", "http://")):
        return "NEEDS_MANUAL_PERSONALIZATION\n"
    company = contact.company or contact.domain
    detail = " ".join(value.split())[:220]
    return (
        f"Subject: Quick question about work at {company}\n\n"
        f"Hi {contact.first_name},\n\n"
        f'I found your professional {kind.replace("_", " ")} about "{detail}" '
        f"([source]({url})). That concrete detail helped me understand part of the work "
        f"happening at {company}.\n\n"
        "I'm exploring opportunities where I could contribute my experience and am trying "
        "to learn how early-career candidates should approach teams like yours. I'll keep "
        "this brief, and I can share a concise background summary if useful.\n\n"
        "Would you be open to a brief conversation about how early-career candidates can "
        "best approach your team?\n\n"
        'If you prefer no further messages, reply "opt out" and I won\'t follow up.\n\n'
        "Best,\nYour name\n"
    )


@app.command("drafts")
def drafts(
    dry_run: bool = typer.Option(False, "--dry-run"),
    check_only: bool = typer.Option(False, "--check"),
) -> None:
    """Write conservative draft placeholders for sendable review rows; never sends."""
    review_path = settings.output_dir / "review.csv"
    if not review_path.is_file():
        console.print("No review.csv exists yet")
        return
    with review_path.open("r", encoding="utf-8-sig", newline="") as source:
        rows = list(csv.DictReader(source))
    sendable = [row for row in rows if row.get("email")]
    if dry_run:
        console.print(f"Would write {len(sendable)} draft placeholders; no files written")
        return
    # Review rows contain no professional project evidence, so never invent personalization.
    target = settings.output_dir / "drafts"
    target.mkdir(parents=True, exist_ok=True)
    if not check_only:
        for row in sendable:
            company = "".join(ch.lower() if ch.isalnum() else "_" for ch in row["company"])
            last = "".join(ch.lower() if ch.isalnum() else "_" for ch in row["last_name"])
            path = target / f"{company}__{last}.md"
            if not path.exists():
                path.write_text("NEEDS_MANUAL_PERSONALIZATION\n", encoding="utf-8")
    issues = _refresh_review_quality(review_path, target)
    verb = "Checked" if check_only else "Wrote or checked"
    console.print(f"{verb} {len(sendable)} drafts; {issues} need manual personalization or repair")


def _refresh_review_quality(review_path: Path, drafts_dir: Path) -> int:
    if not review_path.is_file():
        return 0
    with review_path.open("r", encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        rows = list(reader)
        fields = list(reader.fieldnames or [])
    for field in ("draft_quality", "draft_issues"):
        if field not in fields:
            fields.append(field)
    failing = 0
    conn = connect(settings.db_path)
    init_schema(conn)
    retained = []
    for row in rows:
        company = "".join(ch.lower() if ch.isalnum() else "_" for ch in row["company"])
        last = "".join(ch.lower() if ch.isalnum() else "_" for ch in row["last_name"])
        if is_suppressed_or_contacted(
            conn,
            row["email"],
            first_name=row["first_name"],
            last_name=row["last_name"],
            company=row["company"],
        ):
            continue
        draft_path = drafts_dir / f"{company}__{last}.md"
        text = (
            draft_path.read_text(encoding="utf-8")
            if draft_path.exists()
            else "NEEDS_MANUAL_PERSONALIZATION\n"
        )
        issues = quality_issues(text)
        row["draft_quality"] = "pass" if not issues else "fail"
        row["draft_issues"] = "; ".join(issues)
        failing += bool(issues)
        retained.append(row)
    conn.close()
    rows = retained
    with review_path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return failing


def _refresh_existing_review() -> None:
    _refresh_review_quality(settings.output_dir / "review.csv", settings.output_dir / "drafts")


@app.command("report")
def report(since: Annotated[int, typer.Option("--since", min=1)] = 30) -> None:
    """Summarize recent pipeline, source, SMTP, budget, and LLM activity."""
    cutoff = (datetime.now(UTC) - timedelta(days=since)).isoformat()
    conn = connect(settings.db_path)
    try:
        init_schema(conn)
        attempted = conn.execute(
            "SELECT COUNT(*) AS n FROM person WHERE updated_at>=?", (cutoff,)
        ).fetchone()["n"]
        statuses = conn.execute(
            "SELECT status,COUNT(*) AS n FROM person WHERE updated_at>=? GROUP BY status",
            (cutoff,),
        ).fetchall()
        tiers = conn.execute(
            "SELECT ec.evidence_tier,COUNT(DISTINCT ec.person_id) AS n "
            "FROM email_candidate ec JOIN person p ON p.id=ec.person_id "
            "WHERE p.updated_at>=? GROUP BY ec.evidence_tier",
            (cutoff,),
        ).fetchall()
        sources = conn.execute(
            "SELECT ec.source,COUNT(DISTINCT ec.person_id) AS n FROM email_candidate ec "
            "JOIN person p ON p.id=ec.person_id WHERE p.updated_at>=? GROUP BY ec.source",
            (cutoff,),
        ).fetchall()
        verdicts = conn.execute(
            "SELECT verification_verdict,COUNT(*) AS n FROM email_candidate ec "
            "JOIN person p ON p.id=ec.person_id WHERE p.updated_at>=? "
            "GROUP BY verification_verdict",
            (cutoff,),
        ).fetchall()
        paused = conn.execute(
            "SELECT host,paused_until,pause_reason FROM domain_state "
            "WHERE paused_until IS NOT NULL AND paused_until>? ORDER BY host",
            (datetime.now(UTC).isoformat(),),
        ).fetchall()
        day = datetime.now(UTC).date().isoformat()
        usage = conn.execute("SELECT count FROM llm_usage WHERE day=?", (day,)).fetchone()
        fetch_logs = conn.execute(
            "SELECT message FROM run_log WHERE stage='enrich' AND ts>=?", (cutoff,)
        ).fetchall()
        outreach_rates = conn.execute(
            "SELECT ec.evidence_tier,ec.source,COUNT(*) AS sent,"
            "SUM(o.outcome='reply') AS replies,SUM(o.outcome='bounce') AS bounces "
            "FROM outreach o JOIN email_candidate ec ON ec.person_id=o.person_id "
            "AND lower(ec.email)=lower(o.email) WHERE o.sent_at>=? "
            "GROUP BY ec.evidence_tier,ec.source ORDER BY ec.evidence_tier,ec.source",
            (cutoff,),
        ).fetchall()
    finally:
        conn.close()
    status_counts = {row["status"]: int(row["n"]) for row in statuses}
    tier_counts = {row["evidence_tier"]: int(row["n"]) for row in tiers}
    found_fetches = []
    for row in fetch_logs:
        message = str(row["message"])
        if "status=found" in message:
            import re

            match = re.search(r"fetches=(\d+)", message)
            if match:
                found_fetches.append(int(match.group(1)))
    avg_fetches = sum(found_fetches) / len(found_fetches) if found_fetches else 0.0
    console.print(f"People attempted: {attempted}")
    console.print(
        "Found by evidence tier: "
        + ", ".join(f"{tier}={tier_counts.get(tier, 0)}" for tier in ("A", "B", "C"))
    )
    console.print(f"Not found: {status_counts.get('not_found', 0)}")
    console.print(f"Average fetches per found: {avg_fetches:.2f}")
    console.print("Per-source yield:")
    if sources:
        for row in sources:
            console.print(f"  {row['source']}: {row['n']}")
    else:
        console.print("  none")
    console.print("SMTP verdict distribution:")
    if verdicts:
        for row in verdicts:
            console.print(f"  {row['verification_verdict']}: {row['n']}")
    else:
        console.print("  none")
    console.print("Blocked/paused domains:")
    if paused:
        for row in paused:
            console.print(f"  {row['host']}: {row['pause_reason']} until {row['paused_until']}")
    else:
        console.print("  none")
    console.print(f"LLM calls used today: {int(usage['count']) if usage else 0}")
    console.print("Outreach reply/bounce rates by evidence tier and source:")
    if outreach_rates:
        for row in outreach_rates:
            sent = int(row["sent"])
            replies = int(row["replies"] or 0)
            bounces = int(row["bounces"] or 0)
            bounce_rate = bounces / sent if sent else 0.0
            console.print(
                f"  tier={row['evidence_tier']} source={row['source']}: sent={sent}, "
                f"replies={replies} ({replies / sent:.1%}), bounces={bounces} "
                f"({bounce_rate:.1%})"
            )
            if bounce_rate >= 0.03:
                console.print("  [bold red]Bounce alert: rate is at or above 3%[/]")
    else:
        console.print("  none")


@domains_app.command("unpause")
def unpause_domain(host: str) -> None:
    """Clear a host pause after the operator has reviewed the cause."""
    conn = connect(settings.db_path)
    try:
        cursor = conn.execute(
            "UPDATE domain_state SET paused_until=NULL,pause_reason=NULL WHERE host=?",
            (host.lower().rstrip("."),),
        )
        conn.commit()
    finally:
        conn.close()
    console.print(f"Unpaused {host}" if cursor.rowcount else f"No pause recorded for {host}")


@app.command("export-run-summary")
def export_run_summary_command() -> None:
    """Write aggregate run counts without names, emails, URLs, or page text."""
    path = export_run_summary(settings)
    console.print(f"Counts-only run summary written to {path}")


@app.command("purge")
def purge(
    older_than: Annotated[int, typer.Option("--older-than", min=1)] = 30,
    purge_all: bool = typer.Option(False, "--all"),
) -> None:
    """Remove expired local evidence/cache data."""
    cutoff = (datetime.now(UTC) - timedelta(days=older_than)).isoformat()
    if purge_all and typer.prompt("Type ERASE ALL KONNEKT RECORDS to continue") != (
        "ERASE ALL KONNEKT RECORDS"
    ):
        console.print("Purge cancelled")
        raise typer.Exit(code=1)
    conn = connect(settings.db_path)
    counts: dict[str, int] = {}
    try:
        init_schema(conn)
        if purge_all:
            for table in ("email_candidate", "evidence", "person", "job", "page", "company"):
                counts[table] = conn.execute(f"DELETE FROM {table}").rowcount
        else:
            counts["email_candidate"] = conn.execute(
                "DELETE FROM email_candidate WHERE person_id IN "
                "(SELECT id FROM person WHERE created_at<?)",
                (cutoff,),
            ).rowcount
            counts["evidence"] = conn.execute(
                "DELETE FROM evidence WHERE created_at<? OR person_id IN "
                "(SELECT id FROM person WHERE created_at<?)",
                (cutoff, cutoff),
            ).rowcount
            counts["person"] = conn.execute(
                "DELETE FROM person WHERE created_at<?", (cutoff,)
            ).rowcount
            counts["job"] = conn.execute("DELETE FROM job WHERE last_seen<?", (cutoff,)).rowcount
            counts["page"] = conn.execute(
                "DELETE FROM page WHERE expires_at<?", (datetime.now(UTC).isoformat(),)
            ).rowcount
            counts["company"] = conn.execute(
                "DELETE FROM company WHERE created_at<? AND NOT EXISTS "
                "(SELECT 1 FROM person WHERE person.company_id=company.id)",
                (cutoff,),
            ).rowcount
        conn.commit()
    finally:
        conn.close()
    cache_pages = settings.cache_dir / "pages"
    removed_files = 0
    if cache_pages.is_dir():
        cutoff_timestamp = datetime.now(UTC).timestamp() - older_than * 86400
        for path in cache_pages.rglob("*"):
            if path.is_file() and (purge_all or path.stat().st_mtime < cutoff_timestamp):
                path.unlink()
                removed_files += 1
    counts["cache_files"] = removed_files
    for table, count in counts.items():
        console.print(f"{table}: {count}")


def _established_pattern(domain: str) -> str | None:
    conn = connect(settings.db_path)
    try:
        init_schema(conn)
        row = conn.execute(
            "SELECT pattern FROM domain_pattern WHERE domain=? COLLATE NOCASE",
            (domain.strip().lower().rstrip("."),),
        ).fetchone()
        return row["pattern"] if row and is_established(conn, domain) else None
    finally:
        conn.close()


async def _verify_csv(csv_path: Path) -> None:
    candidates: list[EmailCandidate] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as source:
        for row in csv.DictReader(source):
            contact = Contact(
                first_name=row["first_name"],
                last_name=row["last_name"],
                domain=row["domain"],
            )
            candidates.append(
                EmailCandidate(email=row["email"], contact=contact, source="csv", confidence=0.5)
            )
    results = (
        await verify_candidates(candidates[0].contact, candidates, settings) if candidates else []
    )
    settings.output_dir.mkdir(parents=True, exist_ok=True)
    output_path = settings.output_dir / f"verified_{datetime.now(UTC):%Y%m%dT%H%M%SZ}.csv"
    fields = list(results[0].model_dump().keys()) if results else ["email"]
    with output_path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        for result in results:
            values = result.model_dump(mode="json")
            writer.writerow({field: values.get(field) for field in fields})
    counts: dict[str, int] = {}
    for result in results:
        verdict = result.verification_verdict.value
        counts[verdict] = counts.get(verdict, 0) + 1
    console.print(f"Verified {len(results)} candidates -> {output_path}")
    for verdict, count in sorted(counts.items()):
        console.print(f"  {verdict}: {count}")
    console.print(f"  catch-all: {sum(result.catch_all_domain is True for result in results)}")
    console.print(
        f"  unreachable: {sum('unreachable' in (result.notes or '') for result in results)}"
    )


@app.command("init-db")
def init_db() -> None:
    """Create the local SQLite database and initialize its schema."""
    conn = connect(settings.db_path)
    try:
        init_schema(conn)
        console.print(
            f"Database ready: {settings.db_path.resolve()} (schema v{schema_version(conn)})"
        )
    finally:
        conn.close()


def _backup_database() -> Path:
    source_path = Path(settings.db_path)
    source = connect(source_path)
    try:
        init_schema(source)
        backup_dir = settings.data_dir / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        target_path = backup_dir / f"konnekt_{stamp}.db"
        target = sqlite3.connect(str(target_path))
        try:
            source.backup(target)
        finally:
            target.close()
        return target_path
    finally:
        source.close()


@app.command("backup")
def backup() -> None:
    """Create a consistent SQLite backup in the ignored data/backups directory."""
    console.print(f"Database backup: {_backup_database()}")


@app.command("reset-db")
def reset_db(confirm: bool = typer.Option(False, "--confirm")) -> None:
    """Back up the database, then recreate an empty schema after typed confirmation."""
    if not confirm:
        console.print("Database reset requires --confirm and typed confirmation.")
        raise typer.Exit(code=2)
    if typer.prompt("Type RESET KONNEKT DATABASE") != "RESET KONNEKT DATABASE":
        console.print("Database reset cancelled")
        raise typer.Exit(code=1)
    backup_path = _backup_database()
    database_path = Path(settings.db_path)
    for path in (
        database_path,
        Path(f"{database_path}-wal"),
        Path(f"{database_path}-shm"),
    ):
        path.unlink(missing_ok=True)
    conn = connect(database_path)
    try:
        init_schema(conn)
    finally:
        conn.close()
    console.print(f"Database reset; backup saved to {backup_path}")


@app.command("mark-sent")
def mark_sent(
    person_id: int,
    email: str,
    channel: str = typer.Option("email", "--channel"),
    follow_up_due: str | None = typer.Option(None, "--follow-up-due"),
    notes: str | None = typer.Option(None, "--notes"),
) -> None:
    """Record that the operator manually sent an outreach message."""
    normalized = email.strip().casefold()
    if "@" not in normalized:
        console.print("A valid email address is required")
        raise typer.Exit(code=2)
    conn = connect(settings.db_path)
    try:
        init_schema(conn)
        person = conn.execute("SELECT id FROM person WHERE id=?", (person_id,)).fetchone()
        candidate = conn.execute(
            "SELECT evidence_tier,verification_verdict,confidence FROM email_candidate "
            "WHERE person_id=? AND lower(email)=?",
            (person_id, normalized),
        ).fetchone()
        if person is None or candidate is None:
            console.print("Person and matching email candidate must exist")
            raise typer.Exit(code=2)
        if candidate["evidence_tier"] != "A":
            console.print("Only Tier A addresses may be marked sent")
            raise typer.Exit(code=2)
        if (
            float(candidate["confidence"]) < settings.min_confidence_to_emit
            or candidate["verification_verdict"] == "kill"
        ):
            console.print("Only eligible, non-killed candidates may be marked sent")
            raise typer.Exit(code=2)
        if is_suppressed_or_contacted(conn, normalized, person_id=person_id):
            console.print("Address or person is suppressed or already contacted")
            raise typer.Exit(code=2)
        cap = daily_cap(conn)
        used = sent_today(conn)
        if used >= cap:
            console.print(f"Daily outreach ramp cap reached ({used}/{cap})")
            raise typer.Exit(code=2)
        conn.execute(
            "INSERT INTO outreach(person_id,email,sent_at,channel,outcome,follow_up_due,notes) "
            "VALUES(?,?,?,?, 'none',?,?)",
            (person_id, normalized, datetime.now(UTC).isoformat(), channel, follow_up_due, notes),
        )
        conn.commit()
    finally:
        conn.close()
    _refresh_existing_review()
    console.print("Manual outreach recorded")


@app.command("mark-outcome")
def mark_outcome(person_id: int, email: str, outcome: str) -> None:
    """Record the response or opt-out outcome for a manually sent message."""
    from konnekt.outreach import OUTCOMES

    if outcome not in OUTCOMES:
        console.print(f"Outcome must be one of: {', '.join(OUTCOMES)}")
        raise typer.Exit(code=2)
    conn = connect(settings.db_path)
    try:
        init_schema(conn)
        cursor = conn.execute(
            "UPDATE outreach SET outcome=? WHERE person_id=? AND lower(email)=?",
            (outcome, person_id, email.strip().casefold()),
        )
        conn.commit()
    finally:
        conn.close()
    if cursor.rowcount == 0:
        console.print("No matching outreach record")
        raise typer.Exit(code=2)
    if outcome == "opt_out":
        suppress(email)
    else:
        _refresh_existing_review()
        console.print("Outreach outcome recorded")


@app.command("suppress")
def suppress(value: str) -> None:
    """Suppress an exact email address or an entire domain from review and today."""
    normalized = value.strip().casefold().rstrip(".")
    kind = "email" if "@" in normalized else "domain"
    if not normalized or (kind == "email" and normalized.count("@") != 1):
        console.print("Provide one email address or a domain")
        raise typer.Exit(code=2)
    conn = connect(settings.db_path)
    try:
        init_schema(conn)
        conn.execute(
            "INSERT OR IGNORE INTO suppression(kind,value,created_at) VALUES(?,?,?)",
            (kind, normalized, datetime.now(UTC).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()
    _refresh_existing_review()
    console.print(f"Suppressed {kind}")


@app.command("today")
def today() -> None:
    """List eligible Tier A people under the current outreach ramp cap."""
    conn = connect(settings.db_path)
    try:
        init_schema(conn)
        cap = daily_cap(conn)
        used = sent_today(conn)
        remaining = max(0, cap - used)
        rows = conn.execute(
            "SELECT p.id,p.first_name,p.last_name,p.title,c.name AS company,ec.email,ec.confidence "
            "FROM email_candidate ec JOIN person p ON p.id=ec.person_id "
            "JOIN company c ON c.id=p.company_id WHERE ec.evidence_tier='A' "
            "AND ec.confidence>=? AND COALESCE(ec.verification_verdict,'unknown')!='kill' "
            "ORDER BY ec.confidence DESC,p.id",
            (settings.min_confidence_to_emit,),
        ).fetchall()
        eligible = [
            row
            for row in rows
            if not is_suppressed_or_contacted(conn, str(row["email"]), person_id=int(row["id"]))
        ][:remaining]
    finally:
        conn.close()
    console.print(f"Today's list: {len(eligible)} of {remaining} available; ramp cap {used}/{cap}")
    for row in eligible:
        console.print(
            f"  person_id={row['id']} {row['first_name']} {row['last_name']} -> "
            f"{row['title'] or 'role unknown'} at {row['company']} ({row['email']})"
        )


@app.command("send-draft")
def send_draft_command(
    person_id: int,
    email: str,
    confirm_send: bool = typer.Option(
        False,
        "--confirm-send",
        help="Explicit manual toggle required to authorize sending one email.",
    ),
    enable_send: bool = typer.Option(
        False,
        "--enable-send",
        help="Explicitly override KONNEKT_SMTP_SEND_ENABLED=false for this single send.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview the email that would be sent without connecting to SMTP.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        help="Skip interactive Y/N confirmation prompt after --confirm-send.",
    ),
    no_cap: bool = typer.Option(
        False,
        "--no-cap",
        help="Bypass the 5-per-day ramp limit when explicitly authorized.",
    ),
    attachment: Annotated[
        Path | None,
        typer.Option("--attachment", help="Optional PDF resume path to attach."),
    ] = None,
) -> None:
    """Manually send ONE persisted draft (off by default, never run in pipeline)."""
    import asyncio as _asyncio

    from konnekt.stages.send_manual import ManualSendRefused, send_manual_draft

    if not confirm_send:
        console.print(
            "[red]Refused:[/] email sending is disabled by default. "
            "Pass --confirm-send (and --enable-send if disabled in .env) to send manually."
        )
        raise typer.Exit(code=2)

    run_settings = settings
    if enable_send:
        run_settings = settings.model_copy(update={"smtp_send_enabled": True})

    if not dry_run and not yes:
        confirmed = typer.confirm(
            f"Send persisted draft for person_id={person_id} to {email} "
            f"from {run_settings.smtp_send_user or run_settings.operator_email}?",
            default=False,
        )
        if not confirmed:
            console.print("[yellow]Cancelled by operator.[/]")
            raise typer.Exit(code=1)

    try:
        res = _asyncio.run(
            send_manual_draft(
                run_settings,
                person_id=person_id,
                to_email=email,
                confirm_send=confirm_send,
                dry_run=dry_run,
                enforce_daily_cap=not no_cap,
                attachment_path=attachment,
            )
        )
    except ManualSendRefused as exc:
        console.print(f"[red]Refused:[/] {exc}")
        raise typer.Exit(code=2) from None

    _refresh_existing_review()
    if res.dry_run:
        console.print(
            f"[cyan]Dry-run:[/] would send '{res.subject}' from {res.from_email} -> {res.to_email}"
        )
    else:
        console.print(
            f"[green]Sent[/] '{res.subject}' from {res.from_email} -> {res.to_email} "
            "(recorded in outreach ledger)"
        )


@app.command("site-intel")
def site_intel_command(
    domain: Annotated[str, typer.Option("--domain", help="Filter by domain substring.")] = "",
) -> None:
    """Show the Site Intelligence RAG Ledger (JS architecture, hit paths, selectors, savings)."""
    from konnekt.site_ledger import list_site_intel

    rows = list_site_intel(settings.db_path, domain_filter=domain)
    if not rows:
        console.print("[dim]Site intelligence ledger is empty.[/]")
        return
    table = Table(title=f"Site Intelligence RAG Ledger ({len(rows)} domains)")
    table.add_column("Domain", style="cyan", no_wrap=True)
    table.add_column("JS Arch", no_wrap=True)
    table.add_column("Tier", justify="center")
    table.add_column("People Paths", overflow="fold", max_width=28)
    table.add_column("Selectors / Hints", overflow="fold", max_width=32)
    table.add_column("Fast Hits", justify="right")
    table.add_column("Tokens Saved", justify="right")
    for item in rows:
        table.add_row(
            item.domain,
            item.js_architecture,
            str(item.preferred_tier),
            ", ".join(item.people_paths[:3]) or "-",
            ", ".join(item.hint_selectors[:3]) or "-",
            str(item.fast_path_hits),
            str(item.tokens_saved),
        )
    console.print(table)


@app.command("postprocess")
def postprocess_command(
    use_llm: bool = typer.Option(
        True,
        "--llm/--no-llm",
        help="Run offline Qwythos-9B analysis after ledger hygiene & pattern backfill.",
    ),
    since: Annotated[
        str | None,
        typer.Option("--since", help="ISO date YYYY-MM-DD for run telemetry (default: today UTC)."),
    ] = None,
    timeout: float = typer.Option(
        360.0,
        "--timeout",
        min=30.0,
        help="Timeout in seconds for local Qwythos-9B postprocess analysis.",
    ),
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Output markdown report path."),
    ] = None,
    deep: bool = typer.Option(
        False,
        "--deep/--no-deep",
        help="Run Qwythos-9B over cached raw pages in chunks with real-time progress.",
    ),
    deep_limit: int = typer.Option(
        0,
        "--deep-limit",
        min=0,
        help="Max cached pages for --deep (0 = all eligible pages).",
    ),
    chunk_size: int = typer.Option(
        8,
        "--chunk-size",
        min=1,
        max=24,
        help="Pages per Qwythos-9B chunk in --deep mode (default: 8).",
    ),
    skip_summary: bool = typer.Option(
        False,
        "--skip-summary/--with-summary",
        help="Skip final Qwythos summary call (useful with --deep to avoid waiting extra min).",
    ),
) -> None:
    """Clean ledgers, backfill domain patterns, and run offline Qwythos-9B analysis."""
    model_name = settings.llm_postprocess_model or settings.llm_local_model
    console.print(
        f"[cyan][STARTUP][/] konnekt postprocess initialized "
        f"(use_llm={use_llm}, deep={deep}, deep_limit={deep_limit}, chunk_size={chunk_size}, "
        f"skip_summary={skip_summary}, model={model_name})"
    )
    from konnekt.stages.postprocess import run_postprocess

    res = asyncio.run(
        run_postprocess(
            settings,
            use_llm=use_llm,
            since_day=since,
            report_path=out,
            timeout_seconds=timeout,
            deep=deep,
            deep_limit=deep_limit,
            chunk_size=chunk_size,
            skip_summary=skip_summary,
        )
    )
    h = res.hygiene_stats
    p = res.pattern_stats
    console.print(
        f"[bold green]Postprocess complete[/] "
        f"(removed_domains={h['removed_domains']}, cleaned_hints={h['cleaned_hints_rows']}, "
        f"cleared_empty_about={h['cleared_empty_people_paths']}, "
        f"pattern_samples={p['samples_recorded']}, synced_ledger={p['ledger_synced']}, "
        f"total_patterns={p['total_domain_patterns']})"
    )
    console.print(
        f"Model: [cyan]{res.llm_model or 'deterministic-fallback'}[/] "
        f"| Report: [cyan]{res.report_path}[/]"
    )
    if res.llm_error:
        console.print(f"[yellow]LLM fallback reason:[/] {res.llm_error}")


@app.command("kaggle-export")
def kaggle_export_command(
    out_dir: Annotated[
        Path | None,
        typer.Option("--out-dir", help="Directory for Kaggle Qwythos bundle output."),
    ] = None,
    limit: int = typer.Option(
        0, "--limit", min=0, help="Max unseen pages to export (0 = all unseen)."
    ),
) -> None:
    """Export unseen 200-OK pages as a self-contained Kaggle Qwythos corpus zip."""
    from konnekt.stages.postprocess import export_kaggle_corpus

    stats = export_kaggle_corpus(settings, bundle_dir=out_dir, limit=limit)
    console.print(
        f"[bold green]Kaggle Qwythos bundle ready:[/] pages={stats['pages']} "
        f"chars={stats['total_chars']} (skipped_seen={stats['skipped_seen']})"
    )
    console.print(f"JSONL: [cyan]{stats['jsonl_path']}[/]")
    console.print(f"Zip:   [cyan]{stats['zip_path']}[/]")


@app.command("kaggle-import")
def kaggle_import_command(
    path: Annotated[
        Path | None,
        typer.Option(
            "--path",
            help="Path to downloaded qwythos_intel_output.zip, dir, or JSONL "
            "(default: auto-detect in Downloads/input/output).",
        ),
    ] = None,
    kernel: Annotated[
        str | None,
        typer.Option(
            "--kernel",
            help="Optional Kaggle notebook slug (user/slug) to auto-download via `kaggle` CLI.",
        ),
    ] = None,
) -> None:
    """Import Kaggle Qwythos intel output into konnekt.db, ledgers, patterns & KB report."""
    import subprocess

    from konnekt.stages.postprocess import import_kaggle_findings

    resolved_path = path
    if kernel:
        dl_dir = settings.output_dir / "kaggle_downloaded"
        dl_dir.mkdir(parents=True, exist_ok=True)
        console.print(f"[cyan]Downloading Kaggle kernel output for {kernel}...[/]")
        subprocess.run(
            ["kaggle", "kernels", "output", kernel, "-p", str(dl_dir)],
            check=True,
        )
        resolved_path = dl_dir

    stats = import_kaggle_findings(settings, input_path=resolved_path)
    console.print(
        f"[bold green]Kaggle Qwythos intel imported:[/] source={stats['source']} | "
        f"findings={stats['records_imported']} | seen_urls=+{stats['seen_urls_added']} | "
        f"people=+{stats['people_promoted']} | emails=+{stats['emails_promoted']} | "
        f"patterns={stats['total_domain_patterns']} | kb_entries={stats['knowledge_base_entries']}"
    )


@app.command("import-outreach-ready")
def import_outreach_ready_command(
    profile: Annotated[str, typer.Option("--profile", help="Target profile_id.")] = "ai_ml",
    bangalore_only: bool = typer.Option(
        False, "--bangalore-only", help="Import only Bengaluru-tagged targets."
    ),
    exclude_services: bool = typer.Option(
        False,
        "--exclude-services",
        help="Exclude WITCH / IT-services shops and <30K/month internships.",
    ),
) -> None:
    """Import already-collected email targets from outreach archive into konnekt.db."""
    from konnekt.sources.consolidated import (
        ConsolidatedArchiveMissing,
        import_outreach_ready_leads,
    )

    try:
        stats = import_outreach_ready_leads(
            settings,
            profile_id=profile,
            bangalore_only=bangalore_only,
            exclude_services=exclude_services,
        )
    except ConsolidatedArchiveMissing as exc:
        console.print(f"[red]error:[/] {exc}")
        raise typer.Exit(code=2) from exc
    console.print(
        f"[bold green]Imported[/] {stats['total_loaded']} targets "
        f"(Bengaluru={stats['bangalore_leads']}, strict_BLR={stats['strict_bangalore_leads']}, "
        f"BLR_live={stats['bangalore_live_leads']}; "
        f"new companies={stats['companies_upserted']}, people={stats['people_upserted']}, "
        f"emails={stats['emails_upserted']})."
    )


def _run_and_render_single_check(
    *,
    company: str | None,
    domain: str | None,
    profile: str,
    boards: str,
    bangalore: bool,
    jan_start: bool,
    headed: bool,
    live: bool,
    smtp: bool,
    use_llm: bool,
    dry_run: bool,
    refresh_proxies: bool = False,
) -> None:
    from konnekt.stages.single_check import run_single_check
    from konnekt.web.proxy import ProxyPool, refresh_free_proxies
    from konnekt.web.tiers import browser as browser_mod

    _configure_runtime(
        live=live,
        headed=headed,
        browser=True if headed else None,
        bangalore=bangalore,
        jan_start=jan_start,
    )
    global settings
    settings = settings.model_copy(update={"rolling_budget": True})
    _ensure_searxng_ready(settings, dry_run=dry_run)
    if refresh_proxies and not dry_run:
        proxy_out = settings.proxy_file or Path("data/proxies.txt")
        if ProxyPool.load(proxy_out, None) is None:
            kept = asyncio.run(refresh_free_proxies(proxy_out))
            console.print(
                f"[cyan]Proxy pool refreshed:[/] {len(kept)} working proxies -> {proxy_out}"
            )
    op_profile = _apply_bangalore_to_profile(
        _load_profile_for_discover(profile), bangalore=bangalore
    )
    board_list = [b.strip() for b in boards.split(",") if b.strip()] or ["all"]
    fetcher = Fetcher(settings)

    async def _discover(selected: list[str]):
        return await _discover_selected_boards(
            selected,
            op_profile,
            fetcher,
            bangalore=bangalore,
            jan_start=jan_start,
        )

    async def _run_clean() -> object:
        try:
            return await run_single_check(
                settings,
                profile_id=profile,
                target_company=company,
                target_domain=domain,
                boards=board_list,
                bangalore=bangalore,
                jan_start=jan_start,
                smtp_verify=smtp,
                dry_run=dry_run,
                use_llm=use_llm,
                fetcher=fetcher,
                board_discover_fn=_discover,
            )
        finally:
            await browser_mod.close_session()
            await asyncio.sleep(0.05)

    res = asyncio.run(_run_clean())

    step_table = Table(
        title=f"Pipeline Verification Report: {res.company or '(none)'} ({res.domain or '-'})"
    )
    step_table.add_column("Step", style="cyan", no_wrap=True)
    step_table.add_column("Status", justify="center")
    step_table.add_column("Summary", overflow="fold")
    for st in res.steps:
        color = "green" if st.status == "PASS" else ("yellow" if st.status == "WARN" else "red")
        step_table.add_row(st.step, f"[{color}]{st.status}[/{color}]", st.summary)
    console.print(step_table)

    health = res.stealth_health
    console.print(
        f"[bold]Stealth & Rate-Limit Health:[/] requests={health.requests_observed}, "
        f"headed_navs={health.browser_headed_navigations}, "
        f"proxies={health.proxies_active} (rotations={health.proxy_rotations}), "
        f"pacing_waits={health.rate_limit_waits}, "
        f"bot_flags={health.bot_flags}, rate_blocks={health.rate_limit_blocks}"
    )
    for flag in health.flagged_events[:6]:
        console.print(f"  [yellow]flag:[/] {flag}")

    if res.known_info_urls:
        console.print("[bold]Discovered Info / Official URLs:[/]")
        for u in res.known_info_urls[:8]:
            console.print(f"  - {u}")

    if res.site_intel is not None:
        console.print(
            f"[bold]Deterministic Ledger Stored:[/] domain={res.site_intel.domain} | "
            f"arch={res.site_intel.js_architecture} | tier={res.site_intel.preferred_tier} | "
            f"people_paths={res.site_intel.people_paths} | "
            f"selectors={res.site_intel.hint_selectors[:4]} | "
            f"pattern={res.site_intel.email_pattern or '-'}"
        )

    if res.emails_verified:
        em_table = Table(title="Verified Email Candidates (Zero Mails Sent)")
        em_table.add_column("Person")
        em_table.add_column("Email", style="cyan")
        em_table.add_column("Tier", justify="center")
        em_table.add_column("Conf", justify="right")
        em_table.add_column("Verdict", justify="center")
        em_table.add_column("Notes", overflow="fold")
        for ev in res.emails_verified:
            em_table.add_row(
                ev.person, ev.email, ev.tier, f"{ev.confidence:.2f}", ev.verdict, ev.notes
            )
        console.print(em_table)

    if res.draft_subject:
        console.print(f"[bold]Sample Draft Subject (Unsent):[/] {res.draft_subject}")

    if not res.ok:
        raise typer.Exit(code=1)


@app.command("single-check")
def single_check_command(
    company: Annotated[
        str | None, typer.Option("--company", help="Optional target company name.")
    ] = None,
    domain: Annotated[
        str | None, typer.Option("--domain", help="Optional target domain (e.g. sarvam.ai).")
    ] = None,
    profile: Annotated[str, typer.Option("--profile", help="Target profile_id.")] = "ai_ml",
    boards: Annotated[
        str,
        typer.Option("--boards", help="Comma-separated boards or 'all' (default: all)."),
    ] = "all",
    bangalore: bool = typer.Option(
        True, "--bangalore/--all-locations", help="Filter preliminary discovery to Bengaluru."
    ),
    jan_start: bool = typer.Option(
        True, "--jan-start/--any-start", help="Filter to January-compatible entry/intern roles."
    ),
    headed: bool = typer.Option(
        True, "--headed/--headless", help="Run with compact visible browser window (default: on)."
    ),
    live: bool = typer.Option(
        True, "--live/--quiet", help="Stream every step, search, fetch, and browser event live."
    ),
    smtp: bool = typer.Option(
        True, "--smtp/--no-smtp", help="Run non-sending MX/SMTP RCPT verification."
    ),
    use_llm: bool = typer.Option(
        True, "--use-llm/--no-llm", help="Local LLM assist during walk/drafting (default: on)."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview checks without monitored/SMTP network calls."
    ),
    refresh_proxies: bool = typer.Option(
        False, "--refresh-proxies", help="Validate & load live public proxies before running."
    ),
) -> None:
    """Run a step-wise single-company pipeline verification check (never sends mail)."""
    _run_and_render_single_check(
        company=company,
        domain=domain,
        profile=profile,
        boards=boards,
        bangalore=bangalore,
        jan_start=jan_start,
        headed=headed,
        live=live,
        smtp=smtp,
        use_llm=use_llm,
        dry_run=dry_run,
        refresh_proxies=refresh_proxies,
    )


@app.command("test-run")
def test_run_command(
    company: Annotated[
        str | None, typer.Option("--company", help="Optional target company name.")
    ] = None,
    domain: Annotated[
        str | None, typer.Option("--domain", help="Optional target domain override.")
    ] = None,
    profile: Annotated[str, typer.Option("--profile", help="Target profile_id.")] = "ai_ml",
    boards: Annotated[
        str,
        typer.Option("--boards", help="Comma-separated boards or 'all' (default: all)."),
    ] = "all",
    bangalore: bool = typer.Option(
        True, "--bangalore/--all-locations", help="Scope discovery to Bengaluru."
    ),
    jan_start: bool = typer.Option(
        True, "--jan-start/--any-start", help="Filter to January-compatible entry/intern roles."
    ),
    headed: bool = typer.Option(
        True, "--headed/--headless", help="Run in visible headed browser mode (default: on)."
    ),
    live: bool = typer.Option(
        True, "--live/--quiet", help="Stream telemetry and stealth diagnostics in terminal."
    ),
    smtp: bool = typer.Option(
        True, "--smtp/--no-smtp", help="Run non-sending MX/SMTP email verification."
    ),
    use_llm: bool = typer.Option(
        True, "--use-llm/--no-llm", help="Local LLM assist during walk/drafting (default: on)."
    ),
    refresh_proxies: bool = typer.Option(
        True,
        "--refresh-proxies/--no-refresh-proxies",
        help="Validate and enable rotating proxies in data/proxies.txt when empty (default: on).",
    ),
    browser_profile: Annotated[
        Path | None,
        typer.Option(
            "--browser-profile",
            help="Persistent Chrome/Chromium profile directory for browser session reuse.",
        ),
    ] = None,
) -> None:
    """Single headed end-to-end test run across search, walks, enrichment (no send)."""
    global settings
    if browser_profile is not None:
        settings = settings.model_copy(update={"browser_profile_dir": browser_profile})
    _run_and_render_single_check(
        company=company,
        domain=domain,
        profile=profile,
        boards=boards,
        bangalore=bangalore,
        jan_start=jan_start,
        headed=headed,
        live=live,
        smtp=smtp,
        use_llm=use_llm,
        dry_run=False,
        refresh_proxies=refresh_proxies,
    )


@app.command("proxies-refresh")
def proxies_refresh_command(
    output: Annotated[
        Path | None, typer.Option("--output", help="Proxy file path (default: data/proxies.txt).")
    ] = None,
    max_check: int = typer.Option(35, "--max-check", min=1, max=100),
    max_keep: int = typer.Option(10, "--max-keep", min=1, max=50),
) -> None:
    """Fetch and health-check free rotating proxies into data/proxies.txt."""
    from konnekt.web.proxy import refresh_free_proxies

    target = output or settings.proxy_file or Path("data/proxies.txt")
    kept = asyncio.run(refresh_free_proxies(target, max_check=max_check, max_keep=max_keep))
    console.print(f"[bold green]Saved {len(kept)} working proxies[/] -> {target}")
    for p in kept:
        console.print(f"  - {p}")


@app.command("watch")
def watch_command(
    profile: Annotated[str, typer.Option("--profile", help="Target profile_id.")] = "ai_ml",
    boards: Annotated[
        str,
        typer.Option("--boards", help="Comma-separated boards or 'all' (default: all)."),
    ] = "all",
    bangalore: bool = typer.Option(
        True, "--bangalore/--all-locations", help="Scope discovery to Bengaluru."
    ),
    jan_start: bool = typer.Option(
        True, "--jan-start/--any-start", help="Filter to January-compatible entry/intern roles."
    ),
    headed: bool = typer.Option(
        True, "--headed/--headless", help="Run Tier-3 browser headed (default: on)."
    ),
    live: bool = typer.Option(
        True, "--live/--quiet", help="Stream perpetual telemetry in terminal."
    ),
    smtp: bool = typer.Option(
        False, "--smtp/--no-smtp", help="Run non-sending MX/SMTP verification (default: off)."
    ),
    use_llm: bool = typer.Option(
        True, "--use-llm/--no-llm", help="Local LLM assist in watch enrichment (default: on)."
    ),
    discovery_interval: float = typer.Option(
        1800.0, "--discovery-interval", min=30.0, help="Seconds between full board waves."
    ),
    item_pause: float = typer.Option(
        5.0, "--item-pause", min=0.0, help="Seconds between enriched company items."
    ),
    max_cycles: int = typer.Option(
        0, "--max-cycles", min=0, help="0 = run in perpetuity until Ctrl+C."
    ),
    max_log_lines: int = typer.Option(
        5000,
        "--max-log-lines",
        min=0,
        help="Stop cleanly after N log lines (0 = unlimited) and run postprocess.",
    ),
    max_consecutive_failures: int = typer.Option(
        50,
        "--max-consecutive-failures",
        min=0,
        help="Stop after >N consecutive denials/empty runs (0 = unlimited) and run postprocess.",
    ),
    refresh_proxies: bool = typer.Option(
        True, "--refresh-proxies/--no-refresh-proxies", help="Auto-refresh rotating proxies."
    ),
    browser_profile: Annotated[
        Path | None,
        typer.Option(
            "--browser-profile",
            help="Persistent Chrome/Chromium profile directory for browser session reuse.",
        ),
    ] = None,
) -> None:
    """Run job intake + open-web search + people/MX enrichment in perpetuity (zero sends)."""
    from konnekt.stages.perpetual import run_perpetual_loop
    from konnekt.web.tiers import browser as browser_mod

    _configure_runtime(
        live=live,
        headed=headed,
        browser=True if headed else None,
        bangalore=bangalore,
        jan_start=jan_start,
    )
    global settings
    updates: dict[str, object] = {"rolling_budget": True, "smtp_send_enabled": False}
    if browser_profile is not None:
        updates["browser_profile_dir"] = browser_profile
    settings = settings.model_copy(update=updates)
    _ensure_searxng_ready(settings)
    op_profile = _apply_bangalore_to_profile(
        _load_profile_for_discover(profile), bangalore=bangalore
    )
    board_list = [b.strip() for b in boards.split(",") if b.strip()] or ["all"]
    fetcher = Fetcher(settings)

    async def _discover(selected: list[str]):
        return await _discover_selected_boards(
            selected,
            op_profile,
            fetcher,
            bangalore=bangalore,
            jan_start=jan_start,
        )

    async def _run():
        try:
            res_stats = await run_perpetual_loop(
                settings,
                profile_id=profile,
                boards=board_list,
                bangalore=bangalore,
                jan_start=jan_start,
                discovery_interval_s=discovery_interval,
                item_pause_s=item_pause,
                max_cycles=max_cycles,
                max_log_lines=max_log_lines,
                max_consecutive_failures=max_consecutive_failures,
                use_llm=use_llm,
                smtp_verify=smtp,
                refresh_proxies=refresh_proxies,
                fetcher=fetcher,
                board_discover_fn=_discover,
            )
        finally:
            await browser_mod.close_session()
            await asyncio.sleep(0.05)
        from konnekt.stages.postprocess import run_postprocess

        await run_postprocess(settings, use_llm=True, deep=True, chunk_size=8)
        return res_stats

    try:
        stats = asyncio.run(_run())
        console.print(
            f"[bold green]Perpetual loop finished:[/] cycles={stats.cycles} "
            f"jobs={stats.jobs_discovered} companies={stats.companies_enriched} "
            f"people={stats.people_found} emails={stats.emails_verified} errors={stats.errors}"
        )
    except KeyboardInterrupt:
        console.print("[yellow]Perpetual enrichment stopped cleanly by operator (Ctrl+C).[/]")


@app.command("deep-walk")
def deep_walk_command(
    profile: str = typer.Option("ai_ml", "--profile", help="Target profile_id."),
    headed: bool = typer.Option(
        True, "--headed/--headless", help="Run Tier-3 browser headed (default: on)."
    ),
    live: bool = typer.Option(
        True, "--live/--quiet", help="Stream deep-walk telemetry in terminal."
    ),
    smtp: bool = typer.Option(
        False, "--smtp/--no-smtp", help="Run non-sending MX/SMTP verification (default: off)."
    ),
    use_llm: bool = typer.Option(
        True, "--use-llm/--no-llm", help="Enable LLM agentic walk (default: on)."
    ),
    refresh_proxies: bool = typer.Option(
        True, "--refresh-proxies/--no-refresh-proxies", help="Auto-refresh rotating proxies."
    ),
    fresh: bool = typer.Option(
        False, "--fresh/--resume", help="Start fresh instead of resuming checkpointed domains."
    ),
    max_companies: int = typer.Option(
        0, "--max-companies", min=0, help="Max websites to walk (0 = all valid companies)."
    ),
    item_pause: float = typer.Option(
        2.0, "--item-pause", min=0.0, help="Seconds between company websites."
    ),
    run_postprocess_after: bool = typer.Option(
        True,
        "--postprocess/--no-postprocess",
        help="Run chunked Qwythos --deep over all cached pages once the walk finishes.",
    ),
    chunk_size: int = typer.Option(
        8, "--chunk-size", min=1, max=24, help="Pages per Qwythos-9B chunk afterwards."
    ),
    browser_profile: Annotated[
        Path | None,
        typer.Option(
            "--browser-profile",
            help="Persistent Chrome/Chromium profile directory for browser session reuse.",
        ),
    ] = None,
) -> None:
    """Re-walk all company websites with 2x limits + ledger heuristics, then Qwythos chunk-scan."""
    from konnekt.stages.perpetual import run_deep_walk_all
    from konnekt.web.tiers import browser as browser_mod

    _configure_runtime(live=live, headed=headed, browser=True if headed else None)
    global settings
    updates: dict[str, object] = {"rolling_budget": True, "smtp_send_enabled": False}
    if browser_profile is not None:
        updates["browser_profile_dir"] = browser_profile
    settings = settings.model_copy(update=updates)
    _ensure_searxng_ready(settings)
    fetcher = Fetcher(settings)

    async def _run():
        res_stats = None
        try:
            res_stats = await run_deep_walk_all(
                settings,
                profile_id=profile,
                use_llm=use_llm,
                smtp_verify=smtp,
                refresh_proxies=refresh_proxies,
                fresh=fresh,
                max_companies=max_companies,
                item_pause_s=item_pause,
                fetcher=fetcher,
            )
        except Exception as exc:  # noqa: BLE001
            console.print(
                f"[yellow]Deep walk ended with error ({type(exc).__name__}: {exc}); "
                "proceeding to automated Qwythos deep scan.[/]"
            )
        finally:
            await browser_mod.close_session()
            await asyncio.sleep(0.05)
        if run_postprocess_after:
            from konnekt.stages.postprocess import run_postprocess

            console.print(
                f"[cyan][AUTO-TRIGGER][/] Starting chunked Qwythos-9B deep scan "
                f"(chunk_size={chunk_size}) over all pending unseen pages..."
            )
            await run_postprocess(
                settings,
                use_llm=True,
                deep=True,
                chunk_size=chunk_size,
            )
        return res_stats

    try:
        stats = asyncio.run(_run())
        if stats is not None:
            console.print(
                f"[bold green]Deep walk finished:[/] companies={stats.companies_enriched} "
                f"people={stats.people_found} emails={stats.emails_verified} errors={stats.errors}"
            )
    except KeyboardInterrupt:
        console.print("[yellow]Deep walk paused cleanly by operator (Ctrl+C).[/]")


@app.command("hr-walk")
def hr_walk_command(
    profile: str = typer.Option("ai_ml", "--profile", help="Target profile_id."),
    headed: bool = typer.Option(
        True, "--headed/--headless", help="Run Tier-3 browser headed (default: on)."
    ),
    live: bool = typer.Option(
        True, "--live/--quiet", help="Stream hr-walk telemetry in terminal."
    ),
    smtp: bool = typer.Option(
        False, "--smtp/--no-smtp", help="Run non-sending MX/SMTP verification (default: off)."
    ),
    use_llm: bool = typer.Option(
        True, "--use-llm/--no-llm", help="Enable LLM agentic walk (default: on)."
    ),
    refresh_proxies: bool = typer.Option(
        True, "--refresh-proxies/--no-refresh-proxies", help="Auto-refresh rotating proxies."
    ),
    fresh: bool = typer.Option(
        False, "--fresh/--resume", help="Start fresh instead of resuming checkpointed domains."
    ),
    max_companies: int = typer.Option(
        0, "--max-companies", min=0, help="Max missing-HR companies to walk (0 = all)."
    ),
    item_pause: float = typer.Option(
        1.0, "--item-pause", min=0.0, help="Seconds between companies."
    ),
    run_postprocess_after: bool = typer.Option(
        True,
        "--postprocess/--no-postprocess",
        help="Run chunked Qwythos --deep over unseen cached pages after HR walk finishes.",
    ),
    chunk_size: int = typer.Option(
        8, "--chunk-size", min=1, max=24, help="Pages per Qwythos-9B chunk afterwards."
    ),
    browser_profile: Annotated[
        Path | None,
        typer.Option(
            "--browser-profile",
            help="Persistent Chrome/Chromium profile directory for browser session reuse.",
        ),
    ] = None,
) -> None:
    """Walk companies missing HR emails using existing company trees, then run Qwythos."""
    from konnekt.stages.perpetual import run_hr_walk_all
    from konnekt.web.tiers import browser as browser_mod

    _configure_runtime(live=live, headed=headed, browser=True if headed else None)
    global settings
    updates: dict[str, object] = {"rolling_budget": True, "smtp_send_enabled": False}
    if browser_profile is not None:
        updates["browser_profile_dir"] = browser_profile
    settings = settings.model_copy(update=updates)
    _ensure_searxng_ready(settings)
    fetcher = Fetcher(settings)

    async def _run():
        res_stats = None
        try:
            res_stats = await run_hr_walk_all(
                settings,
                profile_id=profile,
                use_llm=use_llm,
                smtp_verify=smtp,
                refresh_proxies=refresh_proxies,
                fresh=fresh,
                max_companies=max_companies,
                item_pause_s=item_pause,
                fetcher=fetcher,
            )
        finally:
            await browser_mod.close_session()
            await asyncio.sleep(0.05)
        if run_postprocess_after:
            from konnekt.stages.postprocess import run_postprocess

            console.print(
                f"[cyan][AUTO-TRIGGER][/] Starting chunked Qwythos-9B deep scan "
                f"(chunk_size={chunk_size}) over all pending unseen pages..."
            )
            await run_postprocess(
                settings,
                use_llm=True,
                deep=True,
                chunk_size=chunk_size,
            )
        return res_stats

    try:
        stats = asyncio.run(_run())
        if stats is not None:
            console.print(
                f"[bold green]HR walk finished:[/] companies={stats.companies_enriched} "
                f"people={stats.people_found} emails={stats.emails_verified} errors={stats.errors}"
            )
    except KeyboardInterrupt:
        console.print("[yellow]HR walk paused cleanly by operator (Ctrl+C).[/]")


@app.command("clear-pauses")
def clear_pauses_command(
    host: Annotated[
        str | None, typer.Option("--host", help="Optional single host to unpause.")
    ] = None,
    reset_daily: bool = typer.Option(
        False, "--reset-daily", help="Also reset count_today=0 in domain_state."
    ),
) -> None:
    """Clear domain block/challenge cooldown pauses (and optionally daily counters)."""
    from konnekt.db import connect

    conn = connect(settings.db_path)
    try:
        where = (
            "WHERE host=?" if host else "WHERE paused_until IS NOT NULL OR pause_reason IS NOT NULL"
        )
        params = (host,) if host else ()
        cur = conn.execute(
            f"UPDATE domain_state SET paused_until=NULL, pause_reason=NULL {where}",
            params,
        )
        cleared = cur.rowcount
        if reset_daily:
            if host:
                conn.execute("UPDATE domain_state SET count_today=0 WHERE host=?", (host,))
            else:
                conn.execute("UPDATE domain_state SET count_today=0")
        conn.commit()
    finally:
        conn.close()
    console.print(
        f"[bold green]Cleared {cleared} domain pause(s)[/]"
        + (" and reset daily counters." if reset_daily else ".")
    )


_DEFAULT_LOGIN_URLS = (
    "https://www.linkedin.com/login",
    "https://in.indeed.com/",
    "https://www.glassdoor.co.in/profile/login_input.htm",
    "https://www.naukri.com/nlogin/login",
    "https://www.hirist.tech/",
    "https://www.foundit.in/rio/login",
)


@app.command("browser-login")
def browser_login_command(
    url: Annotated[
        list[str] | None,
        typer.Option("--url", help="URL(s) to open for manual login (default: all major boards)."),
    ] = None,
    browser_profile: Annotated[
        Path | None,
        typer.Option(
            "--browser-profile",
            help="Persistent Chrome/Chromium profile directory to sign into/out of manually.",
        ),
    ] = None,
) -> None:
    """Open the persistent headed browser profile so you can log in/out manually."""
    from konnekt.web.tiers.browser import BrowserSession

    targets = tuple(url) if url else _DEFAULT_LOGIN_URLS
    updates: dict[str, object] = {"browser_enabled": True, "browser_headed": True}
    if browser_profile is not None:
        updates["browser_profile_dir"] = browser_profile
    headed_settings = settings.model_copy(update=updates)

    async def _interactive_login() -> None:
        session = BrowserSession(headed_settings)
        context = await session.start()
        try:
            for idx, target in enumerate(targets):
                page = (
                    await context.new_page() if idx > 0 or not context.pages else context.pages[0]
                )
                console.print(f"[cyan]Opening tab:[/] {target}")
                try:
                    await page.goto(target, wait_until="domcontentloaded", timeout=30000)
                except Exception as exc:  # noqa: BLE001
                    console.print(f"[yellow]Warn loading {target}: {exc}[/]")
            console.print(
                f"[bold green]Persistent browser profile active:[/] "
                f"{headed_settings.browser_profile_dir}\n"
                "Complete your manual logins in the Chrome/Chromium window, "
                "then press Enter here to save session cookies and close."
            )
            await asyncio.to_thread(input)
        finally:
            await session.close()

    asyncio.run(_interactive_login())


@app.command("browser-import-profile")
def browser_import_profile_command(
    source: Annotated[
        Path | None,
        typer.Option(
            "--source",
            help="Source Chrome User Data directory (default: local Google Chrome User Data).",
        ),
    ] = None,
    profile_name: Annotated[
        str,
        typer.Option(
            "--profile-name", help="Chrome profile folder name (e.g. Default, 'Profile 1')."
        ),
    ] = "Default",
    dest: Annotated[
        Path | None,
        typer.Option(
            "--dest", help="Target Konnekt profile directory (default: data/browser-profile)."
        ),
    ] = None,
) -> None:
    """Import an already-signed-in local Chrome profile folder for Konnekt browser runs."""
    from konnekt.web.tiers.browser import clone_chrome_profile

    target = dest or settings.browser_profile_dir
    try:
        out = clone_chrome_profile(target, source_user_data_dir=source, profile_name=profile_name)
    except ValueError as exc:
        console.print(f"[bold red]Import failed:[/] {exc}")
        raise typer.Exit(code=2) from exc
    console.print(
        f"[bold green]Imported Chrome profile '{profile_name}'[/] -> {out}\n"
        f"Pass [cyan]--browser-profile {out}[/] (or default if data/browser-profile)."
    )


_PREVIOUSLY_UNREACHABLE_SOURCES = (
    "indeed",
    "naukri",
    "glassdoor",
    "linkedin",
    "hirist",
    "foundit",
    "cutshort",
    "wtj",
    "startup.jobs",
)


@app.command("probe-sources")
def probe_sources_command(
    only: Annotated[
        str,
        typer.Option(
            "--only",
            help=(
                "Scope: 'all', 'blocked' (previously failing sites), 'boards', 'search', "
                "'ats', or comma-separated names."
            ),
        ),
    ] = "all",
    profile: Annotated[str, typer.Option("--profile", help="Target profile_id.")] = "ai_ml",
    headed: bool = typer.Option(
        False, "--headed/--headless", help="Enable visible Tier-3 Chromium for SPA/blocked sites."
    ),
    live: bool = typer.Option(True, "--live/--quiet", help="Stream fetch telemetry."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Verify adapter registration without making network requests."
    ),
    refresh_proxies: bool = typer.Option(
        False, "--refresh-proxies/--no-refresh-proxies", help="Refresh proxies before probing."
    ),
    browser_profile: Annotated[
        Path | None,
        typer.Option(
            "--browser-profile",
            help="Persistent Chrome/Chromium profile directory for headed checks.",
        ),
    ] = None,
) -> None:
    """Pre-flight check: test each board, ATS, and search source individually."""
    import time

    from konnekt.sources.ats import fetch_jobs as fetch_ats_jobs
    from konnekt.sources.search import (
        BingSearchProvider,
        BrowserDuckDuckGoProvider,
        DuckDuckGoProvider,
        GoogleBrowserSearchProvider,
        MojeekProvider,
        build_search_provider,
    )
    from konnekt.web.proxy import refresh_free_proxies
    from konnekt.web.tiers import browser as browser_mod

    _configure_runtime(live=live, headed=headed, browser=headed)
    global settings
    updates: dict[str, object] = {
        "rolling_budget": True,
        "pause_minutes_on_block": 1,
        "smtp_send_enabled": False,
    }
    if browser_profile is not None:
        updates["browser_profile_dir"] = browser_profile
    settings = settings.model_copy(update=updates)
    if refresh_proxies and not dry_run:
        proxy_out = settings.proxy_file or Path("data/proxies.txt")
        kept = asyncio.run(refresh_free_proxies(proxy_out))
        console.print(f"[cyan]Proxies refreshed:[/] {len(kept)} -> {proxy_out}")

    op_profile = _apply_bangalore_to_profile(_load_profile_for_discover(profile), bangalore=True)
    dispatch = _board_dispatch()
    tokens = {t.strip().lower() for t in only.split(",") if t.strip()} or {"all"}
    run_all = "all" in tokens
    run_blocked = "blocked" in tokens

    if run_all or "boards" in tokens:
        board_names = list(dispatch.keys())
    elif run_blocked:
        board_names = [b for b in _PREVIOUSLY_UNREACHABLE_SOURCES if b in dispatch]
    else:
        board_names = [b for b in dispatch if b in tokens]

    fetcher = Fetcher(settings)
    ats_targets = (
        [("ats:greenhouse/anthropic", "greenhouse", "anthropic", "Anthropic", "anthropic.com")]
        if (run_all or "ats" in tokens or any(t.startswith("ats") for t in tokens))
        else []
    )
    search_targets: list[tuple[str, object]] = []
    if run_all or run_blocked or "search" in tokens or "ddg" in tokens:
        search_targets.append(("search:ddg", DuckDuckGoProvider(fetcher=fetcher)))
    if run_all or run_blocked or "search" in tokens or "bing" in tokens:
        search_targets.append(("search:bing", BingSearchProvider(fetcher=fetcher)))
    if run_all or "search" in tokens or "mojeek" in tokens:
        search_targets.append(("search:mojeek", MojeekProvider(fetcher=fetcher)))
    if headed and (run_all or run_blocked or "search" in tokens or "google" in tokens):
        search_targets.append(("search:ddg-browser", BrowserDuckDuckGoProvider(fetcher=fetcher)))
        search_targets.append(
            ("search:google-browser", GoogleBrowserSearchProvider(fetcher=fetcher))
        )
    if run_all or run_blocked or "search" in tokens or "waterfall" in tokens:
        _, wf = build_search_provider(settings, fetcher=fetcher)
        search_targets.append(("search:waterfall", wf))

    async def _probe_all() -> list[tuple[str, str, str, int, float, str]]:
        rows: list[tuple[str, str, str, int, float, str]] = []
        try:
            for bname in board_names:
                t0 = time.monotonic()
                if dry_run:
                    rows.append((bname, "board", "READY", 0, 0.0, "adapter loaded"))
                    continue
                try:
                    found = await dispatch[bname](op_profile, fetcher=fetcher)
                    st = "PASS" if found else "EMPTY"
                    rows.append((bname, "board", st, len(found), time.monotonic() - t0, ""))
                except Exception as exc:  # noqa: BLE001
                    rows.append(
                        (
                            bname,
                            "board",
                            "FAIL",
                            0,
                            time.monotonic() - t0,
                            f"{type(exc).__name__}: {str(exc)[:80]}",
                        )
                    )
            for label, ats_kind, slug, comp, dom in ats_targets:
                t0 = time.monotonic()
                if dry_run:
                    rows.append((label, "ats", "READY", 0, 0.0, "adapter loaded"))
                    continue
                try:
                    found = await fetch_ats_jobs(ats_kind, slug, comp, dom, fetcher=fetcher)
                    rows.append((label, "ats", "PASS", len(found), time.monotonic() - t0, ""))
                except Exception as exc:  # noqa: BLE001
                    rows.append((label, "ats", "FAIL", 0, time.monotonic() - t0, str(exc)[:80]))
            for sname, prov in search_targets:
                t0 = time.monotonic()
                if dry_run:
                    rows.append((sname, "search", "READY", 0, 0.0, "provider loaded"))
                    continue
                try:
                    hits = await prov.search("Bengaluru AI ML intern careers")
                    st = "PASS" if hits else "EMPTY"
                    rows.append((sname, "search", st, len(hits), time.monotonic() - t0, ""))
                except Exception as exc:  # noqa: BLE001
                    rows.append(
                        (
                            sname,
                            "search",
                            "FAIL",
                            0,
                            time.monotonic() - t0,
                            f"{type(exc).__name__}: {str(exc)[:80]}",
                        )
                    )
        finally:
            await browser_mod.close_session()
            await asyncio.sleep(0.05)
        return rows

    results = asyncio.run(_probe_all())
    table = Table(title=f"Pre-Flight Source Verification (only={only}, headed={headed})")
    table.add_column("Source", style="cyan")
    table.add_column("Kind")
    table.add_column("Status", justify="center")
    table.add_column("Items", justify="right")
    table.add_column("Time", justify="right")
    table.add_column("Detail", overflow="fold")
    for src, kind, st, cnt, dt, detail in results:
        color = "green" if st in {"PASS", "READY"} else ("yellow" if st == "EMPTY" else "red")
        table.add_row(src, kind, f"[{color}]{st}[/{color}]", str(cnt), f"{dt:.1f}s", detail)
    console.print(table)


if __name__ == "__main__":
    app()

# ============================================================================
# OSINT CLI registration (appended 2026-12-14)
# Feature-flagged; wrapped in try/except so failures never break the CLI.
# ============================================================================
try:
    from konnekt.cli_osint import register_osint_commands as _register_osint

    _register_osint(app)
except Exception as _e:  # pragma: no cover
    import logging as _logging

    _logging.getLogger(__name__).debug("osint CLI registration skipped: %s", _e)
