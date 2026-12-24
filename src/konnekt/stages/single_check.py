"""Step-wise single-company pipeline quality check & verification runner.

Executes a bounded, observable, single-company verification pass through all
pipeline stages without sending any emails:
  1. Preliminary discovery: scrape configured boards + Google/web dorking +
     Bangalore/Jan and WITCH/<30K filters, picking 1 target company.
  2. Controlled monitored visit: check policy/site-ledger gates, then visit the
     target site (using headed Tier-3 browser when enabled) and enrich job intel.
  3. Agentic walk & informational surface discovery: discover people, team/about/
     engineering/GitHub/LinkedIn surfaces, and DOM selectors via bounded walk.
  4. Deterministic storage & replay verification: persist learned paths, selectors,
     link hints, JS architecture, and email patterns to site_intelligence +
     domain_pattern so future runs use deterministic fast-paths.
  5. Email generation & MX/SMTP verification: generate pattern candidates, run
     non-sending SMTP RCPT TO verification, score, and report exact verdicts.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from konnekt import clock, telemetry
from konnekt.config import Settings
from konnekt.db import connect, init_schema
from konnekt.job_enrich import enrich_job_from_web
from konnekt.job_persist import persist_jobs
from konnekt.job_reputation import compute_company_reputation
from konnekt.models import Contact, EmailCandidate, Job, PersonCandidate, VerificationVerdict
from konnekt.scoring import evidence_tier, is_sendable, score
from konnekt.site_ledger import (
    SiteIntel,
    lookup_site_intel,
    record_site_intel,
    retrieve_rag_context,
)
from konnekt.sources.consolidated import (
    _BOARD_OR_AGGREGATOR_HOSTS,
    filter_bangalore_january,
    is_excluded_low_value_company,
)
from konnekt.sources.domains import is_synthetic_domain
from konnekt.sources.people_agent import find_people_agentic
from konnekt.sources.search import build_search_provider
from konnekt.stages.domains_resolve import resolve_company
from konnekt.stages.draft_e2e import generate_draft_for_person
from konnekt.stages.email_e2e import _row_to_contact, find_emails_for_person
from konnekt.stages.people_e2e import _split_name, find_people_via_search, load_domain_overrides
from konnekt.tools.email_patterns import infer_pattern
from konnekt.tools.smtp_verify import verify_candidates
from konnekt.web.errors import FetchError
from konnekt.web.fetcher import Fetcher
from konnekt.web.policy import DomainPolicy
from konnekt.web.tiers import browser as browser_mod

log = logging.getLogger(__name__)


@dataclass
class StepStatus:
    step: str
    status: str  # PASS | WARN | FAIL
    summary: str
    details: dict[str, object] = field(default_factory=dict)


@dataclass
class VerifiedEmailSummary:
    person: str
    email: str
    tier: str
    confidence: float
    verdict: str
    method: str
    notes: str = ""


@dataclass
class StealthHealthReport:
    requests_observed: int = 0
    browser_headed_navigations: int = 0
    rate_limit_waits: int = 0
    rate_limit_blocks: int = 0
    bot_flags: int = 0
    proxies_active: int = 0
    proxy_rotations: int = 0
    flagged_events: list[str] = field(default_factory=list)


@dataclass
class SingleCheckResult:
    ok: bool
    company: str = ""
    domain: str = ""
    job_title: str = ""
    job_url: str = ""
    steps: list[StepStatus] = field(default_factory=list)
    known_info_urls: list[str] = field(default_factory=list)
    people_found: list[PersonCandidate] = field(default_factory=list)
    emails_verified: list[VerifiedEmailSummary] = field(default_factory=list)
    site_intel: SiteIntel | None = None
    stealth_health: StealthHealthReport = field(default_factory=StealthHealthReport)
    draft_subject: str = ""
    draft_body: str = ""


def _dork_queries(company: str | None = None, domain: str | None = None) -> list[str]:
    if company and domain:
        return [
            (
                f'site:{domain} '
                "(about OR team OR leadership OR people OR careers "
                "OR engineering OR tech OR founders)"
            ),
            f'site:github.com "{company}"',
            f'site:linkedin.com/company "{company}"',
            (
                f'"{company}" '
                "(site:medium.com OR site:substack.com OR site:huggingface.co "
                "OR site:wellfound.com/company)"
            ),
        ]
    return [
        (
            'site:linkedin.com/jobs ("Bangalore" OR "Bengaluru" OR "Remote") '
            '("AI" OR "Machine Learning") intern'
        ),
        (
            'site:boards.greenhouse.io OR site:jobs.lever.co OR site:jobs.ashbyhq.com '
            '("Bangalore" OR "Bengaluru" OR "Remote") ("AI" OR "ML")'
        ),
        '"Bangalore" OR "Bengaluru" OR "Remote" "AI" "intern" careers',
    ]


def _pick_single_job(
    candidates: list[Job],
    *,
    overrides: dict[str, str],
    target_company: str | None = None,
    target_domain: str | None = None,
) -> tuple[Job | None, int]:
    """Filter out WITCH/low-stipend jobs and pick the strongest single-company candidate."""
    filtered: list[Job] = []
    excluded_count = 0
    for job in candidates:
        excluded, _ = is_excluded_low_value_company(
            job.company, f"{job.title} {job.description or ''}".strip()
        )
        if excluded:
            excluded_count += 1
            continue
        mapped = overrides.get((job.domain or "").lower()) or overrides.get(
            (job.company or "").lower()
        )
        if mapped and is_synthetic_domain(job.domain or ""):
            job = job.model_copy(update={"domain": mapped})
        filtered.append(job)

    if target_domain:
        dom = target_domain.strip().lower()
        for job in filtered:
            if (job.domain or "").strip().lower() == dom:
                return job, excluded_count
        name = target_company or dom.split(".")[0].title()
        return (
            Job(
                company=name,
                domain=dom,
                title="AI / ML Intern",
                url=f"https://{dom}/careers",
                location="Bengaluru",
                employment_type="Internship",
                description=f"Monitored career discovery for {name} ({dom}) in Bengaluru.",
                source="single-check-override",
                seniority="intern",
            ),
            excluded_count,
        )

    if target_company:
        low = target_company.strip().lower()
        for job in filtered:
            if low in (job.company or "").lower():
                return job, excluded_count

    # Prefer real non-synthetic domains with Bangalore/AI keywords first.
    def _rank(j: Job) -> tuple[int, int, float]:
        real = 0 if is_synthetic_domain(j.domain or "") else 1
        blr = 1 if any(k in (j.location or "").lower() for k in ("bangalore", "bengaluru")) else 0
        return (real, blr, float(j.match_score or 0.0))

    if not filtered:
        return None, excluded_count
    filtered.sort(key=_rank, reverse=True)
    return filtered[0], excluded_count


async def _run_dorks(provider, queries: list[str], *, limit: int = 5) -> list[dict[str, str]]:
    hits: list[dict[str, str]] = []
    seen: set[str] = set()
    for q in queries:
        telemetry.emit("SEARCH", f"dork -> {q}")
        try:
            res = (await provider.search(q))[:limit]
        except Exception as exc:  # noqa: BLE001
            telemetry.emit("WARN", f"search error for {q!r}: {exc}")
            continue
        for item in res:
            url = (getattr(item, "url", "") or "").strip()
            if not url or url in seen:
                continue
            seen.add(url)
            hits.append(
                {
                    "url": url,
                    "title": (getattr(item, "title", "") or "").strip(),
                    "snippet": (getattr(item, "snippet", "") or "").strip(),
                    "query": q,
                }
            )
    return hits


def _persist_people_rows(
    settings: Settings,
    *,
    company_id: int,
    people: list[PersonCandidate],
    profile_id: str,
) -> list[tuple[int, PersonCandidate]]:
    if not people:
        return []
    now = clock.utcnow_iso()
    conn = connect(settings.db_path)
    out: list[tuple[int, PersonCandidate]] = []
    try:
        init_schema(conn)
        for p in people:
            first, last = _split_name(p.name)
            if not first and not last:
                continue
            row = conn.execute(
                "SELECT id FROM person WHERE company_id=? AND lower(first_name)=lower(?) "
                "AND lower(last_name)=lower(?)",
                (company_id, first, last),
            ).fetchone()
            if row is not None:
                pid = int(row["id"])
            else:
                cur = conn.execute(
                    "INSERT INTO person(company_id, first_name, last_name, title, "
                    "role_class, status, created_at, updated_at, profile_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        company_id,
                        first,
                        last,
                        (p.title or "")[:200],
                        "engineering" if "eng" in (p.title or "").lower() else "other",
                        "new",
                        now,
                        now,
                        profile_id,
                    ),
                )
                pid = int(cur.lastrowid)
            if p.snippet or p.url:
                ev_val = f"{p.snippet} | {p.url}".strip(" |")[:500]
                exists = conn.execute(
                    "SELECT 1 FROM evidence WHERE person_id=? AND value=?",
                    (pid, ev_val),
                ).fetchone()
                if exists is None and ev_val:
                    conn.execute(
                        "INSERT INTO evidence(person_id, company_id, kind, value, "
                        "professional, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (pid, company_id, "professional_intel", ev_val, 1, now),
                    )
            out.append((pid, p))
        conn.commit()
    finally:
        conn.close()
    return out


async def run_single_check(
    settings: Settings,
    *,
    profile_id: str = "ai_ml",
    target_company: str | None = None,
    target_domain: str | None = None,
    boards: list[str] | None = None,
    bangalore: bool = True,
    jan_start: bool = True,
    smtp_verify: bool = True,
    dry_run: bool = False,
    use_llm: bool = True,
    fetcher=None,
    search_provider=None,
    board_discover_fn: Callable[[list[str]], Awaitable[list[Job]]] | None = None,
    mx_resolver=None,
    probe_fn=None,
) -> SingleCheckResult:
    """Execute the 5-stage single-company pipeline verification check."""
    result = SingleCheckResult(ok=False)
    owns_fetcher = fetcher is None
    active_fetcher = fetcher or Fetcher(settings)
    if search_provider is not None:
        active_search = search_provider
    else:
        _, active_search = build_search_provider(settings, fetcher=active_fetcher)
    overrides = load_domain_overrides()

    health = result.stealth_health
    pool_obj = getattr(active_fetcher, "pool", None)
    health.proxies_active = len(pool_obj) if pool_obj is not None else 0

    def _telemetry_watcher(tag: str, message: str, _fields: dict[str, object]) -> None:
        low = message.lower()
        if tag in ("FETCH", "BROWSER", "SEARCH", "TIER2", "TIER3"):
            health.requests_observed += 1
        if tag == "PROXY" and "rotating" in low:
            health.proxy_rotations += 1
        if tag == "BROWSER" and "navigating" in low:
            health.browser_headed_navigations += 1
        if tag == "BUDGET" and "pacing" in low:
            health.rate_limit_waits += 1
        if tag in ("BLOCKED", "WARN", "ERROR") and any(
            k in low for k in ("429", "rate_limited", "rate-limit", "budgetexhausted")
        ):
            health.rate_limit_blocks += 1
            health.flagged_events.append(f"{tag}: {message[:140]}")
        if tag in ("BLOCKED", "WARN") and any(
            k in low
            for k in (
                "challenge",
                "captcha",
                "bot",
                "403",
                "blocked",
                "login wall",
                "unusual traffic",
            )
        ):
            health.bot_flags += 1
            health.flagged_events.append(f"{tag}: {message[:140]}")

    telemetry.register_listener(_telemetry_watcher)
    try:
        # ── Step 1: Preliminary all-board scrape + Google/web dorking ─────
        telemetry.emit("STAGE", "Step 1/5: Preliminary discovery (boards + web dorking)")
        board_jobs: list[Job] = []
        if board_discover_fn is not None and not target_domain:
            try:
                board_jobs = await board_discover_fn(boards or ["all"])
            except Exception as exc:  # noqa: BLE001
                telemetry.emit("WARN", f"board discovery partial error: {exc}")

        if bangalore or jan_start:
            filtered_board_jobs = filter_bangalore_january(
                board_jobs, bangalore_only=bangalore, entry_only=True
            )
            if filtered_board_jobs:
                board_jobs = filtered_board_jobs

        dork_hits = await _run_dorks(active_search, _dork_queries(), limit=4)
        for hit in dork_hits:
            host = (urlsplit(hit["url"]).hostname or "").lower().removeprefix("www.")
            if not host:
                continue
            comp = hit["title"].split("|")[0].split("-")[0].strip()[:80] or host
            is_board = host in _BOARD_OR_AGGREGATOR_HOSTS or any(
                host.endswith("." + b) for b in _BOARD_OR_AGGREGATOR_HOSTS
            )
            dom = (
                "".join(ch if ch.isalnum() else "-" for ch in comp.lower()).strip("-")
                + ".consolidated"
                if is_board
                else host
            )
            board_jobs.append(
                Job(
                    company=comp,
                    domain=dom,
                    title=hit["title"][:180] or "AI/ML Role",
                    url=hit["url"],
                    location="Bengaluru" if bangalore else "India",
                    employment_type="Internship",
                    description=hit["snippet"][:1000],
                    source="dork-search",
                    seniority="intern",
                )
            )

        chosen_job, excluded_cnt = _pick_single_job(
            board_jobs,
            overrides=overrides,
            target_company=target_company,
            target_domain=target_domain,
        )

        # Resolve synthetic board domain on the top chosen job if needed.
        if chosen_job is not None and is_synthetic_domain(chosen_job.domain or "") and not dry_run:
            resolved_dom, _reason = await resolve_company(
                chosen_job.company, fetcher=active_fetcher
            )
            if resolved_dom:
                chosen_job = chosen_job.model_copy(update={"domain": resolved_dom})

        if chosen_job is None or is_synthetic_domain(chosen_job.domain or ""):
            result.steps.append(
                StepStatus(
                    step="1. Preliminary Discovery",
                    status="WARN" if chosen_job else "FAIL",
                    summary=(
                        f"Scanned {len(board_jobs)} jobs + {len(dork_hits)} dork hits "
                        f"(filtered {excluded_cnt} services/low-pay); "
                        "no unblocked real-domain match"
                    ),
                )
            )
            if chosen_job is None:
                return result

        url_map, _ = persist_jobs([chosen_job], settings, profile_id=profile_id)
        job_id = url_map.get(chosen_job.url)
        conn = connect(settings.db_path)
        try:
            init_schema(conn)
            c_row = conn.execute(
                "SELECT id FROM company WHERE domain=?", (chosen_job.domain.lower(),)
            ).fetchone()
            company_id = int(c_row["id"]) if c_row else None
        finally:
            conn.close()

        result.company = chosen_job.company
        result.domain = chosen_job.domain.lower()
        result.job_title = chosen_job.title
        result.job_url = chosen_job.url
        result.steps.append(
            StepStatus(
                step="1. Preliminary Discovery",
                status="PASS",
                summary=(
                    f"Picked 1 target: {result.company} ({result.domain}) | "
                    f"{len(board_jobs)} candidates, {len(dork_hits)} dorks, "
                    f"{excluded_cnt} WITCH/low-pay filtered"
                ),
            )
        )

        # ── Step 2: Controlled monitored website visit ────────────────────
        telemetry.emit("STAGE", f"Step 2/5: Controlled monitored visit -> {result.domain}")
        prior_intel = lookup_site_intel(settings.db_path, result.domain)
        policy = DomainPolicy.load(settings.domain_policy_path, settings)
        rule = policy.resolve(result.domain)
        paused = await active_fetcher.budget.is_paused(policy.budget_key(result.domain))
        monitored_html = ""
        monitored_url = chosen_job.url if chosen_job.url.startswith("http") else f"https://{result.domain}"
        visit_tier = (
            3
            if (
                settings.browser_enabled
                and settings.browser_headed
                and rule.allow_browser
                and rule.max_tier >= 3
                and not dry_run
            )
            else 1
        )
        if not rule.enabled or paused:
            result.steps.append(
                StepStatus(
                    step="2. Monitored Website",
                    status="WARN",
                    summary=f"Skipped controlled fetch (enabled={rule.enabled}, paused={paused})",
                )
            )
        elif not dry_run:
            company_root = f"https://{result.domain}"
            company_careers = f"https://{result.domain}/careers"
            visit_targets = [company_careers, company_root]
            if monitored_url.startswith("http") and monitored_url not in visit_targets:
                visit_targets.append(monitored_url)
            loaded_urls: list[str] = []
            for vurl in dict.fromkeys(visit_targets):
                try:
                    use_headed_now = visit_tier == 3 and not loaded_urls
                    resp = await active_fetcher.fetch(
                        vurl,
                        min_tier=visit_tier if use_headed_now else 1,
                        use_cache=not use_headed_now,
                        purpose="job",
                        pause_on_block=False,
                    )
                    monitored_html = monitored_html or resp.html
                    loaded_urls.append(f"{resp.final_url} [T{resp.tier}]")
                    record_site_intel(
                        settings.db_path,
                        domain_or_url=resp.final_url,
                        html=resp.html,
                        job_path=urlsplit(resp.final_url).path or "/",
                        tier=resp.tier,
                        notes="single_check_monitored_visit",
                    )
                except FetchError as exc:
                    telemetry.emit("WARN", f"monitored fetch skipped for {vurl}: {exc}")
            if job_id is not None:
                await enrich_job_from_web(job_id, settings, fetcher=active_fetcher)
            compute_company_reputation(result.domain, settings)
            result.steps.append(
                StepStatus(
                    step="2. Monitored Website",
                    status="PASS" if loaded_urls else "WARN",
                    summary=(
                        f"Prior ledger={'hit' if prior_intel else 'new'}; "
                        f"visited {len(loaded_urls)} controlled URL(s) "
                        f"(headed_tier={visit_tier})"
                    ),
                )
            )
        else:
            result.steps.append(
                StepStatus(
                    step="2. Monitored Website",
                    status="PASS",
                    summary=f"Dry-run controlled check passed (prior_intel={bool(prior_intel)})",
                )
            )

        # ── Step 3: Agentic enrichment & informational surface discovery ──
        telemetry.emit(
            "STAGE",
            f"Step 3/5: Agentic walk + info surface discovery -> {result.domain}",
        )
        info_hits = await _run_dorks(
            active_search, _dork_queries(result.company, result.domain), limit=4
        )
        known_urls = [h["url"] for h in info_hits]

        walk_res = None
        if not dry_run:
            walk_res = await find_people_agentic(
                company=result.company,
                start_url=f"https://{result.domain}/about",
                max_pages=4,
                max_tokens=15_000,
                llm_client=None if use_llm else False,
                fetcher=active_fetcher,
                db_path=settings.db_path,
                prefer_headed=(visit_tier == 3),
            )

        discovered_people: list[PersonCandidate] = list(walk_res.people) if walk_res else []
        if not discovered_people and not dry_run:
            try:
                discovered_people = await find_people_via_search(
                    result.company,
                    result.domain,
                    settings=settings,
                    fetcher=active_fetcher,
                    max_results=8,
                )
            except Exception as exc:  # noqa: BLE001
                telemetry.emit("WARN", f"search people enrichment failed: {exc}")

        # Bounded research stage pass (people + web clues; zero mail sent).
        if not dry_run and not discovered_people:
            try:
                from konnekt.stages.research import ResearchBudget, research_company

                r_res = await research_company(
                    settings,
                    result.company,
                    result.domain,
                    role=result.job_title,
                    profile_id=profile_id,
                    budget=ResearchBudget(
                        max_queries=3,
                        max_hits=20,
                        max_fetches=6,
                        max_llm_tokens=10_000 if use_llm else 0,
                        wall_clock_seconds=120,
                    ),
                    dry_run=dry_run,
                    llm_client=None if use_llm else False,
                    fetcher=active_fetcher,
                )
                for p in r_res.people:
                    if not any(x.name.lower() == p.name.lower() for x in discovered_people):
                        discovered_people.append(p)
                for em in r_res.emails:
                    if em.lower() not in known_urls:
                        telemetry.emit("HIT", f"research email clue: {em}")
            except Exception as exc:  # noqa: BLE001
                telemetry.emit("WARN", f"bounded research enrichment skipped: {exc}")

        if walk_res:
            for p in walk_res.pages:
                if p.url and p.url not in known_urls:
                    known_urls.append(p.url)
        result.known_info_urls = known_urls[:12]
        result.people_found = discovered_people

        persisted_people: list[tuple[int, PersonCandidate]] = []
        if company_id is not None and discovered_people:
            persisted_people = _persist_people_rows(
                settings,
                company_id=company_id,
                people=discovered_people,
                profile_id=profile_id,
            )

        result.steps.append(
            StepStatus(
                step="3. Agentic Walk & Info",
                status="PASS" if (discovered_people or known_urls) else "WARN",
                summary=(
                    f"{len(known_urls)} info URLs discovered; "
                    f"{len(discovered_people)} people found "
                    f"(walk={walk_res.stop_reason if walk_res else 'dry-run'})"
                ),
            )
        )

        # ── Step 4: Store deterministic reuse rules & verify fast-path ────
        telemetry.emit("STAGE", f"Step 4/5: Storing deterministic Site Intel -> {result.domain}")
        all_found_emails: list[str] = []
        if walk_res:
            for ems in walk_res.emails_by_person.values():
                for em in ems:
                    if em.lower() not in all_found_emails:
                        all_found_emails.append(em.lower())
        inferred_pat = ""
        if all_found_emails and discovered_people:
            for p in discovered_people:
                parts = _split_name(p.name)
                if not (parts[0] and parts[1]):
                    continue
                for em in all_found_emails:
                    pat = infer_pattern(
                        Contact(first_name=parts[0], last_name=parts[1], domain=result.domain),
                        em,
                    )
                    if pat:
                        inferred_pat = pat
                        break
                if inferred_pat:
                    break

        combined_html = monitored_html
        if walk_res and not combined_html and result.known_info_urls:
            combined_html = " ".join(result.known_info_urls)

        stored = record_site_intel(
            settings.db_path,
            domain_or_url=result.domain,
            html=combined_html,
            people_path=(
                urlsplit(walk_res.pages[0].url).path
                if walk_res and walk_res.pages
                else "/about"
            ),
            tier=visit_tier,
            link_hints=result.known_info_urls[:8],
            email_pattern=inferred_pat,
            notes=f"deterministic_check info_urls={len(result.known_info_urls)}",
        )
        if inferred_pat:
            pconn = connect(settings.db_path)
            try:
                pconn.execute(
                    "INSERT INTO domain_pattern(domain, pattern, sample_count, last_checked) "
                    "VALUES (?, ?, 1, ?) "
                    "ON CONFLICT(domain) DO UPDATE SET pattern=excluded.pattern, "
                    "last_checked=excluded.last_checked",
                    (result.domain, inferred_pat, clock.utcnow_iso()),
                )
                pconn.commit()
            finally:
                pconn.close()

        replay_intel = lookup_site_intel(settings.db_path, result.domain)
        rag_note = retrieve_rag_context(
            settings.db_path, result.domain, js_architecture=stored.js_architecture
        )
        det_ok = replay_intel is not None and (
            bool(replay_intel.people_paths) or bool(replay_intel.link_hints)
        )
        result.site_intel = replay_intel
        result.steps.append(
            StepStatus(
                step="4. Deterministic Store",
                status="PASS" if det_ok else "WARN",
                summary=(
                    f"Stored js={stored.js_architecture} tier={stored.preferred_tier} "
                    f"people_paths={len(stored.people_paths)} link_hints={len(stored.link_hints)} "
                    f"pattern={inferred_pat or 'none'} "
                    f"(replay_rag={'ready' if rag_note else 'partial'})"
                ),
            )
        )

        # ── Step 5: Email candidate generation & MX/SMTP verification ─────
        telemetry.emit("STAGE", f"Step 5/5: Email verification -> {result.domain}")
        verified_rows: list[VerifiedEmailSummary] = []
        conn = connect(settings.db_path)
        try:
            init_schema(conn)
            for pid, _p in persisted_people[:3]:
                prow = conn.execute("SELECT * FROM person WHERE id=?", (pid,)).fetchone()
                if prow is None:
                    continue
                contact = _row_to_contact(prow, result.domain, result.company)
                cands = await find_emails_for_person(
                    prow,
                    settings=settings,
                    company=result.company,
                    domain=result.domain,
                    smtp_enabled=smtp_verify and not dry_run,
                    mx_resolver=mx_resolver,
                    probe_fn=probe_fn,
                )
                for cand in cands[:5]:
                    tier = evidence_tier(cand, pattern_matches_domain=bool(inferred_pat))
                    conf = score(
                        cand,
                        source_count=1 if cand.found_on_web else 0,
                        pattern_matches_domain=bool(inferred_pat),
                    )
                    scored = cand.model_copy(update={"evidence_tier": tier, "confidence": conf})
                    conn.execute(
                        "INSERT INTO email_candidate(person_id, email, pattern, source, "
                        "evidence_tier, found_on_web, catch_all_domain, verification_method, "
                        "verification_verdict, confidence, notes, created_at, profile_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(person_id, email) DO UPDATE SET "
                        "verification_verdict=excluded.verification_verdict, "
                        "confidence=excluded.confidence, notes=excluded.notes",
                        (
                            pid,
                            scored.email,
                            scored.pattern,
                            scored.source,
                            scored.evidence_tier,
                            1 if scored.found_on_web else 0,
                            1 if scored.catch_all_domain else 0,
                            scored.verification_method.value,
                            scored.verification_verdict.value,
                            scored.confidence,
                            scored.notes or "",
                            clock.utcnow_iso(),
                            profile_id,
                        ),
                    )
                    if (
                        is_sendable(scored, settings)
                        or scored.verification_verdict
                        in (
                            VerificationVerdict.SEND,
                            VerificationVerdict.UNKNOWN,
                            VerificationVerdict.KILL,
                        )
                    ):
                        verified_rows.append(
                            VerifiedEmailSummary(
                                person=contact.full_name,
                                email=scored.email,
                                tier=scored.evidence_tier,
                                confidence=scored.confidence,
                                verdict=scored.verification_verdict.value,
                                method=scored.verification_method.value,
                                notes=(scored.notes or "")[:80],
                            )
                        )
            # Also verify any direct page emails extracted during walk even if unattributed.
            if not persisted_people and all_found_emails and not dry_run:
                direct_cands = [
                    EmailCandidate(
                        email=em,
                        contact=Contact(
                            first_name="Hiring",
                            last_name="Team",
                            domain=result.domain,
                            company=result.company,
                        ),
                        source="page_extract",
                        evidence_tier="A",
                        found_on_web=True,
                    )
                    for em in all_found_emails[:3]
                ]
                verify_settings = settings
                if smtp_verify and verify_settings.smtp_verify_mode == "off":
                    verify_settings = verify_settings.model_copy(
                        update={"smtp_verify_mode": "null_sender"}
                    )
                if smtp_verify:
                    direct_cands = await verify_candidates(
                        direct_cands[0].contact,
                        direct_cands,
                        settings=verify_settings,
                        mx_resolver=mx_resolver,
                        probe_fn=probe_fn,
                    )
                for dc in direct_cands:
                    verified_rows.append(
                        VerifiedEmailSummary(
                            person=result.company,
                            email=dc.email,
                            tier=dc.evidence_tier,
                            confidence=dc.confidence,
                            verdict=dc.verification_verdict.value,
                            method=dc.verification_method.value,
                            notes=(dc.notes or "")[:80],
                        )
                    )
            conn.commit()
        finally:
            conn.close()

        result.emails_verified = verified_rows[:12]
        send_cnt = sum(1 for v in verified_rows if v.verdict == "send")
        kill_cnt = sum(1 for v in verified_rows if v.verdict == "kill")
        result.steps.append(
            StepStatus(
                step="5. Email Verification",
                status="PASS" if verified_rows else "WARN",
                summary=(
                    f"{len(verified_rows)} candidates probed "
                    f"(send={send_cnt}, kill={kill_cnt}; zero mails sent)"
                ),
            )
        )

        # Draft readiness preview (never sends; dry-run template if use_llm=False)
        sample_person = (
            {
                "first_name": _split_name(discovered_people[0].name)[0],
                "last_name": _split_name(discovered_people[0].name)[1],
                "title": discovered_people[0].title or "Engineering / Hiring",
            }
            if discovered_people
            else {"first_name": "Hiring", "last_name": "Team", "title": "Engineering"}
        )
        has_llm_cfg = bool(
            (settings.llm_api_key and settings.llm_base_url and settings.llm_model)
            or (settings.llm_local_base_url and settings.llm_local_model)
        )
        draft = await generate_draft_for_person(
            sample_person,
            {"email": verified_rows[0].email if verified_rows else ""},
            {"title": result.job_title, "location": chosen_job.location},
            {"skills": ["Python", "PyTorch", "FastAPI", "RAG"], "localities": ["Bengaluru"]},
            result.company,
            dry_run=not (use_llm and has_llm_cfg),
        )
        result.draft_subject = draft.subject
        result.draft_body = draft.body

        result.steps.append(
            StepStatus(
                step="6. Stealth & Rate Health",
                status="PASS"
                if (health.bot_flags == 0 and health.rate_limit_blocks == 0)
                else "WARN",
                summary=(
                    f"requests={health.requests_observed}, headed_navs="
                    f"{health.browser_headed_navigations}, proxies={health.proxies_active} "
                    f"(rotations={health.proxy_rotations}), waits={health.rate_limit_waits}, "
                    f"bot_flags={health.bot_flags}, rate_blocks={health.rate_limit_blocks}"
                ),
            )
        )
        result.ok = all(s.status != "FAIL" for s in result.steps)
        return result
    finally:
        telemetry.unregister_listener(_telemetry_watcher)
        if owns_fetcher:
            try:
                await browser_mod.close_session()
            except Exception:  # noqa: BLE001
                pass
