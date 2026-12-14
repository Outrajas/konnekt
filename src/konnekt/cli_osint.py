"""OSINT CLI commands - registered via cli.py import hook."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import typer

from konnekt.osint import (
    HarvesterClient,
    HoleheClient,
    MaigretClient,
    OSINTSettings,
)

logger = logging.getLogger(__name__)


def _handle_candidates(name: str) -> list[str]:
    parts = [p.lower() for p in name.strip().split() if p.isalpha()]
    if not parts:
        return []
    handles = ["".join(parts)]
    if len(parts) >= 2:
        handles.append(f"{parts[0]}.{parts[-1]}")
        handles.append(f"{parts[0]}{parts[-1][0]}")
    return handles


def register_osint_commands(app: typer.Typer) -> None:
    """Register `osint` and `osint-enrich` verbs on the main Typer app."""

    @app.command("osint")
    def osint_command(
        target: str = typer.Argument(
            ..., help="Person name or email to investigate"
        ),
        domain: str | None = typer.Option(
            None, "--domain", help="Company domain for theHarvester"
        ),
    ) -> None:
        """Professional-profile OSINT (maigret + holehe + theHarvester).

        Never touches personal social, data brokers, or breach databases.
        """
        s = OSINTSettings.from_env(env_file=Path(".env"))
        if s.enabled:
            typer.echo("osint enabled=True")
        else:
            typer.echo(
                "osint enabled=False (set KONNEKT_OSINT_ENABLED=true to enable)"
            )

        if "@" in target:
            client = HoleheClient(timeout_s=s.timeout_s)
            regs = client.professional_registrations(target)
            if regs:
                typer.echo(f"Professional registrations for {target}:")
                for platform in regs:
                    typer.echo(f"  OK {platform}")
            else:
                typer.echo(f"No professional registrations found for {target}")
        else:
            handles = _handle_candidates(target)
            client = MaigretClient(timeout_s=s.timeout_s)
            profiles = client.find_professional_profiles(handles)
            if profiles:
                typer.echo(f"Professional profiles for {target}:")
                for p in profiles:
                    typer.echo(f"  {p.platform}: {p.url}")
            else:
                typer.echo(f"No professional profiles found for {target}")

        if domain:
            hv = HarvesterClient(timeout_s=s.timeout_s)
            dom_data = hv.inspect_domain(domain)
            typer.echo(f"\ntheHarvester results for {domain}:")
            typer.echo(f"  patterns: {dom_data.get('patterns', {})}")
            typer.echo(f"  emails: {dom_data.get('emails', [])[:5]}")
            typer.echo(f"  subdomains: {dom_data.get('hosts', [])[:5]}")

    @app.command("osint-enrich")
    def osint_enrich_command(
        domain: str = typer.Argument(..., help="Company domain"),
        people: str = typer.Option("", "--people", help="Comma-separated names"),
        emails: str = typer.Option("", "--emails", help="Comma-separated emails"),
    ) -> None:
        """Run the full OSINT enrichment stage for a domain.

        Writes results to data/cache/osint/<domain>/.
        """
        settings = OSINTSettings.from_env(env_file=Path(".env"))
        if not settings.enabled:
            typer.echo(
                "OSINT is disabled. Set KONNEKT_OSINT_ENABLED=true to enable.",
                err=True,
            )
            raise typer.Exit(code=2)

        from konnekt.stages.osint_enrich import (
            enrich_domain_osint,
            enrich_email_osint,
            enrich_people_osint,
        )

        typer.echo(f"Enriching {domain}...")

        domain_data = enrich_domain_osint(domain, settings=settings)
        typer.echo(f"  patterns: {domain_data.get('patterns', {})}")

        people_list = [
            SimpleNamespace(name=n.strip())
            for n in people.split(",")
            if n.strip()
        ]
        if people_list:
            enrich_people_osint(people_list, domain, settings=settings)

        email_list = [
            SimpleNamespace(email=a.strip())
            for a in emails.split(",")
            if "@" in a
        ]
        if email_list:
            enrich_email_osint(email_list, domain, settings=settings)

        typer.echo(f"OSINT results cached under data/cache/osint/{domain}/")