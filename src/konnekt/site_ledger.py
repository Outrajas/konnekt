"""Site Intelligence RAG & Architecture Ledger.

Stores per-domain JS architecture, lowest working fetch tier, contact/job URL
paths, and DOM/script hint selectors in SQLite so repeated visits and similar
sites bypass expensive LLM agentic walks (saving CPU, tokens, and requests).
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from konnekt import clock, telemetry
from konnekt.db import connect

_COMMON_SELECTORS: tuple[str, ...] = (
    "script[type='application/ld+json']",
    "script#__NEXT_DATA__",
    "a[href^='mailto:']",
    ".team-member",
    "[class*='team']",
    "[class*='leader']",
    "[class*='founder']",
    "[class*='people']",
    "[class*='staff']",
    "a[href*='github.com/']",
    "a[href*='linkedin.com/in/']",
)


@dataclass
class SiteIntel:
    domain: str
    js_architecture: str = "unknown"
    preferred_tier: int = 1
    people_paths: list[str] = field(default_factory=list)
    job_paths: list[str] = field(default_factory=list)
    hint_selectors: list[str] = field(default_factory=list)
    link_hints: list[str] = field(default_factory=list)
    email_pattern: str = ""
    notes: str = ""
    visits: int = 0
    fast_path_hits: int = 0
    tokens_saved: int = 0
    updated_at: str = ""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the site_intelligence ledger table idempotently."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS site_intelligence (
            domain TEXT PRIMARY KEY,
            js_architecture TEXT NOT NULL DEFAULT 'unknown',
            preferred_tier INTEGER NOT NULL DEFAULT 1,
            people_paths_json TEXT NOT NULL DEFAULT '[]',
            job_paths_json TEXT NOT NULL DEFAULT '[]',
            hint_selectors_json TEXT NOT NULL DEFAULT '[]',
            link_hints_json TEXT NOT NULL DEFAULT '[]',
            email_pattern TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            visits INTEGER NOT NULL DEFAULT 0,
            fast_path_hits INTEGER NOT NULL DEFAULT 0,
            tokens_saved INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_site_intel_arch ON site_intelligence(js_architecture)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS discovered_source (
            host TEXT PRIMARY KEY,
            source_kind TEXT NOT NULL DEFAULT 'unknown',
            info_types_json TEXT NOT NULL DEFAULT '[]',
            visits INTEGER NOT NULL DEFAULT 0,
            people_found INTEGER NOT NULL DEFAULT 0,
            emails_found INTEGER NOT NULL DEFAULT 0,
            personal_emails_found INTEGER NOT NULL DEFAULT 0,
            yield_score REAL NOT NULL DEFAULT 0.0,
            dork_enabled INTEGER NOT NULL DEFAULT 1,
            notes TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def detect_js_architecture(html: str) -> str:
    """Classify the page's rendering/JS architecture without LLM calls."""
    if not html:
        return "unknown"
    low = html[:60_000].lower()
    if any(m in low for m in ("cf-challenge", "just a moment", "checking your browser")):
        return "cloudflare-gated"
    if "akamai" in low and len(low) < 4000:
        return "akamai-gated"
    if "__apollo_state__" in low or "apollostate" in low:
        return "apollo-state"
    if "__next_data__" in low or "/_next/static/" in low:
        return "nextjs-ssr"
    if any(h in low for h in ("boards.greenhouse.io", "jobs.lever.co", "jobs.ashbyhq.com")):
        return "ats-embed"
    if "application/ld+json" in low and ("jobposting" in low or '"person"' in low):
        return "json-ld"
    if "wp-content/" in low:
        return "wordpress"
    # Detect empty SPA shell (<div id="root"></div> with very little visible text)
    if ('id="root"' in low or "id='root'" in low or 'id="app"' in low) and len(
        re.sub(r"<[^>]+>", " ", low).split()
    ) < 40:
        return "spa-csr-shell"
    return "static-ssr"


def detect_hint_selectors(html: str) -> list[str]:
    """Identify DOM selectors and script blocks containing useful signals."""
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    found: list[str] = []
    for selector in _COMMON_SELECTORS:
        try:
            if soup.select_one(selector) is not None:
                found.append(selector)
        except Exception:  # noqa: BLE001
            continue
    return found


def _row_to_intel(row: sqlite3.Row) -> SiteIntel:
    return SiteIntel(
        domain=row["domain"],
        js_architecture=row["js_architecture"] or "unknown",
        preferred_tier=int(row["preferred_tier"] or 1),
        people_paths=json.loads(row["people_paths_json"] or "[]"),
        job_paths=json.loads(row["job_paths_json"] or "[]"),
        hint_selectors=json.loads(row["hint_selectors_json"] or "[]"),
        link_hints=json.loads(row["link_hints_json"] or "[]"),
        email_pattern=row["email_pattern"] or "",
        notes=row["notes"] or "",
        visits=int(row["visits"] or 0),
        fast_path_hits=int(row["fast_path_hits"] or 0),
        tokens_saved=int(row["tokens_saved"] or 0),
        updated_at=row["updated_at"] or "",
    )


def _merge_unique(existing: list[str], additions: list[str], *, limit: int = 24) -> list[str]:
    out = list(existing)
    for item in additions:
        clean = item.strip()
        if clean and clean not in out:
            out.append(clean)
    return out[:limit]


_NON_COMPANY_LEDGER_DOMAINS: tuple[str, ...] = (
    "wikipedia.org",
    "wikidata.org",
    "howstuffworks.com",
    "linkedin.com",
    "wellfound.com",
    "github.com",
    "apps.microsoft.com",
    "glassdoor.com",
    "glassdoor.co.in",
    "indeed.com",
    "naukri.com",
    "instahyre.com",
    "foundit.in",
    "g2.com",
    "crunchbase.com",
    "bing.com",
    "duckduckgo.com",
    "youtube.com",
    "imdb.com",
)

_NOISY_HINT_HOSTS: tuple[str, ...] = (
    "bing.com",
    "duckduckgo.com",
    "google.com",
    "facebook.com",
    "instagram.com",
    "twitter.com",
    "x.com",
    "youtube.com",
    "tiktok.com",
    "wikipedia.org",
)


def is_non_company_ledger_domain(domain: str) -> bool:
    """Return True for third-party portals, wikis, search engines, and job boards."""
    d = _normalize_domain(domain)
    if not d:
        return True
    return any(d == blocked or d.endswith("." + blocked) for blocked in _NON_COMPANY_LEDGER_DOMAINS)


def clean_link_hints(hints: list[str] | None) -> list[str]:
    """Filter out search-engine redirects, dictionary/nav noise, and social domains."""
    out: list[str] = []
    for raw in hints or []:
        url = (raw or "").strip()
        if not url:
            continue
        if url.startswith(("http://", "https://")):
            host = _normalize_domain(url)
            low = url.lower()
            if "/ck/a" in low or "/url?" in low:
                continue
            if any(host == bad or host.endswith("." + bad) for bad in _NOISY_HINT_HOSTS):
                continue
        if url not in out:
            out.append(url)
    return out


def _normalize_domain(domain_or_url: str) -> str:
    raw = (domain_or_url or "").strip().lower()
    if "://" in raw:
        raw = urlsplit(raw).hostname or raw
    return raw.removeprefix("www.").rstrip(".")


def lookup_site_intel(db_path: Path, domain_or_url: str) -> SiteIntel | None:
    domain = _normalize_domain(domain_or_url)
    if not domain or not Path(db_path).exists():
        return None
    conn = connect(db_path)
    try:
        ensure_schema(conn)
        row = conn.execute("SELECT * FROM site_intelligence WHERE domain=?", (domain,)).fetchone()
        return _row_to_intel(row) if row else None
    finally:
        conn.close()


def retrieve_rag_context(
    db_path: Path,
    domain_or_url: str,
    *,
    js_architecture: str = "",
    limit: int = 6,
) -> str:
    """Build a compact RAG hint block from exact domain intel, similar JS archs, & top sources."""
    domain = _normalize_domain(domain_or_url)
    if not domain or not Path(db_path).exists():
        return ""
    conn = connect(db_path)
    try:
        ensure_schema(conn)
        exact_row = conn.execute(
            "SELECT * FROM site_intelligence WHERE domain=?", (domain,)
        ).fetchone()
        lines: list[str] = []
        if exact_row:
            intel = _row_to_intel(exact_row)
            lines.append(
                f"- Exact domain ({intel.domain}): arch={intel.js_architecture}, "
                f"tier={intel.preferred_tier}, people_paths={intel.people_paths[:8]}, "
                f"link_hints={intel.link_hints[:6]}, hints={intel.hint_selectors[:6]}"
            )
            if not js_architecture:
                js_architecture = intel.js_architecture
        if js_architecture and js_architecture != "unknown":
            sim_rows = conn.execute(
                "SELECT * FROM site_intelligence WHERE js_architecture=? AND domain!=? "
                "ORDER BY fast_path_hits DESC, visits DESC LIMIT ?",
                (js_architecture, domain, limit),
            ).fetchall()
            for r in sim_rows:
                sim = _row_to_intel(r)
                if sim.people_paths or sim.hint_selectors:
                    lines.append(
                        f"- Similar {js_architecture} site ({sim.domain}): "
                        f"people_paths={sim.people_paths[:5]}, hints={sim.hint_selectors[:4]}"
                    )
        ds_rows = conn.execute(
            """
            SELECT host, source_kind, yield_score
            FROM discovered_source
            WHERE dork_enabled = 1 AND yield_score > 0
              AND source_kind IN ('people_directory', 'dev_profile', 'press_blog')
            ORDER BY yield_score DESC, emails_found DESC
            LIMIT 8
            """
        ).fetchall()
        if ds_rows:
            hosts_summary = ", ".join(
                f"{r['host']}({r['source_kind']}:{float(r['yield_score']):.1f})"
                for r in ds_rows
            )
            lines.append(f"- High-yield external sources: {hosts_summary}")
        return "\n".join(lines)
    finally:
        conn.close()


def get_walk_heuristics(
    db_path: Path,
    domain_or_url: str,
    *,
    limit: int = 8,
) -> dict[str, object]:
    """Return ledger-derived heuristics (paths, hints, tiers, dead 404 paths, yield hosts)."""
    empty: dict[str, object] = {
        "preferred_tier": 1,
        "js_architecture": "unknown",
        "exact_people_paths": [],
        "similar_people_paths": [],
        "link_hints": [],
        "hint_selectors": [],
        "dead_paths": set(),
        "high_yield_hosts": {},
    }
    domain = _normalize_domain(domain_or_url)
    if not domain or not Path(db_path).exists():
        return empty
    conn = connect(db_path)
    try:
        ensure_schema(conn)
        preferred_tier = 1
        js_arch = "unknown"
        exact_paths: list[str] = []
        link_hints: list[str] = []
        hint_selectors: list[str] = []

        exact_row = conn.execute(
            "SELECT * FROM site_intelligence WHERE domain=?", (domain,)
        ).fetchone()
        if exact_row:
            intel = _row_to_intel(exact_row)
            preferred_tier = intel.preferred_tier or 1
            js_arch = intel.js_architecture or "unknown"
            if js_arch in {"spa-csr-shell", "cloudflare-gated", "akamai-gated"}:
                preferred_tier = max(preferred_tier, 3)
            exact_paths = list(intel.people_paths)
            link_hints = clean_link_hints(intel.link_hints)
            hint_selectors = list(intel.hint_selectors)

        similar_paths: list[str] = []
        if js_arch and js_arch != "unknown":
            sim_rows = conn.execute(
                "SELECT people_paths_json, hint_selectors_json FROM site_intelligence "
                "WHERE js_architecture=? AND domain!=? "
                "ORDER BY fast_path_hits DESC, visits DESC LIMIT ?",
                (js_arch, domain, limit),
            ).fetchall()
        else:
            sim_rows = conn.execute(
                "SELECT people_paths_json, hint_selectors_json FROM site_intelligence "
                "WHERE people_paths_json != '[]' AND domain!=? "
                "ORDER BY fast_path_hits DESC, visits DESC LIMIT ?",
                (domain, limit),
            ).fetchall()
        for r in sim_rows:
            for p in json.loads(r["people_paths_json"] or "[]"):
                ps = str(p or "").strip()
                if ps and ps not in similar_paths and ps not in exact_paths:
                    similar_paths.append(ps)
            for sel in json.loads(r["hint_selectors_json"] or "[]"):
                ss = str(sel or "").strip()
                if ss and ss not in hint_selectors:
                    hint_selectors.append(ss)

        dead_paths: set[str] = set()
        has_page = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='page'"
        ).fetchone()
        if has_page:
            dead_rows = conn.execute(
                "SELECT url FROM page "
                "WHERE (host=? OR host=?) AND status_code IN (404, 410) LIMIT 40",
                (domain, f"www.{domain}"),
            ).fetchall()
            for r in dead_rows:
                p = urlsplit(str(r["url"] or "")).path.rstrip("/") or "/"
                dead_paths.add(p)

        high_yield_hosts: dict[str, float] = {}
        ds_rows = conn.execute(
            """
            SELECT host, yield_score
            FROM discovered_source
            WHERE dork_enabled = 1 AND yield_score > 0
            ORDER BY yield_score DESC, emails_found DESC, visits DESC
            LIMIT 30
            """
        ).fetchall()
        for r in ds_rows:
            h = _normalize_domain(str(r["host"] or ""))
            if h:
                high_yield_hosts[h] = float(r["yield_score"] or 0.0)

        return {
            "preferred_tier": preferred_tier,
            "js_architecture": js_arch,
            "exact_people_paths": exact_paths[:16],
            "similar_people_paths": similar_paths[:12],
            "link_hints": link_hints[:16],
            "hint_selectors": hint_selectors[:16],
            "dead_paths": dead_paths,
            "high_yield_hosts": high_yield_hosts,
        }
    finally:
        conn.close()


def record_site_intel(
    db_path: Path,
    *,
    domain_or_url: str,
    html: str = "",
    people_path: str = "",
    job_path: str = "",
    tier: int | None = None,
    selectors: list[str] | None = None,
    link_hints: list[str] | None = None,
    email_pattern: str = "",
    notes: str = "",
    fast_path_hit: bool = False,
    tokens_saved: int = 0,
) -> SiteIntel | None:
    """Persist or merge observed site architecture, paths, and selector hints."""
    domain = _normalize_domain(domain_or_url)
    if not domain or is_non_company_ledger_domain(domain):
        return None
    arch = detect_js_architecture(html) if html else "unknown"
    detected_sel = detect_hint_selectors(html) if html else []
    new_selectors = list(selectors or []) + detected_sel
    p_paths = [people_path] if people_path else []
    j_paths = [job_path] if job_path else []
    cleaned_hints = clean_link_hints(link_hints)

    conn = connect(db_path)
    try:
        ensure_schema(conn)
        existing_row = conn.execute(
            "SELECT * FROM site_intelligence WHERE domain=?", (domain,)
        ).fetchone()
        now = clock.utcnow_iso()
        if existing_row:
            prev = _row_to_intel(existing_row)
            if prev.js_architecture in ("unknown", "static-ssr", "") and arch != "unknown":
                merged_arch = arch
            elif arch not in ("unknown", "static-ssr", ""):
                merged_arch = arch
            else:
                merged_arch = prev.js_architecture
            merged_tier = tier if tier is not None else prev.preferred_tier
            merged_p = _merge_unique(prev.people_paths, p_paths)
            merged_j = _merge_unique(prev.job_paths, j_paths)
            merged_sel = _merge_unique(prev.hint_selectors, new_selectors)
            merged_hints = _merge_unique(clean_link_hints(prev.link_hints), cleaned_hints)
            merged_pattern = email_pattern or prev.email_pattern
            merged_notes = notes or prev.notes
            visits = prev.visits + 1
            fp_hits = prev.fast_path_hits + (1 if fast_path_hit else 0)
            saved = prev.tokens_saved + max(0, tokens_saved)
        else:
            merged_arch = arch
            merged_tier = tier if tier is not None else 1
            merged_p = _merge_unique([], p_paths)
            merged_j = _merge_unique([], j_paths)
            merged_sel = _merge_unique([], new_selectors)
            merged_hints = _merge_unique([], cleaned_hints)
            merged_pattern = email_pattern
            merged_notes = notes
            visits = 1
            fp_hits = 1 if fast_path_hit else 0
            saved = max(0, tokens_saved)

        conn.execute(
            """
            INSERT INTO site_intelligence (
                domain, js_architecture, preferred_tier, people_paths_json,
                job_paths_json, hint_selectors_json, link_hints_json,
                email_pattern, notes, visits, fast_path_hits, tokens_saved, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(domain) DO UPDATE SET
                js_architecture=excluded.js_architecture,
                preferred_tier=excluded.preferred_tier,
                people_paths_json=excluded.people_paths_json,
                job_paths_json=excluded.job_paths_json,
                hint_selectors_json=excluded.hint_selectors_json,
                link_hints_json=excluded.link_hints_json,
                email_pattern=excluded.email_pattern,
                notes=excluded.notes,
                visits=excluded.visits,
                fast_path_hits=excluded.fast_path_hits,
                tokens_saved=excluded.tokens_saved,
                updated_at=excluded.updated_at
            """,
            (
                domain,
                merged_arch,
                merged_tier,
                json.dumps(merged_p),
                json.dumps(merged_j),
                json.dumps(merged_sel),
                json.dumps(merged_hints),
                merged_pattern,
                merged_notes,
                visits,
                fp_hits,
                saved,
                now,
            ),
        )
        conn.commit()
        telemetry.emit(
            "CACHE",
            f"site-ledger updated {domain}: arch={merged_arch} paths={merged_p[:3]} hits={fp_hits}",
        )
        row = conn.execute("SELECT * FROM site_intelligence WHERE domain=?", (domain,)).fetchone()
        return _row_to_intel(row) if row else None
    finally:
        conn.close()


def list_site_intel(db_path: Path, *, domain_filter: str = "") -> list[SiteIntel]:
    if not Path(db_path).exists():
        return []
    conn = connect(db_path)
    try:
        ensure_schema(conn)
        if domain_filter.strip():
            rows = conn.execute(
                "SELECT * FROM site_intelligence WHERE domain LIKE ? "
                "ORDER BY fast_path_hits DESC, visits DESC",
                (f"%{domain_filter.strip().lower()}%",),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM site_intelligence ORDER BY fast_path_hits DESC, visits DESC"
            ).fetchall()
        return [_row_to_intel(r) for r in rows]
    finally:
        conn.close()


def record_discovered_source(
    conn: sqlite3.Connection,
    *,
    host: str,
    source_kind: str,
    info_types: list[str],
    visits: int,
    people_found: int,
    emails_found: int,
    personal_emails_found: int,
    yield_score: float,
    dork_enabled: bool = True,
    notes: str = "",
) -> None:
    """Upsert a visited host and what information it yielded into discovered_source."""
    norm = _normalize_domain(host)
    if not norm:
        return
    now = clock.utcnow_iso()
    conn.execute(
        """
        INSERT INTO discovered_source (
            host, source_kind, info_types_json, visits, people_found,
            emails_found, personal_emails_found, yield_score, dork_enabled, notes, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(host) DO UPDATE SET
            source_kind=excluded.source_kind,
            info_types_json=excluded.info_types_json,
            visits=excluded.visits,
            people_found=excluded.people_found,
            emails_found=excluded.emails_found,
            personal_emails_found=excluded.personal_emails_found,
            yield_score=excluded.yield_score,
            dork_enabled=excluded.dork_enabled,
            notes=excluded.notes,
            updated_at=excluded.updated_at
        """,
        (
            norm,
            source_kind,
            json.dumps(sorted(set(info_types))),
            visits,
            people_found,
            emails_found,
            personal_emails_found,
            round(yield_score, 3),
            1 if dork_enabled else 0,
            notes,
            now,
        ),
    )


def get_spanning_dork_hosts(db_path: Path, *, limit: int = 6) -> list[str]:
    """Return top high-yield third-party source hosts learned from prior runs."""
    if not Path(db_path).exists():
        return []
    conn = connect(db_path)
    try:
        ensure_schema(conn)
        rows = conn.execute(
            """
            SELECT host
            FROM discovered_source
            WHERE dork_enabled = 1
              AND source_kind IN ('people_directory', 'dev_profile', 'press_blog', 'job_board')
              AND yield_score > 0
            ORDER BY yield_score DESC, emails_found DESC, visits DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [str(r["host"]) for r in rows if r["host"]]
    finally:
        conn.close()
