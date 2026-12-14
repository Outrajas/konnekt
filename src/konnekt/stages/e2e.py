"""End-to-end orchestrator: chain discovery -> job-intel -> people -> email -> draft.

One command that runs every stage in sequence with sensible defaults, writes
a review CSV at data/output/review_<timestamp>.csv, and prints a summary
table for human inspection.
"""
from __future__ import annotations

import csv
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from konnekt.config import Settings
from konnekt.db import connect, init_schema
from konnekt.profiles import ensure_schema as ensure_profiles_schema

log = logging.getLogger(__name__)


@dataclass
class E2EStageResult:
    name: str
    ok: bool
    detail: str = ""
    metrics: dict = field(default_factory=dict)


@dataclass
class E2EResult:
    stages: list[E2EStageResult] = field(default_factory=list)
    review_csv: str = ""
    ok: bool = True


def _make_review_csv(settings: Settings, profile_id: str) -> tuple[str, int]:
    """Export the final review surface: company, person, email, subject, draft path."""
    conn = connect(settings.db_path)
    try:
        init_schema(conn)
        ensure_profiles_schema(conn)
        # One row per draft; pick the HIGHEST-confidence email per person
        rows = conn.execute(
            "SELECT c.name AS company, c.domain AS domain, "
            "       p.first_name, p.last_name, p.title AS person_title, "
            "       (SELECT email FROM email_candidate "
            "        WHERE person_id = p.id "
            "          AND COALESCE(verification_verdict, 'unknown') != 'kill' "
            "        ORDER BY confidence DESC, id ASC LIMIT 1) AS email, "
            "       (SELECT confidence FROM email_candidate "
            "        WHERE person_id = p.id "
            "          AND COALESCE(verification_verdict, 'unknown') != 'kill' "
            "        ORDER BY confidence DESC, id ASC LIMIT 1) AS confidence, "
            "       j.title AS job_title, j.location AS job_location, "
            "       d.subject, d.body, d.draft_path "
            "FROM draft d "
            "JOIN person p ON p.id = d.person_id "
            "JOIN company c ON c.id = p.company_id "
            "LEFT JOIN job j ON j.id = d.job_id "
            "WHERE (d.profile_id = ? OR d.profile_id IS NULL) "
            "ORDER BY confidence DESC, c.name, p.last_name"
        , (profile_id,)).fetchall()
    finally:
        conn.close()

    out_dir = settings.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = out_dir / f"review_{stamp}.csv"

    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow([
            "company", "domain", "person_name", "person_title",
            "job_title", "job_location", "email", "confidence",
            "subject", "draft_path", "draft_preview",
        ])
        for r in rows:
            name = f"{r['first_name']} {r['last_name']}".strip()
            body = r["body"] or ""
            preview = body[:120].replace("\n", " ")
            writer.writerow([
                r["company"] or "",
                r["domain"] or "",
                name,
                r["person_title"] or "",
                r["job_title"] or "",
                r["job_location"] or "",
                r["email"] or "",
                f"{r['confidence']:.2f}" if r["confidence"] is not None else "",
                r["subject"] or "",
                r["draft_path"] or "",
                preview,
            ])
    return str(path), len(rows)


async def run_full_e2e(
    settings: Settings,
    *,
    profile_id: str = "ai_ml",
    board: str | None = "wellfound",
    max_companies: int = 3,
    max_people: int = 5,
    max_drafts: int = 5,
    dry_run: bool = False,
    use_search: bool = False,
    use_research: bool = True,
    include_unverified: bool = True,
    osint_enabled: bool | None = None,
    llm_client=None,
    fetcher=None,
    progress: Callable[[str, dict[str, object]], None] | None = None,
) -> E2EResult:
    """Chain: discover (if board) -> job-intel -> people -> email -> draft -> review.csv."""
    result = E2EResult()

    def announce(stage: str, message: str) -> None:
        if progress:
            progress(stage, {"message": message})

    # ─── Stage A: discovery (optional - depends on --board) ──────────────
    announce("stage_start", "discover")
    if board:
        try:
            from konnekt.sources.wellfound import fetch_wellfound_jobs
            wf_jobs = await fetch_wellfound_jobs(
                None, fetcher=fetcher, india=True,
            )
            if wf_jobs:
                from konnekt.job_persist import persist_jobs
                url_map, stats = persist_jobs(wf_jobs, settings, profile_id=profile_id)
                result.stages.append(E2EStageResult(
                    name="discovery",
                    ok=True,
                    detail=(
                        f"{len(wf_jobs)} jobs, "
                        f"{stats.jobs_created} new, "
                        f"{stats.jobs_updated} updated"
                    ),
                    metrics={"jobs": len(wf_jobs)},
                ))
            else:
                result.stages.append(E2EStageResult(
                    name="discovery", ok=True, detail="0 jobs from board",
                ))
        except Exception as exc:  # noqa: BLE001
            result.stages.append(E2EStageResult(
                name="discovery", ok=False, detail=f"{type(exc).__name__}: {exc}",
            ))
    else:
        result.stages.append(E2EStageResult(
            name="discovery", ok=True, detail="skipped (no board)",
        ))
    announce("stage_end", result.stages[-1].detail)

    # ─── Stage B: job intel (enrich new jobs) ───────────────────────────
    announce("stage_start", "job_intel")
    if dry_run:
        result.stages.append(E2EStageResult(
            name="job_intel", ok=True, detail="dry-run skipped",
        ))
    else:
        try:
            from konnekt.db import connect as _connect
            from konnekt.job_enrich import enrich_job_from_web
            from konnekt.job_reputation import compute_company_reputation

            conn = _connect(settings.db_path)
            try:
                init_schema(conn)
                job_rows = conn.execute(
                    "SELECT j.id, c.domain FROM job j JOIN company c ON c.id=j.company_id "
                    "WHERE (j.profile_id=? OR j.profile_id IS NULL) "
                    "AND (j.enriched_at IS NULL OR length(COALESCE(j.description, '')) < 250) "
                    "LIMIT 30",
                    (profile_id,),
                ).fetchall()
            finally:
                conn.close()

            domains = set()
            for jr in job_rows:
                enriched = await enrich_job_from_web(int(jr["id"]), settings, fetcher=fetcher)
                if progress and enriched is not None:
                    progress(
                        "job_enriched",
                        {
                            "job_id": int(jr["id"]),
                            "salary": enriched.salary.raw if enriched.salary else "",
                            "currency": enriched.salary.currency if enriched.salary else "",
                            "period": enriched.salary.period if enriched.salary else "",
                            "tech_count": len(enriched.tech_stack),
                        },
                    )
                if jr["domain"]:
                    domains.add(jr["domain"])

            for d in domains:
                try:
                    compute_company_reputation(d, settings)
                except Exception:  # noqa: BLE001
                    pass

            result.stages.append(E2EStageResult(
                name="job_intel", ok=True,
                detail=f"{len(job_rows)} jobs enriched, {len(domains)} domains scored",
                metrics={"jobs_enriched": len(job_rows)},
            ))
        except Exception as exc:  # noqa: BLE001
            result.stages.append(E2EStageResult(
                name="job_intel", ok=False, detail=f"{type(exc).__name__}: {exc}",
            ))
    announce("stage_end", result.stages[-1].detail)

    # ─── Stage C: people ────────────────────────────────────────────────
    from dataclasses import replace as _replace_dc

    from konnekt.osint import OSINTSettings

    osint_cfg = OSINTSettings.from_env(env_file=Path(".env"))
    if osint_enabled is not None:
        osint_cfg = _replace_dc(osint_cfg, enabled=bool(osint_enabled))

    if osint_cfg.enabled and osint_cfg.harvester_enabled and not dry_run:
        announce("stage_start", "osint_domain")
        try:
            from konnekt.sources.domains import is_synthetic_domain, sql_synthetic_filter
            from konnekt.stages.osint_enrich import run_osint_domain_hook

            dconn = connect(settings.db_path)
            try:
                init_schema(dconn)
                comp_rows = dconn.execute(
                    "SELECT domain FROM company WHERE 1=1 "
                    + sql_synthetic_filter("domain")
                    + "ORDER BY id DESC LIMIT ?",
                    (max_companies,),
                ).fetchall()
            finally:
                dconn.close()
            patterns_found = 0
            for crow in comp_rows:
                dom = (crow["domain"] or "").strip().lower()
                if not dom or is_synthetic_domain(dom):
                    continue
                dom_data = await run_osint_domain_hook(settings.db_path, dom, osint_cfg)
                if dom_data.get("patterns"):
                    patterns_found += 1
            result.stages.append(
                E2EStageResult(
                    name="osint_domain",
                    ok=True,
                    detail=f"{len(comp_rows)} domain(s) scanned, {patterns_found} patterns",
                )
            )
        except Exception as exc:  # noqa: BLE001
            result.stages.append(
                E2EStageResult(
                    name="osint_domain",
                    ok=False,
                    detail=f"{type(exc).__name__}: {exc}",
                )
            )
        announce("stage_end", result.stages[-1].detail)

    announce("stage_start", "research")
    if use_research:
        try:
            from konnekt.stages.research import ResearchBudget, run_research

            research_results = await run_research(
                settings,
                profile_id=profile_id,
                max_companies=max_companies,
                budget=ResearchBudget(
                    max_queries=12,
                    max_hits=60,
                    max_fetches=20,
                    max_llm_tokens=30_000,
                    wall_clock_seconds=600,
                ),
                dry_run=dry_run,
                progress=progress,
            )
            result.stages.append(E2EStageResult(
                name="research",
                ok=True,
                detail=(
                    f"{sum(len(item.people) for item in research_results)} people, "
                    f"{sum(len(item.emails) for item in research_results)} emails "
                    f"across {len(research_results)} companies"
                ),
                metrics={"companies": len(research_results)},
            ))
        except Exception as exc:  # noqa: BLE001
            result.stages.append(E2EStageResult(
                name="research", ok=False, detail=f"{type(exc).__name__}: {exc}",
            ))
    else:
        result.stages.append(E2EStageResult(
            name="research", ok=True, detail="skipped by configuration",
        ))
    announce("stage_end", result.stages[-1].detail)

    # ─── Stage D: people ────────────────────────────────────────────────
    announce("stage_start", "people")
    try:
        from konnekt.stages.people_e2e import run_people_e2e
        p_result = await run_people_e2e(
            settings,
            profile_id=profile_id,
            max_companies=max_companies,
            dry_run=dry_run,
            llm_client=llm_client,
            fetcher=fetcher,
            use_search=use_search,
            use_llm=llm_client is not None,
        )
        result.stages.append(E2EStageResult(
            name="people", ok=True,
            detail=f"{p_result.total_found} found, {p_result.total_persisted} new",
            metrics={"found": p_result.total_found, "persisted": p_result.total_persisted},
        ))
    except Exception as exc:  # noqa: BLE001
        result.stages.append(E2EStageResult(
            name="people", ok=False, detail=f"{type(exc).__name__}: {exc}",
        ))
    announce("stage_end", result.stages[-1].detail)

    if osint_cfg.enabled and osint_cfg.maigret_enabled and not dry_run:
        announce("stage_start", "osint_people")
        try:
            from konnekt.sources.domains import sql_synthetic_filter
            from konnekt.stages.osint_enrich import run_osint_people_hook

            pconn = connect(settings.db_path)
            try:
                init_schema(pconn)
                comp_rows = pconn.execute(
                    "SELECT id, name, domain FROM company WHERE 1=1 "
                    + sql_synthetic_filter("domain")
                    + "ORDER BY id DESC LIMIT ?",
                    (max_companies,),
                ).fetchall()
                by_comp: list[tuple[int, str, str, list[dict]]] = []
                for crow in comp_rows:
                    prows = pconn.execute(
                        "SELECT id, first_name, last_name, title FROM person WHERE company_id=? "
                        "ORDER BY id LIMIT ?",
                        (int(crow["id"]), max_people),
                    ).fetchall()
                    if prows:
                        pids = [int(r["id"]) for r in prows]
                        placeholders = ",".join("?" for _ in pids)
                        ev_rows = pconn.execute(
                            f"SELECT person_id, value FROM evidence "
                            f"WHERE person_id IN ({placeholders})",
                            pids,
                        ).fetchall()
                        li_by_pid: dict[int, str] = {}
                        for er in ev_rows:
                            val = str(er["value"] or "")
                            pid_ev = int(er["person_id"])
                            if "linkedin.com/in/" in val.lower() and pid_ev not in li_by_pid:
                                li_by_pid[pid_ev] = val
                        enriched_rows = []
                        for r in prows:
                            d = dict(r)
                            if int(r["id"]) in li_by_pid:
                                d["linkedin_url"] = li_by_pid[int(r["id"])]
                            enriched_rows.append(d)
                        by_comp.append(
                            (
                                int(crow["id"]),
                                str(crow["name"] or ""),
                                str(crow["domain"] or ""),
                                enriched_rows,
                            )
                        )
            finally:
                pconn.close()

            total_profiles = 0
            persisted_ev = 0
            for cid, cname, cdom, prows in by_comp:
                pmap, cnt = await run_osint_people_hook(
                    settings.db_path,
                    company_id=cid,
                    company_name=cname,
                    domain=cdom,
                    people_rows=prows,
                    settings=osint_cfg,
                )
                total_profiles += sum(len(v) for v in pmap.values())
                persisted_ev += cnt
            result.stages.append(
                E2EStageResult(
                    name="osint_people",
                    ok=True,
                    detail=f"{total_profiles} profiles found, {persisted_ev} corroborated",
                )
            )
        except Exception as exc:  # noqa: BLE001
            result.stages.append(
                E2EStageResult(
                    name="osint_people",
                    ok=False,
                    detail=f"{type(exc).__name__}: {exc}",
                )
            )
        announce("stage_end", result.stages[-1].detail)

    # ─── Stage E: email ─────────────────────────────────────────────────
    announce("stage_start", "email")
    try:
        from konnekt.stages.email_e2e import run_email_e2e
        e_result = await run_email_e2e(
            settings,
            profile_id=profile_id,
            max_companies=max_companies,
            max_people_per_company=max_people,
            smtp_enabled=(not dry_run) and (settings.smtp_verify_mode != "off"),
            dry_run=dry_run,
        )
        result.stages.append(E2EStageResult(
            name="email", ok=True,
            detail=f"{e_result.total_candidates} candidates, "
                   f"{e_result.total_persisted} persisted",
            metrics={
                "candidates": e_result.total_candidates,
                "persisted": e_result.total_persisted,
            },
        ))
    except Exception as exc:  # noqa: BLE001
        result.stages.append(E2EStageResult(
            name="email", ok=False, detail=f"{type(exc).__name__}: {exc}",
        ))
    announce("stage_end", result.stages[-1].detail)

    if osint_cfg.enabled and osint_cfg.holehe_enabled and not dry_run:
        announce("stage_start", "osint_email")
        try:
            import asyncio as _asyncio

            from konnekt.stages.osint_enrich import enrich_email_osint

            econn = connect(settings.db_path)
            try:
                init_schema(econn)
                erows = econn.execute(
                    "SELECT ec.id, ec.email, ec.notes, c.domain FROM email_candidate ec "
                    "JOIN person p ON p.id=ec.person_id JOIN company c ON c.id=p.company_id "
                    "GROUP BY ec.person_id ORDER BY MAX(ec.confidence) DESC LIMIT ?",
                    (max_people * max_companies,),
                ).fetchall()
            finally:
                econn.close()

            by_dom: dict[str, list[dict]] = {}
            for er in erows:
                by_dom.setdefault(str(er["domain"] or ""), []).append(dict(er))

            hits = 0
            for cdom, cands in by_dom.items():
                signals = await _asyncio.to_thread(
                    enrich_email_osint, cands, cdom, osint_cfg
                )
                if signals:
                    uconn = connect(settings.db_path)
                    try:
                        for c in cands:
                            regs = signals.get(str(c["email"]))
                            if regs:
                                hits += 1
                                old_note = str(c.get("notes") or "").strip()
                                tag = f"holehe={','.join(regs)}"
                                new_note = f"{old_note}; {tag}" if old_note else tag
                                uconn.execute(
                                    "UPDATE email_candidate SET notes=? WHERE id=?",
                                    (new_note, int(c["id"])),
                                )
                        uconn.commit()
                    finally:
                        uconn.close()
            result.stages.append(
                E2EStageResult(
                    name="osint_email",
                    ok=True,
                    detail=f"{len(erows)} checked, {hits} with signals",
                )
            )
        except Exception as exc:  # noqa: BLE001
            result.stages.append(
                E2EStageResult(
                    name="osint_email",
                    ok=False,
                    detail=f"{type(exc).__name__}: {exc}",
                )
            )
        announce("stage_end", result.stages[-1].detail)

    # ─── Stage F: draft ─────────────────────────────────────────────────
    announce("stage_start", "draft")
    try:
        from konnekt.stages.draft_e2e import run_draft_e2e
        d_result = await run_draft_e2e(
            settings,
            profile_id=profile_id,
            max_people=max_drafts,
            dry_run=dry_run,
            include_unverified=include_unverified,
            llm_client=llm_client,
        )
        # Surface any per-person error notes so the summary is diagnostic
        notes = "; ".join(
            f"{p.name}: {p.note}" for p in d_result.people if p.note
        )
        detail = f"{d_result.total_drafted} drafted, {d_result.total_persisted} persisted"
        if notes:
            detail += f" | {notes[:200]}"
        result.stages.append(E2EStageResult(
            name="draft", ok=True,
            detail=detail,
            metrics={
                "drafted": d_result.total_drafted,
                "persisted": d_result.total_persisted,
            },
        ))
    except Exception as exc:  # noqa: BLE001
        result.stages.append(E2EStageResult(
            name="draft", ok=False, detail=f"{type(exc).__name__}: {exc}",
        ))
    announce("stage_end", result.stages[-1].detail)

    # ─── Stage G: review CSV ────────────────────────────────────────────
    if not dry_run:
        announce("stage_start", "review")
        try:
            path, n = _make_review_csv(settings, profile_id)
            result.review_csv = path
            result.stages.append(E2EStageResult(
                name="review", ok=True,
                detail=f"{n} rows -> {Path(path).name}",
                metrics={"review_rows": n},
            ))
            announce("stage_end", result.stages[-1].detail)
        except Exception as exc:  # noqa: BLE001
            result.stages.append(E2EStageResult(
                name="review", ok=False, detail=f"{type(exc).__name__}: {exc}",
            ))

    result.ok = all(s.ok for s in result.stages)
    return result