"""Perpetual continuous discovery + open-web enrichment loop (zero emails sent)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from konnekt import clock, telemetry
from konnekt.config import Settings
from konnekt.db import connect, init_schema
from konnekt.job_persist import persist_jobs
from konnekt.models import Job, PersonCandidate
from konnekt.scoring import evidence_tier, score
from konnekt.site_ledger import record_site_intel
from konnekt.sources.consolidated import (
    filter_bangalore_january,
    is_excluded_low_value_company,
)
from konnekt.sources.domains import is_synthetic_domain
from konnekt.sources.people_agent import find_people_agentic
from konnekt.sources.search import build_search_provider
from konnekt.stages.domains_resolve import resolve_company
from konnekt.stages.email_e2e import find_emails_for_person
from konnekt.stages.research import ResearchBudget, research_company
from konnekt.stages.single_check import _dork_queries, _persist_people_rows, _run_dorks
from konnekt.web.fetcher import Fetcher
from konnekt.web.proxy import ProxyPool, refresh_free_proxies


@dataclass
class PerpetualStats:
    cycles: int = 0
    jobs_discovered: int = 0
    companies_enriched: int = 0
    people_found: int = 0
    emails_verified: int = 0
    proxies_refreshed: int = 0
    errors: int = 0


def _pick_companies_for_enrichment(
    settings: Settings, *, limit: int = 8, recent_domains: set[str] | None = None
) -> list[tuple[int, str, str, str]]:
    """Select un-enriched or least-recently-enriched real-domain companies from SQLite."""
    seen = {d.lower() for d in (recent_domains or set())}
    conn = connect(settings.db_path)
    try:
        init_schema(conn)
        rows = conn.execute(
            """
            SELECT c.id, c.name, c.domain,
                   COALESCE(MAX(j.title), 'AI / ML Engineer') AS sample_role,
                   COUNT(DISTINCT p.id) AS people_count
            FROM company c
            LEFT JOIN job j ON j.company_id = c.id
            LEFT JOIN person p ON p.company_id = c.id
            WHERE c.domain IS NOT NULL AND c.domain != ''
            GROUP BY c.id, c.name, c.domain
            ORDER BY people_count ASC, c.id DESC
            LIMIT ?
            """,
            (limit * 4,),
        ).fetchall()
    finally:
        conn.close()

    selected: list[tuple[int, str, str, str]] = []
    for row in rows:
        dom = str(row["domain"] or "").strip().lower()
        name = str(row["name"] or "").strip()
        if not dom or is_synthetic_domain(dom) or dom in seen:
            continue
        excluded, _ = is_excluded_low_value_company(name, "")
        if excluded:
            continue
        selected.append((int(row["id"]), name, dom, str(row["sample_role"] or "")))
        if len(selected) >= limit:
            break
    return selected


async def _enrich_single_company(
    settings: Settings,
    fetcher: Fetcher,
    search_provider,
    *,
    company_id: int,
    company: str,
    domain: str,
    role: str,
    profile_id: str,
    use_llm: bool,
    smtp_verify: bool,
) -> tuple[int, int]:
    """Run open-web Google/Bing/DDG search + agentic walk + research + MX/SMTP check."""
    telemetry.emit("PERPETUAL", f"enriching {company} ({domain})")
    info_hits = await _run_dorks(search_provider, _dork_queries(company, domain), limit=5)
    info_urls = [h["url"] for h in info_hits]

    prefer_headed = bool(settings.browser_enabled and settings.browser_headed)
    people: list[PersonCandidate] = []
    try:
        walk_res = await find_people_agentic(
            company=company,
            start_url=f"https://{domain}/about",
            max_pages=8,
            max_tokens=30_000,
            llm_client=None if use_llm else False,
            fetcher=fetcher,
            db_path=settings.db_path,
            prefer_headed=prefer_headed,
        )
        people.extend(walk_res.people)
    except Exception as exc:  # noqa: BLE001
        telemetry.emit("WARN", f"[perpetual] walk error on {domain}: {exc}")
        walk_res = None

    if not people:
        try:
            r_res = await research_company(
                settings,
                company,
                domain,
                role=role,
                profile_id=profile_id,
                budget=ResearchBudget(
                    max_queries=10,
                    max_hits=80,
                    max_fetches=20,
                    max_llm_tokens=30_000 if use_llm else 0,
                    wall_clock_seconds=180,
                ),
                llm_client=None if use_llm else False,
                fetcher=fetcher,
            )
            people.extend(r_res.people)
        except Exception as exc:  # noqa: BLE001
            telemetry.emit("WARN", f"[perpetual] web research error on {domain}: {exc}")

    record_site_intel(
        settings.db_path,
        domain_or_url=domain,
        html="<div>" + " ".join(info_urls) + "</div>" if info_urls else "",
        people_path=(
            urlsplit(walk_res.pages[0].url).path if walk_res and walk_res.pages else "/about"
        ),
        tier=3 if prefer_headed else 1,
        link_hints=info_urls[:8],
        notes=f"perpetual_enrich dorks={len(info_urls)}",
    )

    persisted = _persist_people_rows(
        settings,
        company_id=company_id,
        people=people,
        profile_id=profile_id,
    )
    verified_count = 0
    if persisted and smtp_verify:
        conn = connect(settings.db_path)
        try:
            init_schema(conn)
            for pid, _p in persisted[:3]:
                prow = conn.execute("SELECT * FROM person WHERE id=?", (pid,)).fetchone()
                if prow is None:
                    continue
                cands = await find_emails_for_person(
                    prow,
                    settings=settings,
                    company=company,
                    domain=domain,
                    smtp_enabled=True,
                )
                for cand in cands[:4]:
                    tier = evidence_tier(cand, pattern_matches_domain=False)
                    conf = score(
                        cand,
                        source_count=1 if cand.found_on_web else 0,
                        pattern_matches_domain=False,
                    )
                    scored = cand.model_copy(update={"evidence_tier": tier, "confidence": conf})
                    conn.execute(
                        "INSERT INTO email_candidate(person_id, email, pattern, source, "
                        "evidence_tier, found_on_web, catch_all_domain, verification_method, "
                        "verification_verdict, confidence, notes, created_at, profile_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(person_id, email) DO UPDATE SET "
                        "verification_verdict=excluded.verification_verdict, "
                        "confidence=excluded.confidence",
                        (
                            pid,
                            scored.email,
                            scored.pattern,
                            scored.source,
                            scored.evidence_tier,
                            int(scored.found_on_web),
                            int(scored.catch_all_domain),
                            scored.verification_method,
                            scored.verification_verdict,
                            scored.confidence,
                            scored.notes,
                            clock.utcnow_iso(),
                            profile_id,
                        ),
                    )
                    verified_count += 1
            conn.commit()
        finally:
            conn.close()
    return len(persisted), verified_count


async def run_perpetual_loop(
    settings: Settings,
    *,
    profile_id: str = "ai_ml",
    boards: list[str] | None = None,
    bangalore: bool = True,
    jan_start: bool = True,
    discovery_interval_s: float = 1800.0,
    item_pause_s: float = 5.0,
    max_cycles: int = 0,
    max_enrich_per_cycle: int = 6,
    use_llm: bool = False,
    smtp_verify: bool = True,
    refresh_proxies: bool = True,
    fetcher: Fetcher | None = None,
    search_provider=None,
    board_discover_fn: Callable[[list[str]], Awaitable[list[Job]]] | None = None,
) -> PerpetualStats:
    """Continuously run board discovery + open-web search/people enrichment (zero sends)."""
    run_settings = settings.model_copy(
        update={"rolling_budget": True, "smtp_send_enabled": False}
    )
    active_fetcher = fetcher or Fetcher(run_settings)
    if search_provider is None:
        _, active_search = build_search_provider(run_settings, fetcher=active_fetcher)
    else:
        active_search = search_provider

    stats = PerpetualStats()
    last_discovery = 0.0
    recently_enriched: set[str] = set()

    while max_cycles <= 0 or stats.cycles < max_cycles:
        stats.cycles += 1
        cycle_start = time.monotonic()
        telemetry.emit("PERPETUAL", f"--- cycle {stats.cycles} starting ---")

        if refresh_proxies and (
            active_fetcher.pool is None or len(active_fetcher.pool) == 0 or stats.cycles % 4 == 1
        ):
            proxy_out = run_settings.proxy_file or settings.data_dir / "proxies.txt"
            if ProxyPool.load(proxy_out, None) is None or stats.cycles % 4 == 1:
                try:
                    kept = await refresh_free_proxies(proxy_out)
                    if kept:
                        active_fetcher.reload_proxies()
                        stats.proxies_refreshed += 1
                except Exception as exc:  # noqa: BLE001
                    telemetry.emit("WARN", f"[perpetual] proxy refresh failed: {exc}")

        if board_discover_fn is not None and (
            last_discovery == 0.0 or (cycle_start - last_discovery) >= discovery_interval_s
        ):
            last_discovery = cycle_start
            try:
                raw_jobs = await board_discover_fn(boards or ["all"])
                if bangalore or jan_start:
                    filtered = filter_bangalore_january(
                        raw_jobs, bangalore_only=bangalore, entry_only=jan_start
                    )
                    if filtered:
                        raw_jobs = filtered
                clean_jobs: list[Job] = []
                resolved_cache: dict[str, str | None] = {}
                _board_names = {
                    "indeed", "glassdoor", "linkedin", "wellfound", "naukri",
                    "foundit", "hirist", "cutshort", "unstop", "instahyre",
                    "remoteok", "remotive", "himalayas", "weworkremotely",
                    "startup.jobs", "ycombinator", "y combinator",
                }
                for job in raw_jobs:
                    excluded, _ = is_excluded_low_value_company(
                        job.company, job.description or ""
                    )
                    if excluded:
                        continue
                    dom = (job.domain or "").strip().lower()
                    if is_synthetic_domain(dom):
                        comp_key = (job.company or "").strip().lower()
                        if comp_key in _board_names or (comp_key and comp_key[0].isdigit()):
                            continue
                        if comp_key not in resolved_cache:
                            resolved, _ = await resolve_company(job.company, fetcher=active_fetcher)
                            resolved_cache[comp_key] = resolved
                        if resolved_cache[comp_key]:
                            job = job.model_copy(update={"domain": resolved_cache[comp_key]})
                    clean_jobs.append(job)
                if clean_jobs:
                    persist_jobs(clean_jobs, run_settings, profile_id=profile_id)
                    stats.jobs_discovered += len(clean_jobs)
                    telemetry.emit(
                        "PERPETUAL",
                        f"discovery wave saved {len(clean_jobs)} qualified jobs",
                    )
            except Exception as exc:  # noqa: BLE001
                stats.errors += 1
                telemetry.emit("WARN", f"[perpetual] discovery wave error: {exc}")

        targets = _pick_companies_for_enrichment(
            run_settings, limit=max_enrich_per_cycle, recent_domains=recently_enriched
        )
        if not targets and recently_enriched:
            recently_enriched.clear()
            targets = _pick_companies_for_enrichment(run_settings, limit=max_enrich_per_cycle)

        for cid, comp, dom, role in targets:
            recently_enriched.add(dom)
            try:
                p_cnt, e_cnt = await _enrich_single_company(
                    run_settings,
                    active_fetcher,
                    active_search,
                    company_id=cid,
                    company=comp,
                    domain=dom,
                    role=role,
                    profile_id=profile_id,
                    use_llm=use_llm,
                    smtp_verify=smtp_verify,
                )
                stats.companies_enriched += 1
                stats.people_found += p_cnt
                stats.emails_verified += e_cnt
            except Exception as exc:  # noqa: BLE001
                stats.errors += 1
                telemetry.emit("WARN", f"[perpetual] enrich failed for {dom}: {exc}")
            if item_pause_s > 0:
                await asyncio.sleep(item_pause_s)

        if max_cycles > 0 and stats.cycles >= max_cycles:
            break
        if item_pause_s > 0:
            await asyncio.sleep(item_pause_s)

    return stats
