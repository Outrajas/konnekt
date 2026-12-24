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
from konnekt.site_ledger import ensure_schema as ensure_site_intel_schema
from konnekt.site_ledger import record_site_intel
from konnekt.sources.consolidated import (
    filter_bangalore_january,
    is_excluded_low_value_company,
)
from konnekt.sources.domains import is_synthetic_domain
from konnekt.sources.people import is_academic_email, is_student_or_intern_profile
from konnekt.sources.people_agent import find_people_agentic
from konnekt.sources.search import build_search_provider
from konnekt.stages.domains_resolve import resolve_company
from konnekt.stages.email_e2e import find_emails_for_person
from konnekt.stages.research import ResearchBudget, is_personal_email, research_company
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


_GARBAGE_COMPANY_NAMES: frozenset[str] = frozenset(
    {
        "work from home",
        "remote",
        "hybrid",
        "full time",
        "part time",
        "internship",
        "llm & genai",
        "operations & middle office",
    }
)


def _is_garbage_company_name(name: str) -> bool:
    low = " ".join((name or "").strip().lower().split())
    if not low or len(low) < 2:
        return True
    if low in _GARBAGE_COMPANY_NAMES:
        return True
    if low.endswith(
        (
            " jobs",
            " jobs in india",
            " opening",
            " openings",
            ", india",
            ", karnataka",
            ", maharashtra",
            ", delhi",
            ", telangana",
            ", tamil nadu",
        )
    ):
        return True
    if "," in low:
        city_tokens = {
            "hyderabad",
            "bengaluru",
            "bangalore",
            "mumbai",
            "delhi",
            "pune",
            "chennai",
            "noida",
            "gurgaon",
            "gurugram",
            "kolkata",
            "india",
        }
        parts = [p.strip() for p in low.split(",") if p.strip()]
        if parts and all(p in city_tokens for p in parts):
            return True
    return False


def _is_clean_email(email: str) -> bool:
    em = (email or "").strip().lower()
    if "@" not in em:
        return False
    if em.endswith(
        (
            ".png",
            ".jpg",
            ".jpeg",
            ".webp",
            ".svg",
            ".gif",
            ".js",
            ".mjs",
            ".css",
            ".woff",
            ".woff2",
            ".map",
            ".local",
            ".internal",
            ".invalid",
        )
    ):
        return False
    local, dom = em.split("@", 1)
    if dom in {
        "example.com",
        "example.org",
        "example.net",
        "example.test",
        "xyz.com",
        "test.com",
        "domain.com",
        "workemail.com",
        "acme.com",
    }:
        return False
    if "ingest.sentry.io" in dom or dom == "sentry.io":
        return False
    if local in {"you", "your.email", "abc", "example", "test", "jdoe", "jane.doe", "first.last"}:
        return False
    if is_academic_email(em):
        return False
    return True


def _pick_companies_for_enrichment(
    settings: Settings, *, limit: int = 8, recent_domains: set[str] | None = None
) -> list[tuple[int, str, str, str]]:
    """Select un-researched or least-recently-attempted real-domain companies from SQLite."""
    seen = {d.lower() for d in (recent_domains or set())}
    conn = connect(settings.db_path)
    try:
        init_schema(conn)
        ensure_site_intel_schema(conn)
        rows = conn.execute(
            """
            SELECT c.id, c.name, c.domain,
                   COALESCE(MAX(j.title), 'AI / ML Engineer') AS sample_role,
                   COALESCE(
                       MAX(
                           COALESCE(j.title, '') || ' '
                           || COALESCE(j.description, '') || ' '
                           || COALESCE(j.salary_raw, '')
                       ),
                       ''
                   ) AS pay_ctx,
                   COUNT(DISTINCT rr.id) AS research_runs,
                   COALESCE(MAX(rr.started_at), si.updated_at, '') AS last_attempted_at
            FROM company c
            LEFT JOIN job j ON j.company_id = c.id
            LEFT JOIN research_run rr ON rr.company_id = c.id
            LEFT JOIN site_intelligence si
              ON LOWER(si.domain) = LOWER(REPLACE(c.domain, 'www.', ''))
            WHERE c.domain IS NOT NULL AND c.domain != ''
            GROUP BY c.id, c.name, c.domain
            ORDER BY
                CASE WHEN COUNT(DISTINCT rr.id) = 0 AND si.domain IS NULL THEN 0 ELSE 1 END ASC,
                last_attempted_at ASC,
                c.id DESC
            LIMIT ?
            """,
            (limit * 6,),
        ).fetchall()
    finally:
        conn.close()

    selected: list[tuple[int, str, str, str]] = []
    for row in rows:
        dom = str(row["domain"] or "").strip().lower()
        name = str(row["name"] or "").strip()
        if not dom or is_synthetic_domain(dom) or dom in seen or _is_garbage_company_name(name):
            continue
        excluded, _ = is_excluded_low_value_company(name, str(row["pay_ctx"] or ""))
        if excluded:
            continue
        selected.append((int(row["id"]), name, dom, str(row["sample_role"] or "")))
        if len(selected) >= limit:
            break
    return selected


async def _persist_walk_results(
    settings: Settings,
    *,
    company_id: int,
    company: str,
    domain: str,
    profile_id: str,
    people: list[PersonCandidate],
    walk_res,
    r_res,
    smtp_verify: bool,
    deep_walk: bool,
    source_label: str = "perpetual_web",
) -> tuple[int, int]:
    """Persist discovered people, passive/SMTP-verified emails, and return counts."""
    filtered_people = [
        p for p in people if not is_student_or_intern_profile(p.title, p.snippet)
    ]
    persisted = _persist_people_rows(
        settings,
        company_id=company_id,
        people=filtered_people,
        profile_id=profile_id,
    )
    verified_count = 0
    direct_emails_by_person: dict[str, set[str]] = {}
    if walk_res:
        for pname, ems in (walk_res.emails_by_person or {}).items():
            direct_emails_by_person.setdefault(pname.strip().lower(), set()).update(
                e.strip().lower() for e in ems if _is_clean_email(e)
            )
    if r_res_emails := getattr(r_res, "emails", None):
        clean_dom = domain.strip().lower().removeprefix("www.")
        for raw_em in r_res_emails:
            em = raw_em.strip().lower()
            if not _is_clean_email(em):
                continue
            local = em.split("@", 1)[0]
            matched_name = ""
            for _pid, p_cand in persisted:
                toks = [t for t in p_cand.name.lower().split() if len(t) >= 3]
                if toks and any(t in local for t in toks):
                    matched_name = p_cand.name.strip().lower()
                    break
            if not matched_name and len(persisted) == 1 and em.endswith("@" + clean_dom):
                matched_name = persisted[0][1].name.strip().lower()
            if matched_name:
                direct_emails_by_person.setdefault(matched_name, set()).add(em)

    from konnekt.tools.passive_verify import passive_verify_email

    passive_cache: dict[str, object] = {}
    if not smtp_verify and persisted:
        for _pid, p_cand in persisted:
            for em in sorted(direct_emails_by_person.get(p_cand.name.strip().lower(), ())):
                if em not in passive_cache:
                    passive_cache[em] = await passive_verify_email(em)

    conn = connect(settings.db_path)
    try:
        init_schema(conn)
        for pid, p_cand in persisted:
            for em in sorted(direct_emails_by_person.get(p_cand.name.strip().lower(), ())):
                is_pers = is_personal_email(em)
                base_conf = 0.85 if is_pers else 0.90
                ver_method = "web_published"
                ver_verdict = "found_on_web" if is_pers else "send"
                ver_notes = f"found during {source_label}"
                if not smtp_verify and em in passive_cache:
                    pv = passive_cache[em]
                    base_conf = max(0.05, min(0.99, base_conf + pv.confidence_delta))
                    if pv.verdict == "no_mx":
                        ver_verdict = "kill"
                    elif pv.verdict == "verified_passive":
                        ver_method = "passive_mx_profile"
                        ver_verdict = "send"
                    ver_notes = f"passive:{pv.notes}"
                conn.execute(
                    "INSERT INTO email_candidate(person_id, email, source, "
                    "evidence_tier, found_on_web, catch_all_domain, verification_method, "
                    "verification_verdict, confidence, notes, created_at, profile_id) "
                    "VALUES (?, ?, ?, ?, 1, 0, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(person_id, email) DO UPDATE SET "
                    "found_on_web=1, "
                    "verification_method=excluded.verification_method, "
                    "verification_verdict=excluded.verification_verdict, "
                    "confidence=MAX(email_candidate.confidence, excluded.confidence), "
                    "notes=excluded.notes",
                    (
                        pid,
                        em,
                        source_label,
                        "B" if is_pers else "A",
                        ver_method,
                        ver_verdict,
                        base_conf,
                        ver_notes,
                        clock.utcnow_iso(),
                        profile_id,
                    ),
                )
                verified_count += 1
        if persisted and smtp_verify:
            for pid, _p in persisted[: (10 if deep_walk else 5)]:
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
                for cand in cands[: (8 if deep_walk else 4)]:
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
    deep_walk: bool = False,
) -> tuple[int, int]:
    """Run open-web Google/Bing/DDG search + agentic walk + research + passive/MX verification."""
    telemetry.emit("PERPETUAL", f"enriching {company} ({domain})")
    info_hits = await _run_dorks(
        search_provider, _dork_queries(company, domain), limit=6 if deep_walk else 5
    )
    info_urls = [h["url"] for h in info_hits]

    people: list[PersonCandidate] = []
    try:
        walk_res = await find_people_agentic(
            company=company,
            start_url=f"https://{domain}" if deep_walk else f"https://{domain}/about",
            max_pages=10 if deep_walk else 8,
            max_tokens=36_000 if deep_walk else 30_000,
            llm_client=None if use_llm else False,
            fetcher=fetcher,
            db_path=settings.db_path,
            prefer_headed=False,
            allow_third_party=True,
            deep_walk=deep_walk,
            seed_urls=info_urls[:8] if deep_walk else None,
        )
        people.extend(walk_res.people)
    except Exception as exc:  # noqa: BLE001
        telemetry.emit("WARN", f"[perpetual] walk error on {domain}: {exc}")
        walk_res = None

    has_walk_personal = bool(
        walk_res
        and any(is_personal_email(em) for ems in walk_res.emails_by_person.values() for em in ems)
    )
    r_res = None
    if deep_walk or not people or not has_walk_personal:
        try:
            r_res = await research_company(
                settings,
                company,
                domain,
                role=role,
                profile_id=profile_id,
                budget=ResearchBudget(
                    max_queries=12 if deep_walk else 8,
                    max_hits=100 if deep_walk else 60,
                    max_fetches=24 if deep_walk else 16,
                    max_llm_tokens=(36_000 if deep_walk else 24_000) if use_llm else 0,
                    wall_clock_seconds=240 if deep_walk else 150,
                ),
                llm_client=None if use_llm else False,
                fetcher=fetcher,
                search_provider=search_provider,
                deep_walk=deep_walk,
                skip_inner_walk=True,
            )
            for rp in r_res.people:
                if not any(existing.name.lower() == rp.name.lower() for existing in people):
                    people.append(rp)
        except Exception as exc:  # noqa: BLE001
            telemetry.emit("WARN", f"[perpetual] web research error on {domain}: {exc}")

    record_site_intel(
        settings.db_path,
        domain_or_url=domain,
        html="<div>" + " ".join(info_urls) + "</div>" if info_urls else "",
        people_path=(
            urlsplit(walk_res.pages[0].url).path if walk_res and walk_res.pages else "/about"
        ),
        tier=1,
        link_hints=info_urls[: (12 if deep_walk else 8)],
        notes=f"{'deep_walk' if deep_walk else 'perpetual_enrich'} dorks={len(info_urls)}",
    )

    return await _persist_walk_results(
        settings,
        company_id=company_id,
        company=company,
        domain=domain,
        profile_id=profile_id,
        people=people,
        walk_res=walk_res,
        r_res=r_res,
        smtp_verify=smtp_verify,
        deep_walk=deep_walk,
        source_label="perpetual_web",
    )


async def _enrich_company_hr_personal(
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
    """Targeted fast HR + personal email LLM walk leveraging existing company tree."""
    telemetry.emit("PERPETUAL", f"[hr-walk] targeting HR/personal emails for {company} ({domain})")
    r_res = await research_company(
        settings,
        company,
        domain,
        role=role,
        profile_id=profile_id,
        budget=ResearchBudget(
            max_queries=5,
            max_hits=45,
            max_fetches=8,
            max_llm_tokens=16_000 if use_llm else 0,
            wall_clock_seconds=90,
        ),
        llm_client=None if use_llm else False,
        fetcher=fetcher,
        search_provider=search_provider,
        deep_walk=False,
        skip_inner_walk=False,
        hr_focus=True,
    )
    return await _persist_walk_results(
        settings,
        company_id=company_id,
        company=company,
        domain=domain,
        profile_id=profile_id,
        people=r_res.people,
        walk_res=None,
        r_res=r_res,
        smtp_verify=smtp_verify,
        deep_walk=False,
        source_label="hr_walk",
    )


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
    max_log_lines: int = 5000,
    max_consecutive_failures: int = 50,
    use_llm: bool = True,
    smtp_verify: bool = False,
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
    consecutive_failures = 0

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
                    if _is_garbage_company_name(job.company):
                        continue
                    excluded, _ = is_excluded_low_value_company(
                        job.company, f"{job.title} {job.description or ''}".strip()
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

        if max_log_lines > 0 and telemetry.get_line_count() >= max_log_lines:
            telemetry.emit(
                "PERPETUAL",
                f"[perpetual] stopping cleanly after discovery at {telemetry.get_line_count()} "
                f"log lines (limit={max_log_lines})",
            )
            return stats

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
                if p_cnt == 0 and e_cnt == 0:
                    consecutive_failures += 1
                else:
                    consecutive_failures = 0
            except Exception as exc:  # noqa: BLE001
                stats.errors += 1
                consecutive_failures += 1
                telemetry.emit("WARN", f"[perpetual] enrich failed for {dom}: {exc}")
            if max_consecutive_failures > 0 and consecutive_failures > max_consecutive_failures:
                telemetry.emit(
                    "WARN",
                    f"[perpetual] stopping: {consecutive_failures} consecutive "
                    f"denials/failures (> {max_consecutive_failures})",
                )
                return stats
            if max_log_lines > 0 and telemetry.get_line_count() >= max_log_lines:
                telemetry.emit(
                    "PERPETUAL",
                    f"[perpetual] stopping cleanly at {telemetry.get_line_count()} "
                    f"log lines (limit={max_log_lines})",
                )
                return stats
            if item_pause_s > 0:
                await asyncio.sleep(item_pause_s)

        if max_cycles > 0 and stats.cycles >= max_cycles:
            break
        if item_pause_s > 0:
            await asyncio.sleep(item_pause_s)

    return stats


def _pick_all_companies_for_deep_walk(
    settings: Settings, *, done_domains: set[str] | None = None
) -> list[tuple[int, str, str, str]]:
    """Return all valid real-domain companies ordered for deep revisit, skipping >2 personal."""
    done = {d.strip().lower() for d in (done_domains or set()) if d.strip()}
    conn = connect(settings.db_path)
    try:
        init_schema(conn)
        ensure_site_intel_schema(conn)
        rows = conn.execute(
            """
            SELECT c.id, c.name, c.domain,
                   COALESCE(MAX(j.title), 'AI / ML Engineer') AS sample_role,
                   COALESCE(
                       MAX(
                           COALESCE(j.title, '') || ' '
                           || COALESCE(j.description, '') || ' '
                           || COALESCE(j.salary_raw, '')
                       ),
                       ''
                   ) AS pay_ctx,
                   CASE
                       WHEN si.domain IS NOT NULL OR COUNT(DISTINCT rr.id) > 0 THEN 0
                       ELSE 1
                   END AS prio
            FROM company c
            LEFT JOIN job j ON j.company_id = c.id
            LEFT JOIN research_run rr ON rr.company_id = c.id
            LEFT JOIN site_intelligence si
              ON LOWER(si.domain) = LOWER(REPLACE(c.domain, 'www.', ''))
            WHERE c.domain IS NOT NULL AND c.domain != ''
            GROUP BY c.id, c.name, c.domain
            ORDER BY prio ASC, c.id ASC
            """
        ).fetchall()
        email_rows = conn.execute(
            """
            SELECT p.company_id, ec.email, ec.evidence_tier,
                   ec.verification_verdict, ec.found_on_web
            FROM email_candidate ec
            JOIN person p ON p.id = ec.person_id
            WHERE p.company_id IS NOT NULL
            """
        ).fetchall()
    finally:
        conn.close()

    personal_by_company: dict[int, set[str]] = {}
    for er in email_rows:
        em = str(er["email"] or "").strip().lower()
        if is_personal_email(em) and (
            int(er["found_on_web"] or 0) == 1
            or str(er["verification_verdict"] or "") == "send"
            or str(er["evidence_tier"] or "") in ("A", "B")
        ):
            personal_by_company.setdefault(int(er["company_id"]), set()).add(em)

    selected: list[tuple[int, str, str, str]] = []
    seen_doms: set[str] = set()
    for row in rows:
        cid = int(row["id"])
        if len(personal_by_company.get(cid, ())) > 2:
            continue
        dom = str(row["domain"] or "").strip().lower()
        name = str(row["name"] or "").strip()
        if (
            not dom
            or dom in done
            or dom in seen_doms
            or is_synthetic_domain(dom)
            or _is_garbage_company_name(name)
        ):
            continue
        excluded, _ = is_excluded_low_value_company(name, str(row["pay_ctx"] or ""))
        if excluded:
            continue
        seen_doms.add(dom)
        selected.append((cid, name, dom, str(row["sample_role"] or "")))
    return selected


async def run_deep_walk_all(
    settings: Settings,
    *,
    profile_id: str = "ai_ml",
    use_llm: bool = True,
    smtp_verify: bool = False,
    refresh_proxies: bool = True,
    fresh: bool = False,
    max_companies: int = 0,
    item_pause_s: float = 2.0,
    fetcher: Fetcher | None = None,
    search_provider=None,
) -> PerpetualStats:
    """Re-walk all real company websites with doubled limits and ledger heuristics."""
    run_settings = settings.model_copy(
        update={"rolling_budget": True, "smtp_send_enabled": False}
    )
    active_fetcher = fetcher or Fetcher(run_settings)
    if search_provider is None:
        _, active_search = build_search_provider(run_settings, fetcher=active_fetcher)
    else:
        active_search = search_provider

    checkpoint_path = run_settings.output_dir / "deep_walk_done_domains.txt"
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    if fresh and checkpoint_path.exists():
        checkpoint_path.unlink()

    done_domains: set[str] = set()
    if checkpoint_path.exists():
        done_domains = {
            line.strip().lower()
            for line in checkpoint_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            if line.strip()
        }

    targets = _pick_all_companies_for_deep_walk(run_settings, done_domains=done_domains)
    if max_companies > 0:
        targets = targets[:max_companies]

    total = len(targets)
    telemetry.emit(
        "PERPETUAL",
        f"[deep-walk] starting over {total} websites "
        f"(already checkpointed={len(done_domains)}, use_llm={use_llm})",
    )
    stats = PerpetualStats(cycles=1)

    if refresh_proxies and (active_fetcher.pool is None or len(active_fetcher.pool) == 0):
        proxy_out = run_settings.proxy_file or settings.data_dir / "proxies.txt"
        try:
            kept = await refresh_free_proxies(proxy_out)
            if kept:
                active_fetcher.reload_proxies()
                stats.proxies_refreshed += 1
        except Exception as exc:  # noqa: BLE001
            telemetry.emit("WARN", f"[deep-walk] proxy refresh failed: {exc}")

    for idx, (cid, comp, dom, role) in enumerate(targets, start=1):
        if idx > 1 and idx % 20 == 1 and refresh_proxies:
            proxy_out = run_settings.proxy_file or settings.data_dir / "proxies.txt"
            try:
                kept = await refresh_free_proxies(proxy_out)
                if kept:
                    active_fetcher.reload_proxies()
                    stats.proxies_refreshed += 1
            except Exception as exc:  # noqa: BLE001
                telemetry.emit("WARN", f"[deep-walk] proxy refresh failed: {exc}")

        telemetry.emit("PERPETUAL", f"[deep-walk {idx}/{total}] {comp} ({dom})")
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
                deep_walk=True,
            )
            stats.companies_enriched += 1
            stats.people_found += p_cnt
            stats.emails_verified += e_cnt
        except Exception as exc:  # noqa: BLE001
            stats.errors += 1
            telemetry.emit("WARN", f"[deep-walk] failed on {dom}: {exc}")

        with checkpoint_path.open("a", encoding="utf-8") as fh:
            fh.write(dom + "\n")

        if item_pause_s > 0:
            await asyncio.sleep(item_pause_s)

    return stats


def _pick_companies_missing_hr_mail(
    settings: Settings, *, done_domains: set[str] | None = None
) -> list[tuple[int, str, str, str]]:
    """Select valid companies with no web/verified HR mail, prioritizing existing trees."""
    done = {d.strip().lower() for d in (done_domains or set()) if d.strip()}
    conn = connect(settings.db_path)
    try:
        init_schema(conn)
        ensure_site_intel_schema(conn)
        rows = conn.execute(
            """
            SELECT c.id, c.name, c.domain,
                   COALESCE(MAX(j.title), 'AI / ML Engineer') AS sample_role,
                   COALESCE(
                       MAX(
                           COALESCE(j.title, '') || ' '
                           || COALESCE(j.description, '') || ' '
                           || COALESCE(j.salary_raw, '')
                       ),
                       ''
                   ) AS pay_ctx,
                   COUNT(DISTINCT p.id) AS tree_people,
                   CASE
                       WHEN si.domain IS NOT NULL OR dp.domain IS NOT NULL THEN 1
                       ELSE 0
                   END AS has_intel
            FROM company c
            LEFT JOIN job j ON j.company_id = c.id
            LEFT JOIN person p ON p.company_id = c.id
            LEFT JOIN site_intelligence si
              ON LOWER(si.domain) = LOWER(REPLACE(c.domain, 'www.', ''))
            LEFT JOIN domain_pattern dp
              ON LOWER(dp.domain) = LOWER(REPLACE(c.domain, 'www.', ''))
            WHERE c.domain IS NOT NULL AND length(trim(c.domain)) > 0
            GROUP BY c.id, c.name, c.domain
            ORDER BY
                CASE WHEN COUNT(DISTINCT p.id) > 0 OR has_intel = 1 THEN 0 ELSE 1 END ASC,
                COUNT(DISTINCT p.id) DESC,
                c.id ASC
            """
        ).fetchall()
        hr_cids = {
            int(r[0])
            for r in conn.execute(
                """
                SELECT DISTINCT p.company_id
                FROM person p
                JOIN email_candidate ec ON ec.person_id = p.id
                WHERE p.company_id IS NOT NULL
                  AND (ec.found_on_web = 1 OR ec.verification_verdict = 'send')
                  AND (
                    LOWER(COALESCE(p.title, '')) LIKE '%hr%'
                    OR LOWER(COALESCE(p.title, '')) LIKE '%human resource%'
                    OR LOWER(COALESCE(p.title, '')) LIKE '%recruit%'
                    OR LOWER(COALESCE(p.title, '')) LIKE '%talent%'
                    OR LOWER(COALESCE(p.title, '')) LIKE '%people%'
                    OR LOWER(COALESCE(p.title, '')) LIKE '%hiring%'
                    OR LOWER(COALESCE(ec.email, '')) LIKE 'hr@%'
                    OR LOWER(COALESCE(ec.email, '')) LIKE 'talent@%'
                    OR LOWER(COALESCE(ec.email, '')) LIKE 'recruit%@%'
                    OR LOWER(COALESCE(ec.email, '')) LIKE 'careers@%'
                    OR LOWER(COALESCE(ec.email, '')) LIKE 'jobs@%'
                    OR LOWER(COALESCE(ec.email, '')) LIKE 'people@%'
                  )
                """
            ).fetchall()
        }
    finally:
        conn.close()

    selected: list[tuple[int, str, str, str]] = []
    seen_doms: set[str] = set()
    for row in rows:
        cid = int(row["id"])
        if cid in hr_cids:
            continue
        dom = str(row["domain"] or "").strip().lower()
        name = str(row["name"] or "").strip()
        if (
            not dom
            or dom in done
            or dom in seen_doms
            or is_synthetic_domain(dom)
            or _is_garbage_company_name(name)
        ):
            continue
        excluded, _ = is_excluded_low_value_company(name, str(row["pay_ctx"] or ""))
        if excluded:
            continue
        seen_doms.add(dom)
        selected.append((cid, name, dom, str(row["sample_role"] or "")))
    return selected


async def run_hr_walk_all(
    settings: Settings,
    *,
    profile_id: str = "ai_ml",
    use_llm: bool = True,
    smtp_verify: bool = False,
    refresh_proxies: bool = True,
    fresh: bool = False,
    max_companies: int = 0,
    item_pause_s: float = 1.0,
    fetcher: Fetcher | None = None,
    search_provider=None,
) -> PerpetualStats:
    """Walk companies missing HR/recruiter emails using existing tree + personal-email LLM walk."""
    run_settings = settings.model_copy(
        update={"rolling_budget": True, "smtp_send_enabled": False}
    )
    active_fetcher = fetcher or Fetcher(run_settings)
    if search_provider is None:
        _, active_search = build_search_provider(run_settings, fetcher=active_fetcher)
    else:
        active_search = search_provider

    checkpoint_path = run_settings.output_dir / "hr_walk_done_domains.txt"
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    if fresh and checkpoint_path.exists():
        checkpoint_path.unlink()

    done_domains: set[str] = set()
    if checkpoint_path.exists():
        done_domains = {
            line.strip().lower()
            for line in checkpoint_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            if line.strip()
        }

    targets = _pick_companies_missing_hr_mail(run_settings, done_domains=done_domains)
    if max_companies > 0:
        targets = targets[:max_companies]

    total = len(targets)
    telemetry.emit(
        "PERPETUAL",
        f"[hr-walk] targeting {total} companies missing HR mail "
        f"(checkpointed={len(done_domains)}, use_llm={use_llm})",
    )
    stats = PerpetualStats(cycles=1)

    if refresh_proxies and (active_fetcher.pool is None or len(active_fetcher.pool) == 0):
        proxy_out = run_settings.proxy_file or settings.data_dir / "proxies.txt"
        try:
            kept = await refresh_free_proxies(proxy_out)
            if kept:
                active_fetcher.reload_proxies()
                stats.proxies_refreshed += 1
        except Exception as exc:  # noqa: BLE001
            telemetry.emit("WARN", f"[hr-walk] proxy refresh failed: {exc}")

    for idx, (cid, comp, dom, role) in enumerate(targets, start=1):
        telemetry.emit("PERPETUAL", f"[hr-walk {idx}/{total}] {comp} ({dom})")
        try:
            p_cnt, e_cnt = await _enrich_company_hr_personal(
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
            telemetry.emit("WARN", f"[hr-walk] failed on {dom}: {exc}")

        with checkpoint_path.open("a", encoding="utf-8") as fh:
            fh.write(dom + "\n")

        if item_pause_s > 0:
            await asyncio.sleep(item_pause_s)

    return stats
