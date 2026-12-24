"""Offline post-processing stage: ledger hygiene, pattern backfill, and Qwythos-9B analysis."""

from __future__ import annotations

import json
import sqlite3
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from pydantic import BaseModel, Field

from konnekt import clock
from konnekt.config import Settings
from konnekt.db import connect, init_schema
from konnekt.llm.client import LLMClient, LLMNotConfigured, LLMOutputError
from konnekt.models import Contact, EmailCandidate
from konnekt.site_ledger import (
    _normalize_domain,
    clean_link_hints,
    is_non_company_ledger_domain,
    record_discovered_source,
)
from konnekt.site_ledger import (
    ensure_schema as ensure_site_intel_schema,
)
from konnekt.stages.pattern_learn import record_pattern_sample

_GENERIC_ROLE_LOCALS: frozenset[str] = frozenset(
    {
        "admin",
        "billing",
        "campus",
        "campusrecruitment",
        "career",
        "careers",
        "contact",
        "doe",
        "earlycareers",
        "education",
        "emailus",
        "first",
        "first.last",
        "flast",
        "founders",
        "grievances",
        "hello",
        "help",
        "hiring",
        "hr",
        "info",
        "interview",
        "jane.doe",
        "jdoe",
        "jobs",
        "last",
        "legal",
        "mail",
        "no-reply",
        "noreply",
        "office",
        "people",
        "principalofficer",
        "privacy",
        "recruiting",
        "recruitment",
        "research",
        "sales",
        "support",
        "talent",
        "team",
    }
)

_FAKE_NAME_TOKENS: frozenset[str] = frozenset(
    {
        "team",
        "hiring",
        "careers",
        "career",
        "recruitment",
        "recruiting",
        "unknown",
        "company",
        "info",
        "india",
        "support",
        "hr",
    }
)

_GENERIC_LOCAL_SUBSTRINGS: tuple[str, ...] = (
    "career",
    "recruit",
    "campus",
    "support",
    "team",
    "outreach",
    "admin",
    "info",
    "contact",
    "jobs",
    "hiring",
    "sales",
    "program",
    "connect",
    "placement",
    "early",
)


def _is_generic_role_sample(local: str, first: str = "", last: str = "") -> bool:
    low_local = local.strip().lower()
    if low_local in _GENERIC_ROLE_LOCALS or any(
        tok in low_local for tok in _GENERIC_LOCAL_SUBSTRINGS
    ):
        return True
    if first and first.strip().lower() in _FAKE_NAME_TOKENS:
        return True
    return bool(last and last.strip().lower() in _FAKE_NAME_TOKENS)


_PEOPLE_DIRECTORY_HOSTS: tuple[str, ...] = (
    "rocketreach.co",
    "theorg.com",
    "signalhire.com",
    "contactout.com",
    "apollo.io",
    "zoominfo.com",
    "lusha.com",
    "crunchbase.com",
    "clay.com",
    "hunter.io",
)
_DEV_PROFILE_HOSTS: tuple[str, ...] = (
    "github.com",
    "huggingface.co",
    "dev.to",
    "kaggle.com",
    "gitlab.com",
    "stackoverflow.com",
)
_JOB_BOARD_HOSTS: tuple[str, ...] = (
    "wellfound.com",
    "instahyre.com",
    "foundit.in",
    "naukri.com",
    "linkedin.com",
    "glassdoor.com",
    "indeed.com",
    "ycombinator.com",
)
_PRESS_BLOG_HOSTS: tuple[str, ...] = (
    "medium.com",
    "substack.com",
    "hashnode.dev",
    "yourstory.com",
    "inc42.com",
    "techcrunch.com",
    "news.ycombinator.com",
)
_SEARCH_NOISE_HOSTS: tuple[str, ...] = (
    "bing.com",
    "duckduckgo.com",
    "google.com",
    "wikipedia.org",
    "wikidata.org",
    "howstuffworks.com",
    "youtube.com",
    "apps.microsoft.com",
)
_PERSONAL_MAIL_DOMAINS: frozenset[str] = frozenset(
    {"gmail.com", "proton.me", "protonmail.com", "pm.me", "outlook.com", "hotmail.com", "yahoo.com"}
)


def _classify_source_kind(host: str) -> str:
    h = _normalize_domain(host)
    if any(h == d or h.endswith("." + d) for d in _SEARCH_NOISE_HOSTS):
        return "search_noise"
    if any(h == d or h.endswith("." + d) for d in _PEOPLE_DIRECTORY_HOSTS):
        return "people_directory"
    if any(h == d or h.endswith("." + d) for d in _DEV_PROFILE_HOSTS):
        return "dev_profile"
    if any(h == d or h.endswith("." + d) for d in _JOB_BOARD_HOSTS):
        return "job_board"
    if any(h == d or h.endswith("." + d) for d in _PRESS_BLOG_HOSTS):
        return "press_blog"
    return "company_site"


def build_spanning_source_ledger(db_path: Path) -> dict[str, int]:
    """Aggregate all visited hosts, trajectory events, and evidence into discovered_source."""
    conn = connect(db_path)
    sources_recorded = 0
    dork_enabled_count = 0
    try:
        init_schema(conn)
        ensure_site_intel_schema(conn)

        host_stats: dict[str, dict[str, Any]] = {}

        def _slot(host: str) -> dict[str, Any]:
            norm = _normalize_domain(host)
            if norm not in host_stats:
                host_stats[norm] = {
                    "visits": 0,
                    "people": 0,
                    "emails": 0,
                    "personal_emails": 0,
                    "info_types": set(),
                }
            return host_stats[norm]

        for r in conn.execute("SELECT host, body_path FROM page").fetchall():
            norm = _normalize_domain(str(r["host"] or ""))
            if not norm:
                continue
            s = _slot(norm)
            s["visits"] += 1
            if r["body_path"]:
                s["info_types"].add("plain_text")

        for r in conn.execute(
            "SELECT url FROM research_event WHERE url IS NOT NULL AND url != ''"
        ).fetchall():
            parsed = urlsplit(str(r["url"]))
            norm = _normalize_domain(parsed.hostname or "")
            if norm:
                _slot(norm)["info_types"].add("trajectory")

        for r in conn.execute(
            """
            SELECT p.host, e.kind, e.value
            FROM evidence e
            JOIN page p ON p.id = e.page_id
            """
        ).fetchall():
            norm = _normalize_domain(str(r["host"] or ""))
            if not norm:
                continue
            s = _slot(norm)
            kind = str(r["kind"] or "").lower()
            val = str(r["value"] or "").lower()
            if "email" in kind:
                s["emails"] += 1
                s["info_types"].add("emails")
                if "@" in val and val.split("@", 1)[1] in _PERSONAL_MAIL_DOMAINS:
                    s["personal_emails"] += 1
                    s["info_types"].add("personal_emails")
            elif "person" in kind or "people" in kind or "name" in kind:
                s["people"] += 1
                s["info_types"].add("people")
            elif kind:
                s["info_types"].add(kind)

        for norm, s in host_stats.items():
            skind = _classify_source_kind(norm)
            yscore = (
                s["people"] * 2.0
                + s["emails"] * 3.0
                + s["personal_emails"] * 5.0
                + min(s["visits"], 20) * 0.1
            )
            enabled = skind != "search_noise" and (
                skind in ("people_directory", "dev_profile", "press_blog", "job_board")
                or s["emails"] > 0
                or s["people"] > 0
            )
            if enabled:
                dork_enabled_count += 1
            record_discovered_source(
                conn,
                host=norm,
                source_kind=skind,
                info_types=sorted(s["info_types"]),
                visits=s["visits"],
                people_found=s["people"],
                emails_found=s["emails"],
                personal_emails_found=s["personal_emails"],
                yield_score=yscore,
                dork_enabled=enabled,
            )
            sources_recorded += 1
        conn.commit()
    finally:
        conn.close()
    return {"sources_recorded": sources_recorded, "dork_enabled_sources": dork_enabled_count}


def extract_page_plain_text_samples(db_path: Path, *, limit: int = 5) -> list[dict[str, str]]:
    """Read cached HTML pages into compact plain-text excerpts for post-processing."""
    conn = connect(db_path)
    samples: list[dict[str, str]] = []
    try:
        rows = conn.execute(
            """
            SELECT host, url, body_path
            FROM page
            WHERE body_path IS NOT NULL AND body_path != '' AND status_code = 200
            ORDER BY id DESC
            LIMIT 40
            """
        ).fetchall()
        seen_hosts: set[str] = set()
        for r in rows:
            host = _normalize_domain(str(r["host"] or ""))
            if not host or host in seen_hosts or is_non_company_ledger_domain(host):
                continue
            bp = Path(str(r["body_path"]))
            if not bp.exists():
                continue
            try:
                raw = bp.read_text(encoding="utf-8", errors="ignore")
                text = BeautifulSoup(raw[:40_000], "lxml").get_text(" ", strip=True)
            except Exception:  # noqa: BLE001
                continue
            if len(text) < 40:
                continue
            seen_hosts.add(host)
            samples.append({"host": host, "url": str(r["url"])[:100], "plain_text": text[:240]})
            if len(samples) >= limit:
                break
    finally:
        conn.close()
    return samples


class PostprocessAnalysis(BaseModel):
    executive_summary: str = Field(default="")
    js_architecture_findings: list[str] = Field(default_factory=list)
    discovered_site_findings: list[str] = Field(default_factory=list)
    bottlenecks_and_root_causes: list[str] = Field(default_factory=list)
    next_run_actions: list[str] = Field(default_factory=list)


class DeepPageFinding(BaseModel):
    people: list[str] = Field(default_factory=list)
    emails: list[str] = Field(default_factory=list)
    processed_summary: str = Field(default="")
    site_intel: str = Field(default="")
    search_heuristics: list[str] = Field(default_factory=list)
    cold_mail_angle: str = Field(default="")
    anti_bot_signals: str = Field(default="")
    notes: str = Field(default="")


class DeepChunkItem(BaseModel):
    idx: int = Field(description="1-based page index within this chunk")
    people: list[str] = Field(default_factory=list)
    emails: list[str] = Field(default_factory=list)
    processed_summary: str = Field(default="")
    site_intel: str = Field(default="")
    search_heuristics: list[str] = Field(default_factory=list)
    cold_mail_angle: str = Field(default="")
    anti_bot_signals: str = Field(default="")
    notes: str = Field(default="")


class DeepChunkFindings(BaseModel):
    items: list[DeepChunkItem] = Field(default_factory=list)


@dataclass
class PostprocessResult:
    hygiene_stats: dict[str, int]
    pattern_stats: dict[str, int]
    snapshot: dict[str, Any]
    analysis: PostprocessAnalysis
    llm_used: bool
    llm_model: str | None
    llm_error: str | None
    report_path: Path


def _domain_has_people(conn: sqlite3.Connection, domain: str) -> bool:
    norm = _normalize_domain(domain)
    if not norm:
        return False
    rows = conn.execute(
        """
        SELECT COUNT(*) AS n
        FROM person p
        JOIN company c ON c.id = p.company_id
        WHERE LOWER(REPLACE(COALESCE(c.domain, ''), 'www.', '')) = ?
          AND TRIM(COALESCE(p.first_name, '')) != ''
          AND LOWER(TRIM(COALESCE(p.first_name, ''))) NOT IN ('team', 'hiring', 'unknown')
        """,
        (norm,),
    ).fetchone()
    return bool(rows and int(rows["n"]) > 0)


def clean_site_intelligence_ledger(
    db_path: Path, *, prune_non_company: bool = False
) -> dict[str, int]:
    """Clean noisy link hints and empty /about paths (optionally prune domains)."""
    conn = connect(db_path)
    removed_domains = 0
    cleaned_hints_rows = 0
    cleared_empty_people_paths = 0
    try:
        init_schema(conn)
        ensure_site_intel_schema(conn)
        rows = conn.execute("SELECT * FROM site_intelligence").fetchall()
        now = clock.utcnow_iso()
        for row in rows:
            domain = str(row["domain"] or "")
            if prune_non_company and is_non_company_ledger_domain(domain):
                conn.execute("DELETE FROM site_intelligence WHERE domain=?", (domain,))
                removed_domains += 1
                continue

            raw_hints = json.loads(row["link_hints_json"] or "[]")
            cleaned_hints = clean_link_hints(raw_hints)
            updates: dict[str, object] = {}
            if cleaned_hints != raw_hints:
                updates["link_hints_json"] = json.dumps(cleaned_hints)
                cleaned_hints_rows += 1

            raw_people_paths = json.loads(row["people_paths_json"] or "[]")
            fast_hits = int(row["fast_path_hits"] or 0)
            if (
                raw_people_paths == ["/about"]
                and fast_hits == 0
                and not _domain_has_people(conn, domain)
            ):
                updates["people_paths_json"] = "[]"
                cleared_empty_people_paths += 1

            if updates:
                updates["updated_at"] = now
                set_clause = ", ".join(f"{k}=?" for k in updates)
                conn.execute(
                    f"UPDATE site_intelligence SET {set_clause} WHERE domain=?",
                    (*updates.values(), domain),
                )
        conn.commit()
    finally:
        conn.close()
    return {
        "removed_domains": removed_domains,
        "cleaned_hints_rows": cleaned_hints_rows,
        "cleared_empty_people_paths": cleared_empty_people_paths,
    }


def backfill_domain_patterns(db_path: Path) -> dict[str, int]:
    """Learn majority patterns from stored Tier-A named emails and sync site_intelligence."""
    conn = connect(db_path)
    samples_recorded = 0
    ledger_synced = 0
    try:
        init_schema(conn)
        ensure_site_intel_schema(conn)
        # Drop any stale generic/team samples and keep valid patterns intact.
        pruned_domains: set[str] = set()
        for sample in conn.execute("SELECT domain, email FROM domain_pattern_sample").fetchall():
            s_local = str(sample["email"] or "").split("@", 1)[0]
            if _is_generic_role_sample(s_local):
                conn.execute(
                    "DELETE FROM domain_pattern_sample WHERE domain=? AND email=?",
                    (sample["domain"], sample["email"]),
                )
                pruned_domains.add(str(sample["domain"]))
        for dom in pruned_domains:
            remaining = conn.execute(
                "SELECT pattern, COUNT(*) AS n FROM domain_pattern_sample "
                "WHERE domain=? GROUP BY pattern ORDER BY n DESC, pattern",
                (dom,),
            ).fetchall()
            if not remaining:
                conn.execute("DELETE FROM domain_pattern WHERE domain=?", (dom,))
            else:
                total_n = sum(int(r["n"]) for r in remaining)
                conn.execute(
                    "UPDATE domain_pattern SET pattern=?, sample_count=? WHERE domain=?",
                    (remaining[0]["pattern"], total_n, dom),
                )
        conn.commit()
        rows = conn.execute(
            """
            SELECT c.domain, p.first_name, p.last_name, ec.email, ec.evidence_tier, ec.source
            FROM email_candidate ec
            JOIN person p ON p.id = ec.person_id
            JOIN company c ON c.id = p.company_id
            WHERE ec.evidence_tier = 'A'
              AND c.domain IS NOT NULL AND c.domain != ''
            ORDER BY ec.id
            """
        ).fetchall()
        for row in rows:
            domain = _normalize_domain(str(row["domain"] or ""))
            email = str(row["email"] or "").strip().lower()
            if not domain or "@" not in email:
                continue
            local, email_dom = email.split("@", 1)
            email_dom = _normalize_domain(email_dom)
            if email_dom != domain and not email_dom.endswith("." + domain):
                continue
            first = str(row["first_name"] or "").strip()
            last = str(row["last_name"] or "").strip()
            if not first or not last or _is_generic_role_sample(local, first, last):
                continue
            contact = Contact(first_name=first, last_name=last, domain=domain)
            cand = EmailCandidate(
                contact=contact,
                email=email,
                source=str(row["source"] or "backfill"),
                evidence_tier="A",
            )
            if record_pattern_sample(conn, contact, cand):
                samples_recorded += 1

        pat_rows = conn.execute("SELECT domain, pattern FROM domain_pattern").fetchall()
        now = clock.utcnow_iso()
        for pat in pat_rows:
            norm_dom = _normalize_domain(str(pat["domain"] or ""))
            if not norm_dom:
                continue
            cur = conn.execute(
                """
                UPDATE site_intelligence
                SET email_pattern=?, updated_at=?
                WHERE domain=? AND COALESCE(email_pattern, '') != ?
                """,
                (pat["pattern"], now, norm_dom, pat["pattern"]),
            )
            ledger_synced += int(cur.rowcount or 0)
        conn.commit()
        total_patterns = int(conn.execute("SELECT COUNT(*) FROM domain_pattern").fetchone()[0])
    finally:
        conn.close()
    return {
        "samples_recorded": samples_recorded,
        "ledger_synced": ledger_synced,
        "total_domain_patterns": total_patterns,
    }


def gather_postprocess_snapshot(db_path: Path, *, since_day: str | None = None) -> dict[str, Any]:
    """Assemble structured DB + JS ledger + research run telemetry for analysis."""
    day = since_day or datetime.now(UTC).date().isoformat()
    conn = connect(db_path)
    try:
        init_schema(conn)
        ensure_site_intel_schema(conn)
        counts = {
            "companies": int(conn.execute("SELECT COUNT(*) FROM company").fetchone()[0]),
            "jobs": int(conn.execute("SELECT COUNT(*) FROM job").fetchone()[0]),
            "people": int(conn.execute("SELECT COUNT(*) FROM person").fetchone()[0]),
            "email_candidates": int(
                conn.execute("SELECT COUNT(*) FROM email_candidate").fetchone()[0]
            ),
            "found_on_web_emails": int(
                conn.execute(
                    "SELECT COUNT(*) FROM email_candidate WHERE found_on_web=1"
                ).fetchone()[0]
            ),
            "drafts": int(conn.execute("SELECT COUNT(*) FROM draft").fetchone()[0]),
            "outreach_total": int(conn.execute("SELECT COUNT(*) FROM outreach").fetchone()[0]),
            "outreach_today": int(
                conn.execute("SELECT COUNT(*) FROM outreach WHERE sent_at >= ?", (day,)).fetchone()[
                    0
                ]
            ),
            "suppression": int(conn.execute("SELECT COUNT(*) FROM suppression").fetchone()[0]),
            "domain_patterns": int(
                conn.execute("SELECT COUNT(*) FROM domain_pattern").fetchone()[0]
            ),
        }

        arch_rows = conn.execute(
            """
            SELECT js_architecture, preferred_tier, COUNT(*) AS domains,
                   SUM(visits) AS visits, SUM(fast_path_hits) AS fast_hits,
                   SUM(tokens_saved) AS tokens_saved
            FROM site_intelligence
            GROUP BY js_architecture, preferred_tier
            ORDER BY domains DESC, visits DESC
            """
        ).fetchall()

        top_sites = [
            {
                k: v
                for k, v in {
                    "domain": r["domain"],
                    "arch": r["js_architecture"],
                    "tier": r["preferred_tier"],
                    "people_paths": json.loads(r["people_paths_json"] or "[]")[:3],
                    "email_pattern": r["email_pattern"],
                    "visits": r["visits"],
                    "fast_hits": r["fast_path_hits"],
                    "tokens_saved": r["tokens_saved"],
                }.items()
                if v not in ("", [])
            }
            for r in conn.execute(
                """
                SELECT domain, js_architecture, preferred_tier, people_paths_json,
                       email_pattern, visits, fast_path_hits, tokens_saved
                FROM site_intelligence
                ORDER BY fast_path_hits DESC, visits DESC
                LIMIT 6
                """
            ).fetchall()
        ]

        stop_reasons = [
            {"stop_reason": r["stop_reason"] or "(empty)", "runs": r["n"]}
            for r in conn.execute(
                """
                SELECT stop_reason, COUNT(*) AS n
                FROM research_run
                WHERE started_at >= ?
                GROUP BY stop_reason
                ORDER BY n DESC
                """,
                (day,),
            ).fetchall()
        ]

        run_agg = conn.execute(
            """
            SELECT COUNT(*) AS runs,
                   COALESCE(SUM(queries_used), 0) AS queries,
                   COALESCE(SUM(hits_seen), 0) AS hits,
                   COALESCE(SUM(pages_fetched), 0) AS pages,
                   COALESCE(SUM(llm_tokens), 0) AS tokens
            FROM research_run
            WHERE started_at >= ?
            """,
            (day,),
        ).fetchone()

        job_sources = [
            {"source": r["source"], "jobs": r["n"]}
            for r in conn.execute(
                "SELECT source, COUNT(*) AS n FROM job GROUP BY source ORDER BY n DESC LIMIT 12"
            ).fetchall()
        ]

        now_iso = clock.utcnow_iso()
        paused_domains = [
            {"host": r["host"], "reason": r["pause_reason"], "until": r["paused_until"]}
            for r in conn.execute(
                """
                SELECT host, pause_reason, paused_until
                FROM domain_state
                WHERE paused_until IS NOT NULL AND paused_until > ?
                ORDER BY paused_until DESC LIMIT 15
                """,
                (now_iso,),
            ).fetchall()
        ]

        patterns = [
            {"domain": r["domain"], "pattern": r["pattern"], "samples": r["sample_count"]}
            for r in conn.execute(
                "SELECT domain, pattern, sample_count FROM domain_pattern "
                "ORDER BY sample_count DESC LIMIT 12"
            ).fetchall()
        ]
        spanning_sources = [
            {
                "host": r["host"],
                "kind": r["source_kind"],
                "info": json.loads(r["info_types_json"] or "[]"),
                "visits": r["visits"],
                "people": r["people_found"],
                "emails": r["emails_found"],
                "score": r["yield_score"],
            }
            for r in conn.execute(
                """
                SELECT host, source_kind, info_types_json, visits,
                       people_found, emails_found, yield_score
                FROM discovered_source
                WHERE dork_enabled = 1
                ORDER BY yield_score DESC, visits DESC
                LIMIT 10
                """
            ).fetchall()
        ]
    finally:
        conn.close()

    plain_text_samples = extract_page_plain_text_samples(db_path, limit=5)

    return {
        "day": day,
        "counts": counts,
        "site_architecture_summary": [dict(r) for r in arch_rows],
        "top_site_intelligence": top_sites,
        "spanning_sources_top": spanning_sources,
        "page_plain_text_samples": plain_text_samples,
        "research_summary_today": {
            "runs": int(run_agg["runs"] or 0),
            "queries_used": int(run_agg["queries"] or 0),
            "hits_seen": int(run_agg["hits"] or 0),
            "pages_fetched": int(run_agg["pages"] or 0),
            "llm_tokens": int(run_agg["tokens"] or 0),
            "stop_reasons": stop_reasons,
        },
        "job_sources": job_sources,
        "active_domain_pauses": paused_domains,
        "learned_domain_patterns": patterns,
    }


def _fallback_analysis(snapshot: dict[str, Any]) -> PostprocessAnalysis:
    c = snapshot["counts"]
    rr = snapshot["research_summary_today"]
    return PostprocessAnalysis(
        executive_summary=(
            f"Snapshot for {snapshot['day']}: {c['companies']} companies, {c['jobs']} jobs, "
            f"{c['people']} people, {c['found_on_web_emails']} web emails, "
            f"{c['outreach_total']} cumulative outreach ({c['outreach_today']} today), "
            f"and {c['domain_patterns']} learned domain patterns."
        ),
        js_architecture_findings=[
            f"{row['js_architecture']} (tier {row['preferred_tier']}): "
            f"{row['domains']} domains, {row['visits']} visits, {row['fast_hits']} fast hits"
            for row in snapshot["site_architecture_summary"][:6]
        ],
        discovered_site_findings=[
            f"{p['domain']}: pattern={p['pattern']} (samples={p['samples']})"
            for p in snapshot["learned_domain_patterns"][:8]
        ],
        bottlenecks_and_root_causes=[
            f"Research stop reason {s['stop_reason']}: {s['runs']} run(s)"
            for s in rr["stop_reasons"][:5]
        ],
        next_run_actions=[
            "Review paused domains (e.g. github.com) and run `clear-pauses` before restarting.",
            "Keep Qwythos-9B isolated to offline `konnekt postprocess` and Qwen 3.5 on live.",
        ],
    )


def _render_report_markdown(
    *,
    hygiene: dict[str, int],
    patterns: dict[str, int],
    snapshot: dict[str, Any],
    analysis: PostprocessAnalysis,
    llm_used: bool,
    llm_model: str | None,
    llm_error: str | None,
) -> str:
    c = snapshot["counts"]
    rr = snapshot["research_summary_today"]
    lines = [
        f"# Konnekt Post-Processing & Ledger Analysis ({snapshot['day']})",
        "",
        f"- **Generated (UTC):** {clock.utcnow_iso()}",
        f"- **Analysis Model:** `{llm_model or 'deterministic-fallback'}` (`llm_used={llm_used}`)",
    ]
    if llm_error:
        lines.append(f"- **LLM Note:** `{llm_error}`")
    lines.extend(
        [
            "",
            "## 1. Ledger Hygiene & Pattern Backfill",
            f"- Removed non-company domains from `site_intelligence`: "
            f"**{hygiene['removed_domains']}**",
            f"- Cleaned noisy search/redirect `link_hints_json` rows: "
            f"**{hygiene['cleaned_hints_rows']}**",
            f"- Cleared blind empty `/about` `people_paths_json` rows: "
            f"**{hygiene['cleared_empty_people_paths']}**",
            f"- Tier-A email pattern samples recorded: **{patterns['samples_recorded']}**",
            f"- `site_intelligence.email_pattern` rows synced: "
            f"**{patterns['ledger_synced']}** (total `domain_pattern`: "
            f"**{patterns['total_domain_patterns']}**)",
            "",
            "## 2. Database & Run Telemetry Snapshot",
            f"- Companies: **{c['companies']}** | Jobs: **{c['jobs']}** "
            f"| People: **{c['people']}**",
            f"- Email candidates: **{c['email_candidates']}** "
            f"(`found_on_web=1`: **{c['found_on_web_emails']}**)",
            f"- Drafts: **{c['drafts']}** | Cumulative Outreach: **{c['outreach_total']}** "
            f"(Today: **{c['outreach_today']}**) | Suppression: **{c['suppression']}**",
            f"- Today's `research_run`: **{rr['runs']}** runs | queries=**{rr['queries_used']}** "
            f"| hits=**{rr['hits_seen']}** | pages=**{rr['pages_fetched']}** "
            f"| tokens=**{rr['llm_tokens']}**",
            "",
            "## 3. Executive Summary",
            analysis.executive_summary,
            "",
            "## 4. JS Architecture & Ledger Findings",
            *[f"- {item}" for item in analysis.js_architecture_findings],
            "",
            "## 5. Discovered Sites & Domain Patterns",
            *[f"- {item}" for item in analysis.discovered_site_findings],
            "",
            "## 6. Bottlenecks & Root Causes",
            *[f"- {item}" for item in analysis.bottlenecks_and_root_causes],
            "",
            "## 7. Next Run Actions",
            *[f"- {item}" for item in analysis.next_run_actions],
            "",
        ]
    )
    return "\n".join(lines)


def _load_deep_seen_urls(output_dir: Path) -> set[str]:
    seen: set[str] = set()
    jsonl_path = output_dir / "postprocess_deep_findings.jsonl"
    if jsonl_path.exists():
        for line in jsonl_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line.strip():
                continue
            try:
                u = str(json.loads(line).get("url") or "").strip()
                if u:
                    seen.add(u)
            except ValueError:
                continue
    seen_txt = output_dir / "postprocess_deep_seen.txt"
    if seen_txt.exists():
        for line in seen_txt.read_text(encoding="utf-8", errors="ignore").splitlines():
            u = line.strip()
            if u:
                seen.add(u)
    return seen


def _record_deep_seen_url(output_dir: Path, url: str) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    with (output_dir / "postprocess_deep_seen.txt").open("a", encoding="utf-8") as fh:
        fh.write(url.strip() + "\n")


# Keep glassdoor/naukri/indeed (rich job-posting intel, tech stack, hiring signals & stealth clues).
_ZERO_YIELD_DEEP_HOSTS: tuple[str, ...] = (
    "instahyre.com",
    "hirist.com",
    "hirist.tech",
    "himalayas.app",
    "unstop.com",
    "cutshort.io",
    "foundit.in",
)


def _load_deep_candidates(
    db_path: Path, limit: int, *, seen_urls: set[str] | None = None
) -> list[tuple[str, str, Path]]:
    conn = connect(db_path)
    try:
        init_schema(conn)
        ensure_site_intel_schema(conn)
        rows = conn.execute(
            "SELECT host, url, body_path FROM page "
            "WHERE body_path IS NOT NULL AND body_path != '' "
            "AND blocked = 0 AND status_code IN (200, 202) "
            "ORDER BY id DESC"
        ).fetchall()
    finally:
        conn.close()

    candidates: list[tuple[str, str, Path]] = []
    skip = seen_urls or set()
    for r in rows:
        host = _normalize_domain(str(r["host"] or ""))
        url = str(r["url"] or "").strip()
        if not host or not url or url in skip:
            continue
        if any(host == z or host.endswith("." + z) for z in _ZERO_YIELD_DEEP_HOSTS):
            continue
        low_path = url.lower().split("?", 1)[0].rstrip("/")
        if low_path.endswith(("/robots.txt", ".xml")) or "sitemap" in low_path:
            continue
        candidates.append((host, url, Path(str(r["body_path"]))))
        if limit > 0 and len(candidates) >= limit:
            break
    return candidates


def _read_plain_text(bp: Path) -> str:
    if not bp.exists():
        return ""
    try:
        raw = bp.read_text(encoding="utf-8", errors="ignore")
        if raw.lstrip().startswith("<?xml"):
            return ""
        text = BeautifulSoup(raw[:40_000], "lxml").get_text(" ", strip=True)
    except Exception:  # noqa: BLE001
        return ""
    return text[:3200] if len(text) >= 60 else ""


def _load_deep_pages(
    db_path: Path, limit: int, *, seen_urls: set[str] | None = None
) -> list[tuple[str, str, str]]:
    items: list[tuple[str, str, str]] = []
    for host, url, bp in _load_deep_candidates(db_path, limit=0, seen_urls=seen_urls):
        text = _read_plain_text(bp)
        if text:
            items.append((host, url, text))
            if limit > 0 and len(items) >= limit:
                break
    return items


def _step_log(step: str, msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [{step}] {msg}", flush=True)


def promote_deep_findings_to_db(db_path: Path, jsonl_path: Path) -> dict[str, int]:
    """Promote clean people & web emails from deep JSONL findings into SQLite tables."""
    from konnekt.sources.people import (
        _is_probable_name,
        is_academic_email,
        is_student_or_intern_profile,
    )
    from konnekt.stages.people_e2e import _split_name
    from konnekt.stages.perpetual import _is_clean_email
    from konnekt.stages.research import is_personal_email

    if not jsonl_path.exists():
        return {"people_added": 0, "emails_added": 0}

    conn = connect(db_path)
    people_added = 0
    emails_added = 0
    try:
        init_schema(conn)
        comp_rows = conn.execute(
            "SELECT id, name, domain FROM company WHERE domain IS NOT NULL AND domain != ''"
        ).fetchall()
        by_domain = {_normalize_domain(str(r["domain"])): int(r["id"]) for r in comp_rows}
        by_name = {
            str(r["name"] or "").strip().lower(): int(r["id"])
            for r in comp_rows
            if len(str(r["name"] or "").strip()) >= 3
        }
        now = clock.utcnow_iso()

        def _match_company(host: str, url: str, notes: str) -> int | None:
            nh = _normalize_domain(host)
            if nh in by_domain:
                return by_domain[nh]
            for dom, cid in by_domain.items():
                if dom and (nh.endswith("." + dom) or dom in url.lower()):
                    return cid
            low_ctx = f"{url} {notes}".lower()
            for cname, cid in by_name.items():
                if len(cname) >= 5 and cname in low_ctx:
                    return cid
            return None

        for raw_line in jsonl_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not raw_line.strip():
                continue
            try:
                rec = json.loads(raw_line)
            except ValueError:
                continue
            host = str(rec.get("host") or "")
            url = str(rec.get("url") or "")
            notes = str(rec.get("notes") or "")
            cid = _match_company(host, url, notes)
            if cid is None:
                continue

            matched_pids: list[tuple[int, str]] = []
            for p_raw in rec.get("people") or []:
                text = str(p_raw or "").strip()
                if not text:
                    continue
                if " - " in text:
                    pname, ptitle = [x.strip() for x in text.split(" - ", 1)]
                else:
                    pname, ptitle = text, "Team Member"
                if not _is_probable_name(pname) or is_student_or_intern_profile(ptitle, notes):
                    continue
                first, last = _split_name(pname)
                if not first:
                    continue
                existing = conn.execute(
                    "SELECT id FROM person WHERE company_id=? "
                    "AND LOWER(COALESCE(first_name,''))=? AND LOWER(COALESCE(last_name,''))=?",
                    (cid, first.lower(), last.lower()),
                ).fetchone()
                if existing:
                    pid = int(existing["id"])
                else:
                    cur = conn.execute(
                        "INSERT INTO person(company_id, first_name, last_name, title, "
                        "role_class, status, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, 'other', 'new', ?, ?)",
                        (cid, first, last, ptitle[:120], now, now),
                    )
                    pid = int(cur.lastrowid)
                    people_added += 1
                matched_pids.append((pid, pname.lower()))

            for em_raw in rec.get("emails") or []:
                em = str(em_raw or "").strip().lower()
                if not _is_clean_email(em) or "users.noreply.github.com" in em:
                    continue
                if is_academic_email(em) or is_student_or_intern_profile("", notes):
                    continue
                if "gserviceaccount.com" in em:
                    continue
                local, em_dom = em.split("@", 1)
                if _is_generic_role_sample(local):
                    continue
                target_cid = by_domain.get(_normalize_domain(em_dom), cid)
                target_pid: int | None = None
                for pid, pname_low in matched_pids:
                    toks = [t for t in pname_low.split() if len(t) >= 3]
                    if toks and any(t in local for t in toks):
                        target_pid = pid
                        break
                if target_pid is None and matched_pids and len(matched_pids) == 1:
                    target_pid = matched_pids[0][0]
                if target_pid is None:
                    prow = conn.execute(
                        "SELECT id FROM person WHERE company_id=? ORDER BY id ASC LIMIT 1",
                        (target_cid,),
                    ).fetchone()
                    if prow:
                        target_pid = int(prow["id"])
                if target_pid is None:
                    continue
                is_pers = is_personal_email(em)
                cur = conn.execute(
                    "INSERT OR IGNORE INTO email_candidate("
                    "person_id, email, source, evidence_tier, found_on_web, catch_all_domain, "
                    "verification_method, verification_verdict, confidence, notes, created_at"
                    ") VALUES (?, ?, 'qwythos_deep', ?, 1, 0, 'web_published', 'found_on_web', "
                    "?, ?, ?)",
                    (
                        target_pid,
                        em,
                        "B" if is_pers else "A",
                        0.82 if is_pers else 0.88,
                        f"deep_jsonl:{url[:140]}",
                        now,
                    ),
                )
                if cur.rowcount:
                    emails_added += 1
        conn.commit()
    finally:
        conn.close()
    return {"people_added": people_added, "emails_added": emails_added}


def _sync_site_intel_note(db_path: Path, *, host: str, finding: DeepPageFinding) -> None:
    merged_note = " | ".join(
        p
        for p in (
            finding.processed_summary,
            f"site:{finding.site_intel}" if finding.site_intel else "",
            f"angle:{finding.cold_mail_angle}" if finding.cold_mail_angle else "",
            f"antibot:{finding.anti_bot_signals}" if finding.anti_bot_signals else "",
            finding.notes,
        )
        if p
    )
    if merged_note and not is_non_company_ledger_domain(host):
        conn = connect(db_path)
        try:
            ensure_site_intel_schema(conn)
            conn.execute(
                "UPDATE site_intelligence SET notes=?, updated_at=? WHERE domain=?",
                (merged_note[:600], clock.utcnow_iso(), host),
            )
            conn.commit()
        finally:
            conn.close()


def _persist_deep_finding(
    db_path: Path,
    jsonl_path: Path,
    *,
    host: str,
    url: str,
    finding: DeepPageFinding,
) -> None:
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": clock.utcnow_iso(),
        "host": host,
        "url": url,
        "people": finding.people,
        "emails": finding.emails,
        "processed_summary": finding.processed_summary,
        "site_intel": finding.site_intel,
        "search_heuristics": finding.search_heuristics,
        "cold_mail_angle": finding.cold_mail_angle,
        "anti_bot_signals": finding.anti_bot_signals,
        "notes": finding.notes,
    }
    with jsonl_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    _sync_site_intel_note(db_path, host=host, finding=finding)


def export_kaggle_corpus(
    settings: Settings,
    *,
    bundle_dir: Path | None = None,
    limit: int = 0,
) -> dict[str, Any]:
    """Export unseen 200-OK plain-text pages into a Kaggle-ready JSONL + zip bundle."""
    target_dir = bundle_dir or (settings.output_dir / "kaggle_qwythos_bundle")
    target_dir.mkdir(parents=True, exist_ok=True)
    seen_urls = _load_deep_seen_urls(settings.output_dir)
    candidates = _load_deep_candidates(settings.db_path, limit=0, seen_urls=seen_urls)

    jsonl_path = target_dir / "unseen_pages.jsonl"
    zip_path = target_dir / "qwythos_corpus_bundle.zip"
    total_cands = len(candidates)
    _step_log(
        "EXPORT",
        f"Extracting clean plain text from {total_cands} unseen cached pages...",
    )
    pages_written = 0
    total_chars = 0
    with jsonl_path.open("w", encoding="utf-8") as fh:
        for scan_idx, (host, url, bp) in enumerate(candidates, start=1):
            text = _read_plain_text(bp)
            if text:
                pages_written += 1
                total_chars += len(text)
                fh.write(
                    json.dumps(
                        {"idx": pages_written, "host": host, "url": url, "text": text},
                        ensure_ascii=True,
                    )
                    + "\n"
                )
            if scan_idx % 250 == 0 or scan_idx == total_cands:
                fh.flush()
                _step_log(
                    "EXPORT",
                    f"Scanned {scan_idx}/{total_cands} -> exported={pages_written} "
                    f"({total_chars // 1000}K chars)",
                )
            if limit > 0 and pages_written >= limit:
                fh.flush()
                break

    manifest = {
        "created_at": clock.utcnow_iso(),
        "pages": pages_written,
        "total_chars": total_chars,
        "skipped_already_seen": len(seen_urls),
        "model": settings.llm_postprocess_model or settings.llm_local_model,
    }
    (target_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(jsonl_path, arcname="unseen_pages.jsonl")
        zf.write(target_dir / "manifest.json", arcname="manifest.json")

    return {
        "bundle_dir": str(target_dir),
        "jsonl_path": str(jsonl_path),
        "zip_path": str(zip_path),
        "pages": pages_written,
        "total_chars": total_chars,
        "skipped_seen": len(seen_urls),
    }


def _find_kaggle_import_source(settings: Settings, explicit: Path | None) -> Path:
    if explicit is not None:
        if not explicit.exists():
            raise FileNotFoundError(f"Kaggle import source not found: {explicit}")
        return explicit
    search_dirs = [
        Path.home() / "Downloads",
        settings.input_dir,
        Path("kaggle"),
        settings.output_dir,
    ]
    candidates: list[Path] = []
    for d in search_dirs:
        if not d.is_dir():
            continue
        for pat in ("qwythos_intel_output*.zip", "postprocess_deep_findings*.jsonl"):
            target_out = (settings.output_dir / "postprocess_deep_findings.jsonl").resolve()
            for p in d.glob(pat):
                if p.resolve() == target_out:
                    continue
                candidates.append(p)
    if not candidates:
        raise FileNotFoundError(
            "No Kaggle Qwythos output found in Downloads, data/input, kaggle/, or data/output/. "
            "Pass --path <file-or-dir>."
        )
    return max(candidates, key=lambda p: p.stat().st_mtime)


def import_kaggle_findings(
    settings: Settings,
    *,
    input_path: Path | None = None,
) -> dict[str, Any]:
    """Import Kaggle Qwythos JSONL/zip findings into local checkpoints and konnekt.db."""
    src = _find_kaggle_import_source(settings, input_path)
    findings_lines: list[str] = []
    seen_lines: list[str] = []

    if src.is_file() and src.suffix.lower() == ".zip":
        with zipfile.ZipFile(src, "r") as zf:
            for name in zf.namelist():
                base = Path(name).name
                if base == "postprocess_deep_findings.jsonl":
                    findings_lines.extend(
                        zf.read(name).decode("utf-8", errors="ignore").split("\n")
                    )
                elif base in {"postprocess_deep_seen.txt", "postprocess_deep_seen_urls.txt"}:
                    seen_lines.extend(
                        zf.read(name).decode("utf-8", errors="ignore").split("\n")
                    )
    elif src.is_dir():
        f_file = src / "postprocess_deep_findings.jsonl"
        if f_file.exists():
            findings_lines.extend(f_file.read_text(encoding="utf-8", errors="ignore").split("\n"))
        for s_name in ("postprocess_deep_seen.txt", "postprocess_deep_seen_urls.txt"):
            s_file = src / s_name
            if s_file.exists():
                seen_lines.extend(s_file.read_text(encoding="utf-8", errors="ignore").split("\n"))
    else:
        findings_lines.extend(src.read_text(encoding="utf-8", errors="ignore").split("\n"))

    settings.output_dir.mkdir(parents=True, exist_ok=True)
    target_jsonl = settings.output_dir / "postprocess_deep_findings.jsonl"
    existing_keys: set[tuple[str, str]] = set()
    if target_jsonl.exists():
        with target_jsonl.open("r", encoding="utf-8", errors="ignore") as tfh:
            for raw in tfh:
                if not raw.strip():
                    continue
                try:
                    rec = json.loads(raw)
                    existing_keys.add((str(rec.get("host") or ""), str(rec.get("url") or "")))
                except ValueError:
                    continue

    added_records = 0
    new_records: list[dict[str, Any]] = []
    batch_jsonl = settings.output_dir / "_kaggle_import_batch.jsonl"
    with target_jsonl.open("a", encoding="utf-8") as out_fh, batch_jsonl.open(
        "w", encoding="utf-8"
    ) as batch_fh:
        for raw in findings_lines:
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            host = str(rec.get("host") or "").strip()
            url = str(rec.get("url") or "").strip()
            if not url or (host, url) in existing_keys:
                continue
            existing_keys.add((host, url))
            line = json.dumps(rec, ensure_ascii=False)
            out_fh.write(line + "\n")
            batch_fh.write(line + "\n")
            new_records.append(rec)
            added_records += 1
            seen_lines.append(url)
            if host:
                _sync_site_intel_note(
                    settings.db_path,
                    host=host,
                    finding=DeepPageFinding(
                        people=list(rec.get("people") or []),
                        emails=list(rec.get("emails") or []),
                        processed_summary=str(rec.get("processed_summary") or ""),
                        site_intel=str(rec.get("site_intel") or ""),
                        search_heuristics=list(rec.get("search_heuristics") or []),
                        cold_mail_angle=str(rec.get("cold_mail_angle") or ""),
                        anti_bot_signals=str(rec.get("anti_bot_signals") or ""),
                        notes=str(rec.get("notes") or ""),
                    ),
                )

    already_seen = _load_deep_seen_urls(settings.output_dir)
    new_seen_urls = 0
    for u in seen_lines:
        cu = u.strip()
        if cu and cu not in already_seen:
            _record_deep_seen_url(settings.output_dir, cu)
            already_seen.add(cu)
            new_seen_urls += 1

    promo = promote_deep_findings_to_db(settings.db_path, batch_jsonl)
    if batch_jsonl.exists():
        batch_jsonl.unlink()
    clean_site_intelligence_ledger(settings.db_path)
    patterns = backfill_domain_patterns(settings.db_path)
    sources = build_spanning_source_ledger(settings.db_path)
    kb_entries = write_knowledge_base_report(
        target_jsonl, settings.output_dir / "postprocess_knowledge_base.md"
    )
    return {
        "source": str(src),
        "records_imported": added_records,
        "seen_urls_added": new_seen_urls,
        "people_promoted": promo["people_added"],
        "emails_promoted": promo["emails_added"],
        "total_domain_patterns": patterns["total_domain_patterns"],
        "dork_enabled_sources": sources["dork_enabled_sources"],
        "knowledge_base_entries": kb_entries,
    }


def _finding_has_content(obj: DeepPageFinding | DeepChunkItem | None) -> bool:
    return bool(
        obj
        and (
            obj.people
            or obj.emails
            or obj.processed_summary
            or obj.site_intel
            or obj.search_heuristics
            or obj.cold_mail_angle
            or obj.anti_bot_signals
            or obj.notes
        )
    )


def write_knowledge_base_report(jsonl_path: Path, out_path: Path) -> int:
    """Render processed text dumps, site intel, search heuristics, angles, & stealth notes."""
    if not jsonl_path.exists():
        return 0
    records: list[dict[str, Any]] = []
    for raw_line in jsonl_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not raw_line.strip():
            continue
        try:
            records.append(json.loads(raw_line))
        except ValueError:
            continue
    if not records:
        return 0
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Konnekt Processed Knowledge Base & Scraping Playbook",
        "",
        f"- **Updated (UTC):** {clock.utcnow_iso()}",
        f"- **Total findings entries:** **{len(records)}**",
        "",
    ]
    for rec in reversed(records[-250:]):
        host = rec.get("host") or "unknown"
        url = rec.get("url") or ""
        lines.append(f"## {host} — `{url[:110]}`")
        if rec.get("processed_summary"):
            lines.append(f"- **Summary / Intel:** {rec['processed_summary']}")
        if rec.get("people"):
            lines.append(f"- **People:** {', '.join(str(x) for x in rec['people'][:8])}")
        if rec.get("emails"):
            lines.append(f"- **Emails:** {', '.join(str(x) for x in rec['emails'][:8])}")
        if rec.get("site_intel"):
            lines.append(f"- **Site Intelligence:** {rec['site_intel']}")
        if rec.get("search_heuristics"):
            heur_txt = ", ".join(str(x) for x in rec["search_heuristics"][:6])
            lines.append(f"- **Search Heuristics:** {heur_txt}")
        if rec.get("cold_mail_angle"):
            lines.append(f"- **Cold Mail Angle:** {rec['cold_mail_angle']}")
        if rec.get("anti_bot_signals"):
            lines.append(f"- **Anti-Bot / Stealth Notes:** {rec['anti_bot_signals']}")
        if rec.get("notes") and not rec.get("processed_summary"):
            lines.append(f"- **Notes:** {rec['notes']}")
        lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return len(records)


async def run_deep_page_pass(
    settings: Settings,
    *,
    limit: int = 0,
    chunk_size: int = 8,
    timeout_seconds: float = 300.0,
) -> dict[str, int]:
    """Stream Qwythos-9B over cached pages in batched chunks with URL checkpointing."""
    import time

    _step_log(
        "DEEP",
        "Querying unseen cached 200/202-OK URLs from SQLite (with URL checkpointing)...",
    )
    seen_urls = _load_deep_seen_urls(settings.output_dir)
    candidates = _load_deep_candidates(settings.db_path, limit, seen_urls=seen_urls)
    total = len(candidates)
    out_jsonl = settings.output_dir / "postprocess_deep_findings.jsonl"
    eff_chunk_size = max(1, int(chunk_size or 1))
    _step_log(
        "DEEP",
        f"Loaded {total} unseen URLs (skipped {len(seen_urls)} checkpointed URLs, "
        f"chunk_size={eff_chunk_size}). Streaming findings to terminal and {out_jsonl}...",
    )
    client = LLMClient(settings)
    processed = 0
    findings = 0
    single_sys_prompt = (
        "Build a structured knowledge-base record from this web page (not just emails). "
        "Extract ONLY facts literally present in the text: "
        "(1) people (Name - Role), (2) emails, "
        "(3) processed_summary (clean company/job/product/stack/stipend intel, 1-3 sentences), "
        "(4) site_intel (rendering/JS clues, paths, pagination/API hints), "
        "(5) search_heuristics (queries, dork hosts, cross-site leads for future searches), "
        "(6) cold_mail_angle (concrete outreach hook grounded in product/hiring/tech details), "
        "(7) anti_bot_signals (challenges, login walls, rate limits, stealth clues)."
    )
    chunk_sys_prompt = (
        "Build structured knowledge-base records for EACH numbered page chunk below (not just "
        "emails). Ground every field strictly in that page's text: people (Name - Role), emails, "
        "processed_summary (company/job/stack/stipend intel), site_intel (JS/paths/API hints), "
        "search_heuristics (future queries/dork hosts/cross-site clues), cold_mail_angle (grounded "
        "outreach hook), and anti_bot_signals (login/challenge/rate-limit/stealth observations). "
        "Return one DeepChunkItem per page idx that has any useful intel."
    )

    # Materialize readable items so empty/XML pages checkpoint without wasting LLM calls.
    readable_items: list[tuple[int, str, str, str]] = []
    for idx, (host, url, bp) in enumerate(candidates, start=1):
        text = _read_plain_text(bp)
        if not text:
            _record_deep_seen_url(settings.output_dir, url)
            continue
        readable_items.append((idx, host, url, text))

    async def _run_single(item: tuple[int, str, str, str]) -> None:
        nonlocal processed, findings
        idx, host, url, text = item
        processed += 1
        t0 = time.monotonic()
        _step_log("DEEP", f"[{idx}/{total}] Sending {host} ({len(text)} chars) to Qwythos-9B...")
        try:
            res = await client.chat_json(
                single_sys_prompt,
                f"HOST: {host}\nURL: {url}\nTEXT:\n{text}",
                DeepPageFinding,
                temperature=0.0,
                prompt_version="postprocess-deep-v1",
                role="postprocess",
                max_tokens=420,
                timeout_override=min(timeout_seconds, 180.0),
            )
            dt = time.monotonic() - t0
            if _finding_has_content(res):
                findings += 1
                _persist_deep_finding(
                    settings.db_path, out_jsonl, host=host, url=url, finding=res
                )
                snippet = (res.processed_summary or res.cold_mail_angle or res.notes)[:100]
                _step_log(
                    "DEEP",
                    f"[{idx}/{total}] ({dt:.1f}s) HIT {host} ({url[:65]}) -> "
                    f"people={res.people[:3]} emails={res.emails[:3]} intel={snippet!r}",
                )
            else:
                _step_log("DEEP", f"[{idx}/{total}] ({dt:.1f}s) {host} -> (no new contacts)")
            _record_deep_seen_url(settings.output_dir, url)
        except (LLMNotConfigured, LLMOutputError) as exc:
            dt = time.monotonic() - t0
            _step_log("DEEP", f"[{idx}/{total}] ({dt:.1f}s) {host} -> SKIP ({type(exc).__name__})")
            _record_deep_seen_url(settings.output_dir, url)

    if eff_chunk_size == 1:
        for item in readable_items:
            await _run_single(item)
        return {"eligible": total, "processed": processed, "with_findings": findings}

    # Build character-bounded chunks (~22k chars max) so GPU context stays bounded.
    chunks: list[list[tuple[int, str, str, str]]] = []
    cur_batch: list[tuple[int, str, str, str]] = []
    cur_chars = 0
    for item in readable_items:
        item_len = len(item[3]) + 160
        if cur_batch and (len(cur_batch) >= eff_chunk_size or cur_chars + item_len > 22_000):
            chunks.append(cur_batch)
            cur_batch = []
            cur_chars = 0
        cur_batch.append(item)
        cur_chars += item_len
    if cur_batch:
        chunks.append(cur_batch)

    total_chunks = len(chunks)
    for c_idx, batch in enumerate(chunks, start=1):
        if len(batch) == 1:
            await _run_single(batch[0])
            continue
        blocks = [
            f"=== PAGE {pos} ===\nHOST: {h}\nURL: {u}\nTEXT:\n{txt}"
            for pos, (_orig_idx, h, u, txt) in enumerate(batch, start=1)
        ]
        user_payload = "\n\n".join(blocks)
        t0 = time.monotonic()
        _step_log(
            "DEEP",
            f"[Chunk {c_idx}/{total_chunks}] Sending {len(batch)} pages "
            f"({len(user_payload)} chars) to Qwythos-9B...",
        )
        try:
            res = await client.chat_json(
                chunk_sys_prompt,
                user_payload,
                DeepChunkFindings,
                temperature=0.0,
                prompt_version="postprocess-deep-chunk-v1",
                role="postprocess",
                max_tokens=min(3600, max(700, 420 * len(batch))),
                timeout_override=max(timeout_seconds, 240.0),
            )
            dt = time.monotonic() - t0
            by_pos = {it.idx: it for it in res.items}
            chunk_hits = 0
            for pos, (orig_idx, host, url, _txt) in enumerate(batch, start=1):
                processed += 1
                it = by_pos.get(pos)
                if _finding_has_content(it):
                    chunk_hits += 1
                    findings += 1
                    _persist_deep_finding(
                        settings.db_path,
                        out_jsonl,
                        host=host,
                        url=url,
                        finding=DeepPageFinding(
                            people=it.people,
                            emails=it.emails,
                            processed_summary=it.processed_summary,
                            site_intel=it.site_intel,
                            search_heuristics=it.search_heuristics,
                            cold_mail_angle=it.cold_mail_angle,
                            anti_bot_signals=it.anti_bot_signals,
                            notes=it.notes,
                        ),
                    )
                    _step_log(
                        "DEEP",
                        f"  [{orig_idx}/{total}] HIT {host} ({url[:60]}) -> "
                        f"people={it.people[:2]} emails={it.emails[:2]} "
                        f"angle={bool(it.cold_mail_angle)} intel={bool(it.processed_summary)}",
                    )
                _record_deep_seen_url(settings.output_dir, url)
            _step_log(
                "DEEP",
                f"[Chunk {c_idx}/{total_chunks}] Done in {dt:.1f}s "
                f"(hits={chunk_hits}/{len(batch)})",
            )
        except LLMNotConfigured as exc:
            _step_log("DEEP", f"[Chunk {c_idx}/{total_chunks}] STOP ({type(exc).__name__})")
            break
        except LLMOutputError as exc:
            _step_log(
                "WARN",
                f"[Chunk {c_idx}/{total_chunks}] JSON failed ({type(exc).__name__}); "
                f"falling back to 1-by-1 for these {len(batch)} pages...",
            )
            for item in batch:
                await _run_single(item)

    return {"eligible": total, "processed": processed, "with_findings": findings}


async def run_postprocess(
    settings: Settings,
    *,
    use_llm: bool = True,
    since_day: str | None = None,
    report_path: Path | None = None,
    timeout_seconds: float = 420.0,
    deep: bool = False,
    deep_limit: int = 0,
    chunk_size: int = 8,
    skip_summary: bool = False,
) -> PostprocessResult:
    """Clean ledgers, backfill patterns, analyze via Qwythos-9B (postprocess), write report."""
    import time

    _step_log("INIT", f"DB={settings.db_path} | output_dir={settings.output_dir}")
    _step_log("STEP 1/5", "Cleaning site_intelligence hints & empty paths (keeping all domains)...")
    hygiene = clean_site_intelligence_ledger(settings.db_path)
    _step_log(
        "STEP 1/5",
        f"Done: removed_domains={hygiene['removed_domains']}, "
        f"cleaned_hints={hygiene['cleaned_hints_rows']}, "
        f"cleared_empty_about={hygiene['cleared_empty_people_paths']}",
    )

    _step_log("STEP 2/5", "Backfilling Tier-A email domain_pattern & syncing site_intelligence...")
    patterns = backfill_domain_patterns(settings.db_path)
    _step_log(
        "STEP 2/5",
        f"Done: new_samples={patterns['samples_recorded']}, "
        f"synced={patterns['ledger_synced']}, total_patterns={patterns['total_domain_patterns']}",
    )

    _step_log("STEP 3/5", "Building discovered_source spanning ledger from pages & trajectories...")
    source_stats = build_spanning_source_ledger(settings.db_path)
    hygiene["sources_recorded"] = source_stats["sources_recorded"]
    hygiene["dork_enabled_sources"] = source_stats["dork_enabled_sources"]
    _step_log(
        "STEP 3/5",
        f"Done: sources_recorded={source_stats['sources_recorded']}, "
        f"dork_enabled={source_stats['dork_enabled_sources']}",
    )

    if deep and use_llm:
        _step_log(
            "STEP 4/5",
            f"Starting --deep chunked Qwythos-9B scan (chunk_size={chunk_size})...",
        )
        deep_stats = await run_deep_page_pass(
            settings,
            limit=deep_limit,
            chunk_size=chunk_size,
            timeout_seconds=min(timeout_seconds, 300.0),
        )
        hygiene["deep_processed"] = deep_stats["processed"]
        hygiene["deep_findings"] = deep_stats["with_findings"]
        _step_log(
            "STEP 4/5",
            f"Deep pass complete: processed={deep_stats['processed']}, "
            f"with_findings={deep_stats['with_findings']}",
        )
    else:
        _step_log("STEP 4/5", "Deep page scan skipped (--deep not set or --no-llm).")

    promo = promote_deep_findings_to_db(
        settings.db_path, settings.output_dir / "postprocess_deep_findings.jsonl"
    )
    hygiene["deep_people_promoted"] = promo["people_added"]
    hygiene["deep_emails_promoted"] = promo["emails_added"]
    kb_count = write_knowledge_base_report(
        settings.output_dir / "postprocess_deep_findings.jsonl",
        settings.output_dir / "postprocess_knowledge_base.md",
    )
    hygiene["knowledge_base_entries"] = kb_count
    if promo["people_added"] or promo["emails_added"]:
        _step_log(
            "PROMOTE",
            f"Promoted from deep JSONL -> people={promo['people_added']}, "
            f"emails={promo['emails_added']}",
        )

    _step_log("STEP 5/5", "Gathering RAG / telemetry snapshot & plain-text page excerpts...")
    snapshot = gather_postprocess_snapshot(settings.db_path, since_day=since_day)
    _step_log(
        "STEP 5/5",
        f"Snapshot ready: {snapshot['counts']['companies']} companies, "
        f"{snapshot['counts']['jobs']} jobs, {snapshot['counts']['people']} people, "
        f"{len(snapshot['spanning_sources_top'])} top spanning sources, "
        f"{len(snapshot['page_plain_text_samples'])} plain-text excerpts.",
    )

    analysis: PostprocessAnalysis | None = None
    llm_used = False
    llm_model = settings.llm_postprocess_model or settings.llm_local_model
    llm_error: str | None = None

    if use_llm and not skip_summary:
        client = LLMClient(settings)
        system_prompt = (
            "You are the offline post-processing analyst for Konnekt (job discovery & outreach). "
            "Analyze the provided JSON telemetry summarizing SQLite totals, the JS ledger "
            "(site_intelligence), learned_domain_patterns, active_domain_pauses, and runs. "
            "Ground every finding strictly in the exact numbers and domains under each key "
            "(do not confuse learned_domain_patterns count with active_domain_pauses or attribute "
            "cruitical.com fast_hits to other sites). "
            "Keep each list to 2-3 crisp items (under 22 words per bullet)."
        )
        user_prompt = json.dumps(snapshot, ensure_ascii=False)
        _step_log(
            "RAG/LLM",
            f"Sending {len(user_prompt)} chars to {llm_model} on Ollama "
            "(runs on GPU so CPU stays low; expect ~2-4 min; check `ollama ps`)...",
        )
        t_llm = time.monotonic()
        try:
            analysis = await client.chat_json(
                system_prompt,
                user_prompt,
                PostprocessAnalysis,
                temperature=0.1,
                prompt_version="postprocess-v1",
                role="postprocess",
                max_tokens=1000,
                timeout_override=timeout_seconds,
            )
            llm_used = True
            _step_log("RAG/LLM", f"Qwythos-9B summary finished in {time.monotonic() - t_llm:.1f}s.")
        except (LLMNotConfigured, LLMOutputError) as exc:
            llm_error = f"{type(exc).__name__}: {str(exc)[:180]}"
            _step_log("WARN", f"Postprocess LLM fallback ({llm_error})")
    elif use_llm and skip_summary:
        _step_log("RAG/LLM", "Summary LLM call skipped (--skip-summary).")

    if analysis is None:
        analysis = _fallback_analysis(snapshot)

    out_path = report_path or (settings.output_dir / "postprocess_latest.md")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    md = _render_report_markdown(
        hygiene=hygiene,
        patterns=patterns,
        snapshot=snapshot,
        analysis=analysis,
        llm_used=llm_used,
        llm_model=llm_model if llm_used else None,
        llm_error=llm_error,
    )
    out_path.write_text(md, encoding="utf-8")
    _step_log("DONE", f"Wrote report to {out_path}")
    return PostprocessResult(
        hygiene_stats=hygiene,
        pattern_stats=patterns,
        snapshot=snapshot,
        analysis=analysis,
        llm_used=llm_used,
        llm_model=llm_model if llm_used else None,
        llm_error=llm_error,
        report_path=out_path,
    )
