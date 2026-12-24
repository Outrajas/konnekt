"""Consolidated NeoPAT + curated research-role ingestion and Bangalore/January-start filtering."""

from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from konnekt import clock
from konnekt.db import connect, init_schema
from konnekt.models import (
    Contact,
    EmailCandidate,
    Job,
    VerificationMethod,
    VerificationVerdict,
)
from konnekt.scoring import score as score_email
from konnekt.seniority import infer_seniority
from konnekt.stages.matching import match_job
from konnekt.stages.people_e2e import load_domain_overrides

_REL_NEOPAT_CSV = Path("02_neopat_exports/neopat_internships_offer_11lpa.csv")
_REL_RESEARCH_ROLES_CSV = Path("01_job_search_research/roles.csv")
_REL_PITCH_INPUTS_JSON = Path(
    "03_generated_outputs/outreach-pitches-2026-11-20/pitch_inputs.json"
)
DEFAULT_NEOPAT_CSV = Path("chat_session_archive_2026-11-20") / _REL_NEOPAT_CSV
DEFAULT_RESEARCH_ROLES_CSV = Path("chat_session_archive_2026-11-20") / _REL_RESEARCH_ROLES_CSV
DEFAULT_PITCH_INPUTS_JSON = Path("chat_session_archive_2026-11-20") / _REL_PITCH_INPUTS_JSON


class ConsolidatedArchiveMissing(FileNotFoundError):
    """Raised when the consolidated archive files are neither configured nor present."""


def resolve_archive_file(
    explicit_path: Path | None,
    *,
    rel_path: Path,
    default_path: Path,
    settings=None,
) -> Path:
    """Resolve a consolidated archive input from explicit flag, settings, or default archive."""
    if explicit_path is not None:
        if explicit_path.is_file():
            return explicit_path
        raise ConsolidatedArchiveMissing(f"Consolidated file not found: {explicit_path}")

    archive_dir = getattr(settings, "consolidated_archive_dir", None)
    if archive_dir is not None:
        candidate = Path(archive_dir) / rel_path
        if candidate.is_file():
            return candidate
        raise ConsolidatedArchiveMissing(
            f"Archive file not found under KONNEKT_CONSOLIDATED_ARCHIVE_DIR ({archive_dir}): "
            f"{rel_path}"
        )

    if default_path.is_file():
        return default_path

    raise ConsolidatedArchiveMissing(
        "Consolidated archive not found. Set KONNEKT_CONSOLIDATED_ARCHIVE_DIR to your "
        "chat_session_archive_* directory, or pass --neopat / --roles."
    )

_BANGALORE_RE = re.compile(r"\b(bangalore|bengaluru|blr)\b", re.IGNORECASE)
_JAN_START_RE = re.compile(
    r"\b(jan|january|jan-jun|winter|spring|immediate|6[\s-]*month|six[\s-]*month|2027)\b",
    re.IGNORECASE,
)
_CONFLICTING_LATER_START_RE = re.compile(
    r"\b(summer\s+intern|summer\s+202[67]|may\s+202[67]|"
    r"june\s+202[67]|july\s+202[67]|autumn\s+202[67])\b",
    re.IGNORECASE,
)
_SENIOR_EXCLUDE_RE = re.compile(
    r"\b(senior|sr\.?|staff|principal|lead|director|vp|head of|"
    r"manager|architect|3\+\s*years|5\+\s*years)\b",
    re.IGNORECASE,
)

_BOARD_OR_AGGREGATOR_HOSTS = frozenset(
    {
        "neopat.in",
        "linkedin.com",
        "in.linkedin.com",
        "www.linkedin.com",
        "indeed.com",
        "in.indeed.com",
        "glassdoor.com",
        "glassdoor.co.in",
        "www.glassdoor.co.in",
        "naukri.com",
        "www.naukri.com",
        "wellfound.com",
        "unstop.com",
        "internshala.com",
        "jobs.weekday.co",
        "weekday.co",
        "jobdexo.com",
        "boards.greenhouse.io",
        "jobs.lever.co",
        "jobs.ashbyhq.com",
        "workday.com",
        "myworkdayjobs.com",
    }
)


def is_bangalore_location(location: str | None) -> bool:
    return bool(_BANGALORE_RE.search(location or ""))


def is_january_compatible(job: Job, *, require_explicit_signal: bool = False) -> bool:
    text = f"{job.title or ''} {job.description or ''} {job.employment_type or ''}"
    if _CONFLICTING_LATER_START_RE.search(text):
        return False
    if require_explicit_signal:
        return bool(_JAN_START_RE.search(text))
    return True


def filter_bangalore_january(
    jobs: list[Job],
    *,
    bangalore_only: bool = True,
    entry_only: bool = True,
    require_january_signal: bool = False,
    allow_remote: bool = True,
) -> list[Job]:
    """Filter discovered jobs to Bangalore (plus remote if allowed), entry-level, Jan-compatible."""
    kept: list[Job] = []
    for job in jobs:
        loc_blob = f"{job.location or ''} {job.title or ''}"
        is_remote_job = bool(
            job.remote
            or "remote" in (job.location or "").lower()
            or "work from home" in (job.location or "").lower()
        )
        if bangalore_only and not is_bangalore_location(loc_blob):
            if not (allow_remote and is_remote_job) and not (
                is_remote_job and is_bangalore_location(job.description or "")
            ):
                continue
        if entry_only:
            if job.seniority in {"senior", "staff", "principal", "lead", "exec"}:
                continue
            if _SENIOR_EXCLUDE_RE.search(job.title or ""):
                continue
        if not is_january_compatible(job, require_explicit_signal=require_january_signal):
            continue
        kept.append(job)
    return kept


def _company_domain_lookup(companies_csv: Path | None = None) -> dict[str, str]:
    lookup: dict[str, str] = {}
    path = companies_csv or Path("data/input/companies.csv")
    if path.is_file():
        with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            for row in csv.DictReader(fh):
                name = (row.get("name") or "").strip().lower()
                domain = (row.get("domain") or "").strip().lower()
                if name and domain:
                    lookup[name] = domain
    overrides = load_domain_overrides()
    lookup.update(overrides)
    return lookup


def _resolve_domain(company: str, url: str, lookup: dict[str, str], suffix: str) -> str:
    if url and url.startswith(("http://", "https://")):
        host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
        if host and host not in _BOARD_OR_AGGREGATOR_HOSTS and not any(
            host.endswith("." + b) for b in _BOARD_OR_AGGREGATOR_HOSTS
        ):
            return host
    key = company.strip().lower()
    if key in lookup:
        return lookup[key]
    for known_name, domain in lookup.items():
        if known_name in key or key in known_name:
            return domain
    slug = "".join(ch if ch.isalnum() else "-" for ch in key).strip("-")
    return f"{slug}.{suffix}" if slug else f"unknown.{suffix}"


def load_neopat_jobs(
    csv_path: Path | None = None,
    *,
    bangalore_only: bool = True,
    include_ineligible: bool = False,
    profile=None,
    companies_csv: Path | None = None,
    settings=None,
) -> list[Job]:
    """Load consolidated NeoPAT internship export rows into Job records."""
    resolved = resolve_archive_file(
        csv_path,
        rel_path=_REL_NEOPAT_CSV,
        default_path=DEFAULT_NEOPAT_CSV,
        settings=settings,
    )
    lookup = _company_domain_lookup(companies_csv)
    jobs: list[Job] = []
    with resolved.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        for idx, row in enumerate(csv.DictReader(fh), 1):
            company = (row.get("Company") or "").strip()
            profiles_raw = (row.get("Profiles") or "").strip()
            location = (row.get("Location") or "").strip()
            status = (row.get("Status") or "").strip()
            if not company or not profiles_raw:
                continue
            if not include_ineligible and status.lower() == "not eligible":
                continue
            if bangalore_only and not is_bangalore_location(location):
                continue

            domain = _resolve_domain(company, "", lookup, "neopat")
            offer = (row.get("Offer") or "").strip()
            stipend = (row.get("Stipend") or "").strip()
            desc_parts = [
                f"Offer: {offer}" if offer else "",
                f"Stipend: {stipend}" if stipend else "",
                f"Drive: {row.get('Drive', '').strip()}" if row.get("Drive") else "",
                f"Status: {status}" if status else "",
                (row.get("Description") or "").strip(),
            ]
            desc = " | ".join(part for part in desc_parts if part)[:8000]
            drive_slug = "".join(
                ch if ch.isalnum() else "-" for ch in (row.get("Drive") or company).lower()
            ).strip("-")
            url = f"https://neopat.local/drives/{drive_slug or idx}"
            job = Job(
                company=company,
                domain=domain,
                title=profiles_raw[:200],
                url=url,
                location=location or "Bangalore",
                employment_type=(row.get("Type") or "Internship").strip(),
                description=desc,
                source="neopat",
                seniority=infer_seniority(profiles_raw, desc),
                remote="remote" in location.lower(),
            )
            if profile is not None:
                job = match_job(job, profile)
            jobs.append(job)
    return jobs


def load_research_roles(
    csv_path: Path | None = None,
    *,
    bangalore_only: bool = True,
    profile=None,
    companies_csv: Path | None = None,
    settings=None,
) -> list[Job]:
    """Load consolidated researched India roles CSV into Job records."""
    resolved = resolve_archive_file(
        csv_path,
        rel_path=_REL_RESEARCH_ROLES_CSV,
        default_path=DEFAULT_RESEARCH_ROLES_CSV,
        settings=settings,
    )
    lookup = _company_domain_lookup(companies_csv)
    jobs: list[Job] = []
    with resolved.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        for idx, row in enumerate(csv.DictReader(fh), 1):
            company = (row.get("company") or "").strip()
            title = (row.get("role") or "").strip()
            location = (row.get("location") or "").strip()
            url = (row.get("job_url") or "").strip()
            if not company or not title:
                continue
            if bangalore_only and not is_bangalore_location(location):
                continue
            if not url or not url.startswith(("http://", "https://")):
                slug = "".join(ch if ch.isalnum() else "-" for ch in company.lower()).strip("-")
                url = f"https://consolidated.local/roles/{slug or idx}/{idx}"
            domain = _resolve_domain(company, url, lookup, "consolidated")
            pay = (row.get("pay_amount") or "").strip()
            fit = (row.get("fit_notes") or "").strip()
            outreach = (row.get("company_and_cold_outreach_notes") or "").strip()
            desc = " | ".join(
                part
                for part in (
                    f"Pay: {pay}" if pay else "",
                    f"Fit: {fit}" if fit else "",
                    f"Outreach: {outreach}" if outreach else "",
                )
                if part
            )[:8000]
            job = Job(
                company=company,
                domain=domain,
                title=title[:200],
                url=url,
                location=location or "Bangalore",
                employment_type=(row.get("role_type") or "Internship").strip(),
                description=desc,
                source="consolidated-roles",
                seniority=infer_seniority(title, desc),
                remote="remote" in (row.get("work_mode") or "").lower(),
            )
            if profile is not None:
                job = match_job(job, profile)
            jobs.append(job)
    return jobs


@dataclass(frozen=True)
class OutreachReadyLead:
    index: int
    email: str
    company: str
    domain: str
    contact_display: str
    first_name: str
    last_name: str
    contact_title: str
    role_title: str
    role_type: str
    location: str
    job_status: str
    posted_or_deadline: str
    pay_amount: str
    source_url: str
    description: str
    evidence_summary: str
    bangalore_match: bool
    strict_bangalore: bool
    live_status: bool
    jan_compatible: bool


def _is_live_role_status(status: str) -> bool:
    low = (status or "").strip().lower()
    if not low:
        return False
    closed_markers = (
        "historical",
        "closed",
        "deadline passed",
        "not live",
        "not an active vacancy",
        "no current",
        "no live",
    )
    if any(m in low for m in closed_markers):
        return False
    return any(
        m in low for m in ("current", "live", "active", "apply now", "employer careers page")
    )


def _split_name_parts(name: str) -> tuple[str, str]:
    cleaned = re.sub(r"\([^)]*\)", "", name or "").strip()
    parts = [p for p in cleaned.split() if p]
    if not parts:
        return "Hiring", "Team"
    if len(parts) == 1:
        return parts[0][:60], "Team"
    return parts[0][:60], " ".join(parts[1:])[:80]


def _pick_person_name(
    contacts: list[str], email: str, used_slugs: set[tuple[str, str]]
) -> tuple[str, str, str]:
    local = email.split("@", 1)[0].strip()
    local_tokens = [t.lower() for t in re.split(r"[._0-9-]+", local) if len(t) >= 2]
    candidates: list[str] = []
    for raw in contacts:
        for part in re.split(r"[;|]", raw):
            cand = part.strip()
            if cand and "not identified" not in cand.lower():
                candidates.append(cand)

    chosen = ""
    if candidates and local_tokens:
        for cand in candidates:
            low = cand.lower()
            if any(tok in low for tok in local_tokens):
                chosen = cand
                break
    if not chosen and candidates:
        chosen = candidates[0]

    first, last = _split_name_parts(chosen)
    if not chosen or len(first) + len(last) > 45 or any(
        w in chosen.lower() for w in ("hiring", "recruit", "team", "careers", "support", "account")
    ):
        # Keep short clean team label derived from email local part when alias-based
        pretty_local = re.sub(r"[._-]+", " ", local).strip().title() or "Hiring"
        parts = pretty_local.split()
        first = parts[0][:40]
        last = (" ".join(parts[1:]) or "Team")[:40]

    domain_key = email.split("@", 1)[1].lower()
    slug_key = (domain_key, f"{first.lower()} {last.lower()}")
    if slug_key in used_slugs:
        suffix = re.sub(r"[^a-zA-Z0-9]+", "", local)[:16] or "contact"
        last = f"{last} {suffix}"[:60]
        slug_key = (domain_key, f"{first.lower()} {last.lower()}")
    used_slugs.add(slug_key)
    display = chosen or f"{first} {last}".strip()
    return first, last, display


_EXCLUDED_SERVICES_OR_WITCH = (
    "tcs",
    "tata consultancy",
    "infosys",
    "wipro",
    "hcl",
    "hclsoftware",
    "tech mahindra",
    "cognizant",
    "capgemini",
    "accenture",
    "birlasoft",
    "deloitte",
    "pwc",
    "pricewaterhouse",
    "ernst & young",
    "kpmg",
    "mphasis",
    "ltimindtree",
    "hexaware",
    "zensar",
    "persistent",
    "axtria",
    "auronova",
    "acuvon",
    "go digital",
    "anaxee",
)
_LOW_MONTHLY_STIPEND_RE = re.compile(
    r"(?:₹|inr|rs\.?)\s*([0-9][0-9,]*(?:\.\d+)?)\s*([kK]?)\s*(?:/\s*mo\b|per\s*month\b|/month\b|\bmonthly\b)",
    re.IGNORECASE,
)


def is_excluded_low_value_company(
    company: str,
    pay_amount: str = "",
    *,
    min_monthly_inr: int = 30000,
) -> tuple[bool, str]:
    """Exclude WITCH/low-leverage IT-services, Anaxee, and <30K/month roles."""
    low_comp = (company or "").strip().lower()
    for term in _EXCLUDED_SERVICES_OR_WITCH:
        if re.search(rf"\b{re.escape(term)}\b", low_comp):
            return True, f"excluded_services_company:{term}"
    monthly_amounts: list[int] = []
    for m in _LOW_MONTHLY_STIPEND_RE.finditer(pay_amount or ""):
        raw_num = m.group(1).replace(",", "")
        val = float(raw_num) * (1000.0 if m.group(2) else 1.0)
        amount = int(round(val))
        if amount >= 500:
            monthly_amounts.append(amount)
    if monthly_amounts and max(monthly_amounts) < min_monthly_inr:
        return True, f"low_internship_stipend:{max(monthly_amounts)}"
    return False, ""


def filter_high_value_leads(
    leads: list[OutreachReadyLead],
    *,
    min_monthly_inr: int = 30000,
) -> list[OutreachReadyLead]:
    """Keep only non-services/non-WITCH leads meeting the minimum stipend bar."""
    kept: list[OutreachReadyLead] = []
    for lead in leads:
        excluded, _ = is_excluded_low_value_company(
            lead.company, lead.pay_amount, min_monthly_inr=min_monthly_inr
        )
        if not excluded:
            kept.append(lead)
    return kept


def load_outreach_ready_leads(
    json_path: Path | None = None,
    *,
    bangalore_only: bool = False,
    exclude_services: bool = False,
    settings=None,
) -> list[OutreachReadyLead]:
    """Load curated already-collected jobs that already have verified emails."""
    resolved = resolve_archive_file(
        json_path,
        rel_path=_REL_PITCH_INPUTS_JSON,
        default_path=DEFAULT_PITCH_INPUTS_JSON,
        settings=settings,
    )
    raw_items = json.loads(resolved.read_text(encoding="utf-8"))
    used_slugs: set[tuple[str, str]] = set()
    leads: list[OutreachReadyLead] = []

    for idx, item in enumerate(raw_items, 1):
        email = (item.get("email") or "").strip()
        if "@" not in email:
            continue
        domain = email.split("@", 1)[1].strip().lower()
        company = ", ".join(c.strip() for c in (item.get("companies") or []) if c.strip()) or domain
        roles = item.get("roles") or []
        r0 = roles[0] if roles else {}
        role_title = (r0.get("role") or "AI / Data Science Role").strip()[:200]
        role_type = (r0.get("role_type") or "").strip()
        locs = [r.get("location") or "" for r in roles if (r.get("location") or "").strip()]
        location = " | ".join(dict.fromkeys(locs)) or "India"
        job_status = (r0.get("job_status") or "").strip()
        posted = (r0.get("posted_or_deadline") or "").strip()
        pay_amount = (r0.get("pay_amount") or "").strip()
        sources = [
            s.strip()
            for s in (item.get("sources") or [])
            if s and s.strip().startswith("http")
        ]
        source_url = sources[0] if sources else f"https://{domain}/careers"

        fit_notes = (r0.get("fit_notes") or "").strip()
        outreach_notes = (r0.get("company_and_cold_outreach_notes") or "").strip()
        approach_notes = " ".join(
            str(x).strip() for x in (item.get("approach_notes") or []) if str(x).strip()
        )
        contact_rel = " ".join(
            str(x).strip() for x in (item.get("contact_relevance") or []) if str(x).strip()
        )
        email_notes = " ".join(
            str(x).strip() for x in (item.get("email_notes") or []) if str(x).strip()
        )

        desc_parts = [
            f"Role type: {role_type}" if role_type else "",
            f"Status: {job_status}" if job_status else "",
            f"Pay: {pay_amount}" if pay_amount else "",
            f"Fit: {fit_notes}" if fit_notes else "",
            f"Company & outreach: {outreach_notes}" if outreach_notes else "",
            f"Approach: {approach_notes}" if approach_notes else "",
        ]
        description = " | ".join(p for p in desc_parts if p)[:8000]
        evidence_summary = " | ".join(
            p for p in (contact_rel, email_notes, f"Source: {source_url}") if p
        )[:1000]

        all_role_blob = " ".join(
            f"{r.get('role', '')} {r.get('location', '')} "
            f"{r.get('role_type', '')} {r.get('job_status', '')}"
            for r in roles
        )
        bangalore_match = is_bangalore_location(all_role_blob)
        other_cities = (
            "new delhi", "mumbai", "gurugram", "noida",
            "hyderabad", "chennai", "pune", "kolkata",
        )
        strict_bangalore = is_bangalore_location(r0.get("location") or "") and not any(
            city in (r0.get("location") or "").lower()
            for city in other_cities
        )
        live_status = _is_live_role_status(job_status)
        jan_compatible = not bool(_CONFLICTING_LATER_START_RE.search(all_role_blob))

        if bangalore_only and not bangalore_match:
            continue
        if exclude_services:
            excluded, _ = is_excluded_low_value_company(company, pay_amount)
            if excluded:
                continue

        first, last, display = _pick_person_name(item.get("contacts") or [], email, used_slugs)
        leads.append(
            OutreachReadyLead(
                index=idx,
                email=email,
                company=company,
                domain=domain,
                contact_display=display,
                first_name=first,
                last_name=last,
                contact_title=(contact_rel or display)[:200],
                role_title=role_title,
                role_type=role_type,
                location=location[:200],
                job_status=job_status,
                posted_or_deadline=posted,
                pay_amount=pay_amount,
                source_url=source_url,
                description=description,
                evidence_summary=evidence_summary,
                bangalore_match=bangalore_match,
                strict_bangalore=strict_bangalore,
                live_status=live_status,
                jan_compatible=jan_compatible,
            )
        )
    return leads


def import_outreach_ready_leads(
    settings,
    json_path: Path | None = None,
    *,
    profile_id: str = "ai_ml",
    bangalore_only: bool = False,
    exclude_services: bool = False,
) -> dict[str, int]:
    """Import already-collected email targets into konnekt.db under profile_id."""
    from konnekt.profiles import ensure_schema as ensure_profiles_schema
    from konnekt.stages.draft_e2e import _DEFAULT_RESUME_HIGHLIGHTS

    leads = load_outreach_ready_leads(
        json_path,
        bangalore_only=bangalore_only,
        exclude_services=exclude_services,
        settings=settings,
    )
    now = clock.utcnow_iso()
    conn = connect(settings.db_path)
    stats = {
        "total_loaded": len(leads),
        "bangalore_leads": sum(1 for x in leads if x.bangalore_match),
        "strict_bangalore_leads": sum(1 for x in leads if x.strict_bangalore),
        "bangalore_live_leads": sum(1 for x in leads if x.bangalore_match and x.live_status),
        "companies_upserted": 0,
        "jobs_upserted": 0,
        "people_upserted": 0,
        "emails_upserted": 0,
    }
    try:
        init_schema(conn)
        ensure_profiles_schema(conn)
        # Keep ai_ml profile notes synced with the current resume highlights.
        conn.execute(
            "UPDATE profiles SET notes=?, updated_at=? WHERE profile_id=?",
            (_DEFAULT_RESUME_HIGHLIGHTS, now, profile_id),
        )

        for lead in leads:
            comp_row = conn.execute(
                "SELECT id FROM company WHERE domain=?", (lead.domain,)
            ).fetchone()
            if comp_row is None:
                cur = conn.execute(
                    "INSERT INTO company(name, domain, source, invite_email_score, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (lead.company, lead.domain, "outreach_archive", 1.0, now),
                )
                company_id = int(cur.lastrowid)
                stats["companies_upserted"] += 1
            else:
                company_id = int(comp_row["id"])

            # Unique URL per email lead so multi-email companies link to their specific role.
            job_url = (
                f"{lead.source_url}#lead-{lead.index}"
                if "#" not in lead.source_url
                else lead.source_url
            )
            job_row = conn.execute(
                "SELECT id FROM job WHERE url=?", (job_url,)
            ).fetchone()
            if job_row is None:
                cur = conn.execute(
                    "INSERT INTO job(company_id, title, url, location, employment_type, source, "
                    "match_score, first_seen, last_seen, profile_id, description, salary_raw) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        company_id,
                        lead.role_title,
                        job_url,
                        lead.location,
                        lead.role_type or "Early Career / Internship",
                        "outreach_archive",
                        1.0 if lead.bangalore_match else 0.75,
                        now,
                        now,
                        profile_id,
                        lead.description,
                        lead.pay_amount,
                    ),
                )
                job_id = int(cur.lastrowid)
                stats["jobs_upserted"] += 1
            else:
                job_id = int(job_row["id"])
                conn.execute(
                    "UPDATE job SET title=?, location=?, employment_type=?, profile_id=?, "
                    "description=?, salary_raw=?, last_seen=? WHERE id=?",
                    (
                        lead.role_title,
                        lead.location,
                        lead.role_type or "Early Career / Internship",
                        profile_id,
                        lead.description,
                        lead.pay_amount,
                        now,
                        job_id,
                    ),
                )

            # Reuse existing person matched by email if already imported; otherwise insert.
            ec_existing = conn.execute(
                "SELECT id, person_id FROM email_candidate WHERE lower(email)=?",
                (lead.email.lower(),),
            ).fetchone()
            if ec_existing is not None:
                person_id = int(ec_existing["person_id"])
                conn.execute(
                    "UPDATE person SET first_name=?, last_name=?, title=?, "
                    "profile_id=?, updated_at=? WHERE id=?",
                    (
                        lead.first_name,
                        lead.last_name,
                        lead.contact_title,
                        profile_id,
                        now,
                        person_id,
                    ),
                )
            else:
                cur = conn.execute(
                    "INSERT INTO person(company_id, first_name, last_name, title, role_class, "
                    "status, created_at, updated_at, profile_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        company_id,
                        lead.first_name,
                        lead.last_name,
                        lead.contact_title,
                        "recruiter",
                        "new",
                        now,
                        now,
                        profile_id,
                    ),
                )
                person_id = int(cur.lastrowid)
                stats["people_upserted"] += 1

            ev_exists = conn.execute(
                "SELECT id FROM evidence WHERE person_id=? AND kind='professional_intel'",
                (person_id,),
            ).fetchone()
            if ev_exists is None and lead.evidence_summary:
                conn.execute(
                    "INSERT INTO evidence(person_id, company_id, kind, value, professional, "
                    "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        person_id,
                        company_id,
                        "professional_intel",
                        lead.evidence_summary,
                        1,
                        now,
                    ),
                )

            cand = EmailCandidate(
                email=lead.email,
                contact=Contact(
                    first_name=lead.first_name,
                    last_name=lead.last_name,
                    domain=lead.domain,
                    company=lead.company,
                    title=lead.contact_title,
                    source=lead.source_url,
                ),
                source="outreach_archive",
                evidence_tier="A",
                found_on_web=True,
                verification_method=VerificationMethod.UNVERIFIED,
                verification_verdict=VerificationVerdict.UNKNOWN,
                confidence=0.0,
            )
            conf = score_email(cand, source_count=2, pattern_matches_domain=False)
            if ec_existing is None:
                conn.execute(
                    "INSERT INTO email_candidate(person_id, email, source, evidence_tier, "
                    "found_on_web, catch_all_domain, verification_method, verification_verdict, "
                    "confidence, notes, created_at, profile_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        person_id,
                        lead.email,
                        "outreach_archive",
                        "A",
                        1,
                        0,
                        VerificationMethod.UNVERIFIED.value,
                        VerificationVerdict.UNKNOWN.value,
                        conf,
                        f"Archive {lead.job_status[:120]} | Source: {lead.source_url}",
                        now,
                        profile_id,
                    ),
                )
                stats["emails_upserted"] += 1
            else:
                conn.execute(
                    "UPDATE email_candidate SET evidence_tier='A', found_on_web=1, confidence=?, "
                    "profile_id=? WHERE id=?",
                    (conf, profile_id, int(ec_existing["id"])),
                )
        conn.commit()
    finally:
        conn.close()
    return stats
