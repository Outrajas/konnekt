"""Bounded public-web research for company roles, people, and email evidence.

The stage deliberately records a trajectory instead of pretending that a
single search result is proof. Search queries, result cards, fetched pages,
LLM decisions, extracted clues, and the final stop reason are persisted.
All network access still goes through the normal policy router and no mail is
sent by this module.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from konnekt import clock, telemetry
from konnekt.config import Settings
from konnekt.db import connect, init_schema
from konnekt.job_intel import extract_salary
from konnekt.models import PersonCandidate
from konnekt.sources.domains import is_synthetic_domain
from konnekt.sources.people import (
    _is_probable_name,
    extract_people,
    is_academic_email,
    is_student_or_intern_profile,
)
from konnekt.sources.search import (
    SearchExhausted,
    build_search_provider,
    parse_person_snippet,
)
from konnekt.stages.people_e2e import _split_name


class ResearchDecision(BaseModel):
    queries: list[str] = Field(default_factory=list)
    stop: bool = False
    reasoning: str = ""


@dataclass(frozen=True)
class ResearchBudget:
    max_queries: int = 8
    max_hits: int = 60
    max_fetches: int = 16
    max_llm_tokens: int = 20_000
    wall_clock_seconds: int = 300


@dataclass
class ResearchResult:
    run_id: str
    company: str
    domain: str
    people: list[PersonCandidate] = field(default_factory=list)
    emails: list[str] = field(default_factory=list)
    jobs: list[dict[str, str]] = field(default_factory=list)
    queries_used: int = 0
    hits_seen: int = 0
    pages_fetched: int = 0
    llm_tokens: int = 0
    stop_reason: str = ""


def _tokens(value: object) -> int:
    return max(1, len(str(value)) // 4)


_ROLE_INBOX_LOCAL_PARTS = frozenset({
    "info", "hello", "contact", "careers", "jobs", "hr", "support",
    "sales", "help", "privacy", "legal", "security", "press", "media",
    "marketing", "admin", "billing", "feedback", "noreply", "no-reply",
})


_ASSET_EMAIL_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".avif", ".ico", ".bmp",
    ".woff", ".woff2", ".ttf", ".css", ".js", ".mjs", ".map", ".local", ".internal",
    ".invalid",
)
_PLACEHOLDER_EMAIL_LOCALS = frozenset({
    "first.last", "firstlast", "flast", "first", "lastf",
    "jdoe", "doej", "john", "jane", "user", "name", "example", "test", "yourname",
    "you", "your.email", "abc",
})
_PLACEHOLDER_EMAIL_DOMAINS = frozenset({
    "example.com", "example.org", "example.net", "example.test", "xyz.com",
    "test.com", "domain.com", "workemail.com", "acme.com",
})
_PERSONAL_EMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "proton.me", "protonmail.com", "pm.me",
    "outlook.com", "hotmail.com", "live.com", "yahoo.com", "icloud.com",
    "me.com", "zoho.com",
})


def is_personal_email(email: str) -> bool:
    """Return True when the address uses a personal/consumer mailbox provider."""
    if "@" not in (email or ""):
        return False
    dom = email.rsplit("@", 1)[1].strip().lower()
    return dom in _PERSONAL_EMAIL_DOMAINS


def _emails(text: str) -> list[str]:
    out: set[str] = set()
    for value in re.findall(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", text, re.I):
        low = value.lower()
        local, dom = low.split("@", 1)
        if low.endswith(_ASSET_EMAIL_SUFFIXES) or "@2x." in low or "@3x." in low:
            continue
        if dom in _PLACEHOLDER_EMAIL_DOMAINS or "ingest.sentry.io" in dom or dom == "sentry.io":
            continue
        if local in _PLACEHOLDER_EMAIL_LOCALS:
            continue
        if local in _ROLE_INBOX_LOCAL_PARTS or local.endswith(("support", "noreply", "no-reply")):
            continue
        if is_academic_email(low):
            continue
        out.add(low)
    return sorted(out)


_TRUSTED_RESEARCH_HOSTS = (
    "github.com",
    "medium.com",
    "substack.com",
    "dev.to",
    "huggingface.co",
    "wellfound.com",
    "crunchbase.com",
    "news.ycombinator.com",
    "ycombinator.com",
    "glassdoor.com",
    "ambitionbox.com",
    "lever.co",
    "greenhouse.io",
    "ashbyhq.com",
)


def _clean_company_for_search(company: str) -> str:
    primary = company.split("/", 1)[0].split(" - ", 1)[0].strip()
    return primary or company.strip()


def _is_relevant_search_hit(url: str, title: str, snippet: str, domain: str, company: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    dom = (domain or "").lower().removeprefix("www.")
    if dom and (host == dom or host.endswith(f".{dom}")):
        return True
    if any(host == th or host.endswith(f".{th}") for th in _TRUSTED_RESEARCH_HOSTS):
        return True
    haystack = f"{url} {title} {snippet}".lower()
    if dom and dom in haystack:
        return True
    dom_stem = dom.split(".", 1)[0] if dom else ""
    if len(dom_stem) >= 3 and dom_stem in haystack:
        return True
    clean_comp = _clean_company_for_search(company).lower()
    tokens = [t for t in re.split(r"[^a-z0-9]+", clean_comp) if len(t) >= 3]
    return any(tok in haystack for tok in tokens)


_SNIPPET_ONLY_DIRECTORY_HOSTS: tuple[str, ...] = (
    "linkedin.com",
    "rocketreach.co",
    "zoominfo.com",
    "crunchbase.com",
    "signalhire.com",
    "contactout.com",
    "theorg.com",
    "apollo.io",
    "lusha.com",
    "hunter.io",
    "leadiq.com",
    "kaspr.io",
    "g2.com",
)


def _is_snippet_only_host(hostname: str) -> bool:
    low = hostname.strip().lower().rstrip(".")
    return any(low == h or low.endswith("." + h) for h in _SNIPPET_ONLY_DIRECTORY_HOSTS)


_DORK_NOISE_EXCLUSIONS = (
    "-site:wikipedia.org -site:wikidata.org -site:whitepages.com "
    "-site:youtube.com -site:imdb.com"
)


def _queries(
    company: str,
    role: str,
    domain: str,
    *,
    bangalore: bool = False,
    spanning_hosts: list[str] | None = None,
) -> list[str]:
    clean_company = _clean_company_for_search(company)
    role_part = role or "hiring manager recruiter talent acquisition"
    loc = ' ("Bangalore" OR "Bengaluru")' if bangalore else ""
    queries = [
        f'site:linkedin.com/in "{clean_company}"{loc} '
        '(CTO OR "Tech Lead" OR "Engineering Manager" OR "VP Engineering" '
        'OR "Staff Engineer" OR founder OR recruiter OR "talent acquisition")',
        (
            f'"{clean_company}" '
            '("@gmail.com" OR "@proton.me" OR "@pm.me" OR "@outlook.com" OR "@yahoo.com") '
            f"{_DORK_NOISE_EXCLUSIONS}"
        ),
        f'"{clean_company}" '
        "(site:github.com OR site:gitlab.com OR site:medium.com OR site:substack.com "
        f"OR site:dev.to OR site:huggingface.co) {_DORK_NOISE_EXCLUSIONS}",
        f'site:github.com "{clean_company}"{loc} (issues OR repo OR engineering OR contributor)',
        f'site:{domain} (team OR people OR leadership OR about OR engineering OR blog OR press)',
        f'"{domain}" "@{domain}" (email OR contact OR engineering OR team OR recruiter)',
        (
            f'"{clean_company}" '
            "(site:wellfound.com/company OR site:crunchbase.com OR site:news.ycombinator.com)"
        ),
        (
            f'"{clean_company}"{loc} "{role_part}" '
            '(CTO OR "Tech Lead" OR "Engineering Manager" OR "VP Engineering" '
            'OR "Head of Engineering" OR founder OR recruiter OR "talent acquisition")'
        ),
        f'"{clean_company}"{loc} "{role_part}" email {_DORK_NOISE_EXCLUSIONS}',
        f'"{clean_company}" "{role_part}" (salary OR compensation OR pay)',
        f'site:linkedin.com/posts "{clean_company}" (hiring OR intern OR recruiter OR talent) '
        f'("@gmail.com" OR "@{domain}")',
        f'site:glassdoor.com "{clean_company}" "{role_part}"',
    ]
    dir_hosts = [
        h
        for h in (
            "rocketreach.co",
            "theorg.com",
            "signalhire.com",
            "contactout.com",
            "apollo.io",
            "hunter.io",
        )
        if not spanning_hosts or h not in spanning_hosts
    ]
    if dir_hosts:
        dir_clauses = " OR ".join(f"site:{h}" for h in dir_hosts)
        queries.insert(2, f'"{clean_company}" ({dir_clauses}) {_DORK_NOISE_EXCLUSIONS}')
    if spanning_hosts:
        site_clauses = " OR ".join(f"site:{h}" for h in spanning_hosts[:6])
        queries.insert(2, f'"{clean_company}" ({site_clauses}) {_DORK_NOISE_EXCLUSIONS}')
    return queries


def _hr_queries(
    company: str,
    domain: str,
    *,
    bangalore: bool = False,
    spanning_hosts: list[str] | None = None,
) -> list[str]:
    clean_company = _clean_company_for_search(company)
    loc = ' ("Bangalore" OR "Bengaluru")' if bangalore else ""
    dir_hosts = [
        h
        for h in ("rocketreach.co", "signalhire.com", "contactout.com", "theorg.com")
        if not spanning_hosts or h in spanning_hosts or h == "rocketreach.co"
    ]
    dir_clauses = " OR ".join(f"site:{h}" for h in dir_hosts[:4])
    return [
        (
            f'site:linkedin.com/in "{clean_company}"{loc} '
            '("HR" OR "Human Resources" OR "Recruiter" OR "Talent Acquisition" '
            'OR "People Operations" OR "Hiring Manager")'
        ),
        (
            f'site:linkedin.com/posts "{clean_company}" '
            '(hiring OR intern OR recruiter OR talent OR hr) '
            f'("@gmail.com" OR "@outlook.com" OR "@{domain}")'
        ),
        (
            f'"{clean_company}" ("HR" OR "Recruiter" OR "Talent Acquisition" OR "People") '
            '("@gmail.com" OR "@proton.me" OR "@outlook.com" OR "@yahoo.com") '
            f"{_DORK_NOISE_EXCLUSIONS}"
        ),
        (
            f'"{clean_company}" ({dir_clauses}) ("HR" OR "Recruiter" OR "Talent") '
            f"{_DORK_NOISE_EXCLUSIONS}"
        ),
        f'site:{domain} (careers OR jobs OR team OR people OR hr OR contact)',
    ]


def _is_hr_role(title: str) -> bool:
    tl = (title or "").lower()
    return any(
        k in tl
        for k in (
            "hr",
            "human resource",
            "talent",
            "recruit",
            "people",
            "staffing",
            "campus",
            "university",
        )
    )


def _person_personal_query(name: str, company: str) -> str:
    clean_comp = _clean_company_for_search(company)
    return (
        f'"{name.strip()}" "{clean_comp}" '
        '("@gmail.com" OR "@proton.me" OR "@pm.me" OR "@outlook.com" '
        'OR "@yahoo.com" OR "github.com") '
        f"{_DORK_NOISE_EXCLUSIONS}"
    )


def _hr_social_personal_query(name: str, company: str) -> str:
    clean_comp = _clean_company_for_search(company)
    return (
        f'"{name.strip()}" "{clean_comp}" '
        '(site:linkedin.com/posts OR site:x.com OR site:medium.com OR site:substack.com '
        'OR email OR "@gmail.com") '
        f"{_DORK_NOISE_EXCLUSIONS}"
    )


async def _github_public_emails(
    name: str, company: str, fetcher, *, domain: str = "", max_users: int = 2
) -> list[tuple[str, str]]:
    """Lookup passive public GitHub profile/commit author emails matched to company/domain."""
    if not hasattr(fetcher, "policy"):
        return []
    from urllib.parse import quote_plus

    clean_comp = _clean_company_for_search(company)
    dom_bare = (domain or "").strip().lower().removeprefix("www.")
    dom_stem = dom_bare.split(".", 1)[0] if dom_bare else ""
    found: list[tuple[str, str]] = []
    seen_emails: set[str] = set()
    items: list[dict] = []
    used_company_query = False
    for idx_q, query_text in enumerate((f"{name.strip()} {clean_comp}", name.strip())):
        if idx_q == 1 and not clean_comp and not dom_stem:
            break
        q = quote_plus(query_text)
        try:
            search_resp = await fetcher.fetch(
                f"https://api.github.com/search/users?q={q}&per_page={max_users}",
                min_tier=1,
                max_tier=1,
                purpose="person",
            )
            payload = json.loads(search_resp.html or "{}")
            items = payload.get("items") or []
            if items:
                used_company_query = idx_q == 0
                break
        except Exception:  # noqa: BLE001
            continue
    if not items:
        return []

    tokens = [t.lower() for t in re.split(r"[^a-zA-Z]+", name) if len(t) >= 3]
    comp_tokens = [t.lower() for t in re.split(r"[^a-zA-Z0-9]+", clean_comp) if len(t) >= 3]
    if dom_stem and len(dom_stem) >= 3 and dom_stem not in comp_tokens:
        comp_tokens.append(dom_stem)
    for item in items[:max_users]:
        login = str(item.get("login") or "").strip()
        if not login:
            continue
        profile_html = ""
        profile_url = f"https://github.com/{login}"
        comp_ok = used_company_query
        try:
            prof_resp = await fetcher.fetch(profile_url, min_tier=1, max_tier=1, purpose="person")
            profile_html = prof_resp.html or ""
            low_html = profile_html.lower()
            name_ok = not tokens or any(tok in low_html for tok in tokens)
            if not comp_ok:
                comp_ok = bool(
                    comp_tokens and any(ctok in low_html for ctok in comp_tokens)
                )
            if not comp_ok:
                # Avoid attributing unrelated GitHub strangers matched only on full name.
                continue
            if is_student_or_intern_profile("", profile_html):
                continue
            if name_ok and comp_ok:
                for em in _emails(profile_html):
                    if "users.noreply.github.com" not in em and em not in seen_emails:
                        seen_emails.add(em)
                        found.append((em, profile_url))
        except Exception:  # noqa: BLE001
            if not comp_ok:
                continue

        events_url = f"https://api.github.com/users/{login}/events/public"
        events: list = []
        try:
            ev_resp = await fetcher.fetch(events_url, min_tier=1, max_tier=1, purpose="person")
            parsed_ev = json.loads(ev_resp.html or "[]")
            if isinstance(parsed_ev, list):
                events = parsed_ev
        except Exception:  # noqa: BLE001
            events = []

        for ev in events[:15]:
            commits = (ev.get("payload") or {}).get("commits") or []
            for commit in commits:
                author = commit.get("author") or {}
                author_name = str(author.get("name") or "").lower()
                email = str(author.get("email") or "").strip().lower()
                if (
                    not email
                    or "users.noreply.github.com" in email
                    or "@" not in email
                    or email in seen_emails
                ):
                    continue
                if tokens and not any(tok in author_name for tok in tokens):
                    continue
                if email in _emails(email):
                    seen_emails.add(email)
                    found.append((email, events_url))

        # Third-party git patch fallback across non-profile repos
        if not events and profile_html:
            seen_repos: set[str] = set()
            for repo_m in re.finditer(
                rf'href="/({re.escape(login)}/[A-Za-z0-9_.-]+)"', profile_html
            ):
                full_repo = repo_m.group(1)
                if (
                    full_repo.lower() == f"{login.lower()}/{login.lower()}"
                    or full_repo in seen_repos
                ):
                    continue
                seen_repos.add(full_repo)
                patch_url = f"https://github.com/{full_repo}/commit/HEAD.patch"
                try:
                    patch_resp = await fetcher.fetch(
                        patch_url, min_tier=1, max_tier=1, purpose="person"
                    )
                    patch_txt = patch_resp.html or ""
                    if is_student_or_intern_profile("", patch_txt[:1500]):
                        continue
                    for em in _emails(patch_txt[:2000]):
                        if "users.noreply.github.com" not in em and em not in seen_emails:
                            seen_emails.add(em)
                            found.append((em, patch_url))
                except Exception:  # noqa: BLE001
                    pass
                if len(seen_repos) >= max(3, max_users + 2):
                    break
    return found


async def _github_org_contributor_emails(
    company: str, domain: str, fetcher, *, max_repos: int = 3
) -> list[tuple[str, str, str]]:
    """Lookup contributor names & commit emails from the company's own GitHub org."""
    if not hasattr(fetcher, "policy"):
        return []
    dom_bare = (domain or "").lower().removeprefix("www.")
    dom_stem = dom_bare.split(".", 1)[0]
    comp_slug = re.sub(r"[^a-z0-9-]+", "", _clean_company_for_search(company).lower())
    slugs = [s for s in dict.fromkeys((dom_stem, comp_slug)) if len(s) >= 3]
    found: list[tuple[str, str, str]] = []
    seen_emails: set[str] = set()
    for slug in slugs[:2]:
        try:
            u_resp = await fetcher.fetch(
                f"https://api.github.com/users/{slug}",
                min_tier=1,
                max_tier=1,
                purpose="person",
            )
            u_raw = (u_resp.html or "").strip()
            if u_raw.startswith("{"):
                u_info = json.loads(u_raw)
                if isinstance(u_info, dict) and u_info.get("login"):
                    if is_student_or_intern_profile("", str(u_info.get("bio") or "")):
                        continue
                    if str(u_info.get("type") or "") == "User":
                        meta = " ".join(
                            str(u_info.get(k) or "")
                            for k in ("blog", "company", "email")
                        ).lower()
                        if dom_bare and dom_bare not in meta and (
                            not dom_stem or len(dom_stem) < 3 or dom_stem not in meta
                        ):
                            continue
        except Exception:  # noqa: BLE001
            pass
        try:
            resp = await fetcher.fetch(
                f"https://api.github.com/users/{slug}/repos?sort=updated&per_page={max_repos}",
                min_tier=1,
                max_tier=1,
                purpose="person",
            )
            repos = json.loads(resp.html or "[]")
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(repos, list) or not repos:
            continue
        non_forks = [r for r in repos if not r.get("fork")]
        if not non_forks:
            continue
        target_repos = non_forks[:max_repos]
        for repo in target_repos:
            full_name = str(repo.get("full_name") or "").strip()
            if not full_name:
                continue
            patch_url = f"https://github.com/{full_name}/commit/HEAD.patch"
            try:
                patch_resp = await fetcher.fetch(
                    patch_url, min_tier=1, max_tier=1, purpose="person"
                )
                patch_txt = patch_resp.html or ""
                m_from = re.search(
                    r"^From:\s*(.+?)\s*<([^>\s]+@[^>\s]+)>", patch_txt[:1500], re.M
                )
                if m_from:
                    author_name = m_from.group(1).strip().strip('"')
                    email = m_from.group(2).strip().lower()
                    if is_student_or_intern_profile(author_name, patch_txt[:1500]):
                        continue
                    if (
                        "users.noreply.github.com" not in email
                        and not is_academic_email(email)
                        and email not in seen_emails
                        and email in _emails(email)
                    ):
                        seen_emails.add(email)
                        found.append((author_name, email, patch_url))
            except Exception:  # noqa: BLE001
                continue
        if found:
            break
    return found


def _provider(settings: Settings, fetcher):
    return build_search_provider(settings, fetcher=fetcher)


def _event(
    conn,
    run_id: str,
    sequence: int,
    kind: str,
    *,
    provider: str = "",
    query: str = "",
    url: str = "",
    parent_url: str = "",
    rank: int | None = None,
    payload: dict | None = None,
) -> None:
    conn.execute(
        """INSERT INTO research_event
           (run_id, sequence, kind, provider, query, url, parent_url, rank,
            payload_json, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            run_id,
            sequence,
            kind,
            provider,
            query,
            url,
            parent_url,
            rank,
            json.dumps(payload or {}, sort_keys=True),
            clock.utcnow_iso(),
        ),
    )


def _edge(
    conn,
    run_id: str,
    *,
    from_kind: str,
    from_value: str,
    to_kind: str,
    to_value: str,
    reason: str,
    query: str = "",
    url: str = "",
) -> None:
    conn.execute(
        """INSERT INTO research_edge
           (run_id, from_kind, from_value, to_kind, to_value, reason, query, url, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            run_id,
            from_kind,
            from_value,
            to_kind,
            to_value,
            reason,
            query,
            url,
            clock.utcnow_iso(),
        ),
    )


def _upsert_person(
    conn, company_id: int, candidate: PersonCandidate, profile_id: str
) -> int | None:
    from konnekt.sources.people import _has_role_keyword

    if not _is_probable_name(candidate.name) or not candidate.title:
        return None
    if is_student_or_intern_profile(candidate.title, candidate.snippet):
        return None
    if not _has_role_keyword(candidate.title):
        return None
    first, last = _split_name(candidate.name)
    row = conn.execute(
        "SELECT id FROM person WHERE company_id=? AND first_name=? AND last_name=?",
        (company_id, first, last),
    ).fetchone()
    now = clock.utcnow_iso()
    if row:
        conn.execute(
            "UPDATE person SET title=COALESCE(NULLIF(?, ''), title), updated_at=? WHERE id=?",
            (candidate.title, now, int(row["id"])),
        )
        return int(row["id"])
    cur = conn.execute(
        """INSERT INTO person(company_id, first_name, last_name, title, role_class,
           status, created_at, updated_at, profile_id)
           VALUES (?, ?, ?, ?, 'other', 'new', ?, ?, ?)""",
        (company_id, first, last, candidate.title, now, now, profile_id),
    )
    return int(cur.lastrowid)


async def research_company(
    settings: Settings,
    company: str,
    domain: str,
    *,
    role: str = "",
    profile_id: str = "ai_ml",
    budget: ResearchBudget | None = None,
    fetcher=None,
    search_provider=None,
    llm_client=None,
    dry_run: bool = False,
    deep_walk: bool = False,
    skip_inner_walk: bool = False,
    hr_focus: bool = False,
    progress: Callable[[str, dict[str, object]], None] | None = None,
) -> ResearchResult:
    """Research one company until a supported person/email is found or budget ends."""

    from konnekt.web.fetcher import Fetcher

    if budget is None and deep_walk:
        budget = ResearchBudget(
            max_queries=12,
            max_hits=100,
            max_fetches=24,
            max_llm_tokens=36_000,
            wall_clock_seconds=240,
        )
    else:
        budget = budget or ResearchBudget()
    domain = domain.strip().lower()
    run_id = uuid.uuid4().hex
    started = time.monotonic()
    result = ResearchResult(run_id=run_id, company=company, domain=domain)
    if progress:
        progress("research_start", {"company": company, "domain": domain, "run_id": run_id})
    if dry_run:
        result.stop_reason = "dry_run"
        if progress:
            progress("research_stop", {"reason": result.stop_reason})
        return result
    fetcher = fetcher or Fetcher(settings)
    if search_provider is not None:
        provider_name, provider = type(search_provider).__name__, search_provider
    else:
        provider_name, provider = _provider(settings, fetcher)
    conn = connect(settings.db_path)
    init_schema(conn)
    company_row = conn.execute("SELECT id FROM company WHERE domain=?", (domain,)).fetchone()
    if company_row is None:
        now = clock.utcnow_iso()
        company_id = int(
            conn.execute(
                "INSERT INTO company(name, domain, source, created_at) VALUES (?, ?, ?, ?)",
                (company, domain, "research", now),
            ).lastrowid
        )
    else:
        company_id = int(company_row["id"])
    conn.execute(
        """INSERT INTO research_run(id, company_id, profile_id, started_at)
           VALUES (?, ?, ?, ?)""",
        (run_id, company_id, profile_id, clock.utcnow_iso()),
    )
    conn.commit()
    sequence = 0
    from konnekt.site_ledger import get_spanning_dork_hosts

    spanning = get_spanning_dork_hosts(settings.db_path, limit=6)
    bangalore_flag = bool(getattr(settings, "bangalore_only", False))
    queue = (
        _hr_queries(
            company,
            domain,
            bangalore=bangalore_flag,
            spanning_hosts=spanning,
        )
        if hr_focus
        else _queries(
            company,
            role,
            domain,
            bangalore=bangalore_flag,
            spanning_hosts=spanning,
        )
    )
    seen_queries: set[str] = set()
    seen_urls: set[str] = set()
    people_by_name: dict[str, PersonCandidate] = {}
    person_emails: dict[str, dict[str, set[str]]] = {}
    job_rows = conn.execute(
        """SELECT title, url, location, employment_type, description,
                  salary_min, salary_max, salary_currency, salary_period, source
           FROM job WHERE company_id=? ORDER BY last_seen DESC""",
        (company_id,),
    ).fetchall()
    result.jobs = [
        {
            key: str(row[key] or "")
            for key in (
                "title", "url", "location", "employment_type", "description",
                "salary_min", "salary_max", "salary_currency", "salary_period", "source",
            )
        }
        for row in job_rows
    ]
    if result.jobs:
        sequence = 1
        _event(
            conn,
            run_id,
            sequence,
            "job_context",
            payload={"jobs": result.jobs[:20]},
        )
    conn.commit()

    async def llm_queries(context: str) -> list[str]:
        if llm_client is False or result.llm_tokens >= budget.max_llm_tokens:
            return []
        if llm_client is None and not (
            (settings.llm_api_key and settings.llm_base_url and settings.llm_model)
            or (settings.llm_local_base_url and settings.llm_local_model)
        ):
            return []
        try:
            from konnekt.llm import chat_json

            response = await (llm_client.chat_json(
                "Generate safe public-web search queries for finding a real person and "
                "published work email at the named company. Never invent URLs.",
                context,
                schema=ResearchDecision,
            ) if llm_client is not None else chat_json(
                "Generate safe public-web search queries for finding a real person and "
                "published work email at the named company. Never invent URLs.",
                context,
                schema=ResearchDecision,
                settings=settings,
            ))
            result.llm_tokens += _tokens(response)
            if result.llm_tokens > budget.max_llm_tokens:
                result.llm_tokens = budget.max_llm_tokens
            return [
                q.strip() for q in response.queries
                if q.strip() and len(q) <= 300 and q.strip() not in seen_queries
            ][:3]
        except Exception:
            return []

    hr_walk_seeds: list[tuple[PersonCandidate, str]] = []
    seen_hr_seed_urls: set[str] = set()
    try:
        # Probe startup's own GitHub org repos early unless running focused HR pass
        if not dry_run:
            # Seed known DB people (HR/TA prioritized for personal-email dorks).
            db_people_rows = conn.execute(
                "SELECT first_name, last_name, title FROM person WHERE company_id=? LIMIT 20",
                (company_id,),
            ).fetchall()
            db_people_rows = sorted(
                db_people_rows,
                key=lambda prow: 0 if _is_hr_role(str(prow["title"] or "")) else 1,
            )[:12]
            for prow in db_people_rows:
                pname = " ".join(
                    p for p in (str(prow["first_name"] or ""), str(prow["last_name"] or "")) if p
                ).strip()
                ptitle = str(prow["title"] or "Team Member")
                if pname and pname.lower() not in people_by_name:
                    cand = PersonCandidate(
                        name=pname,
                        title=ptitle,
                        company=company,
                        url=f"https://{domain}",
                        snippet="seeded-from-db",
                        source="db-seed",
                    )
                    people_by_name[pname.lower()] = cand
                    if _is_hr_role(ptitle):
                        for hq in (
                            _person_personal_query(pname, company),
                            _hr_social_personal_query(pname, company),
                        ):
                            if hq not in seen_queries and hq not in queue:
                                queue.insert(0, hq)
            if not hr_focus:
                for gh_author, gh_email, gh_url in await _github_org_contributor_emails(
                    company, domain, fetcher, max_repos=4 if deep_walk else 3
                ):
                    if gh_author and gh_author.lower() not in people_by_name:
                        people_by_name[gh_author.lower()] = PersonCandidate(
                            name=gh_author,
                            title="Engineering / Maintainer (GitHub)",
                            company=company,
                            url=gh_url,
                            snippet=f"{gh_author} <{gh_email}>",
                            source="github_org_patch",
                        )
                    person_emails.setdefault(gh_author.lower(), {}).setdefault(
                        gh_email, set()
                    ).add(gh_url)
                    if gh_email not in result.emails:
                        result.emails.append(gh_email)

        # Seed from known site_ledger intel for this domain before spending search queries.
        if not dry_run:
            try:
                from konnekt.site_ledger import lookup_site_intel

                intel = lookup_site_intel(settings.db_path, domain)
                if intel:
                    ledger_urls: list[str] = []
                    for pp in intel.people_paths or []:
                        p_str = str(pp).strip()
                        if p_str.startswith("/"):
                            ledger_urls.append(f"https://{domain}{p_str}")
                    for hint in intel.link_hints or []:
                        h_str = str(hint).strip()
                        if h_str.startswith(("http://", "https://")) and h_str not in ledger_urls:
                            ledger_urls.append(h_str)
                    for l_url in ledger_urls[: (6 if deep_walk else 3)]:
                        if l_url in seen_urls or result.pages_fetched >= budget.max_fetches:
                            break
                        seen_urls.add(l_url)
                        try:
                            lpage = await fetcher.fetch(l_url, purpose="person")
                            result.pages_fetched += 1
                            for em in _emails(lpage.html):
                                if em not in result.emails:
                                    result.emails.append(em)
                        except Exception:
                            continue
            except Exception:
                pass
        while queue and result.queries_used < budget.max_queries:
            if time.monotonic() - started >= budget.wall_clock_seconds:
                result.stop_reason = "wall_clock_budget"
                break
            if result.hits_seen >= budget.max_hits or result.pages_fetched >= budget.max_fetches:
                result.stop_reason = "research_budget"
                break
            query = queue.pop(0)
            if query in seen_queries:
                continue
            seen_queries.add(query)
            result.queries_used += 1
            if progress:
                progress(
                    "query",
                    {
                        "query": query,
                        "number": result.queries_used,
                        "budget": budget.max_queries,
                    },
                )
            sequence += 1
            _event(conn, run_id, sequence, "query", provider=provider_name, query=query)
            conn.commit()
            try:
                hits = await provider.search(query)
            except SearchExhausted as exc:
                sequence += 1
                _event(
                    conn,
                    run_id,
                    sequence,
                    "search_aborted",
                    provider=provider_name,
                    query=query,
                    payload={"error": str(exc)},
                )
                conn.commit()
                telemetry.emit("WARN", f"search unreachable — skipping research search ({exc})")
                result.stop_reason = "search_unreachable"
                break
            except Exception as exc:
                _event(conn, run_id, sequence + 1, "search_error", provider=provider_name,
                       query=query, payload={"error": f"{type(exc).__name__}: {exc}"})
                sequence += 1
                conn.commit()
                continue
            for rank, hit in enumerate(hits, 1):
                if result.hits_seen >= budget.max_hits:
                    break
                result.hits_seen += 1
                if progress:
                    progress(
                        "search_hit",
                        {
                            "rank": rank,
                            "title": hit.title,
                            "url": hit.url,
                            "snippet": hit.snippet,
                            "number": result.hits_seen,
                            "budget": budget.max_hits,
                        },
                    )
                sequence += 1
                _event(
                    conn, run_id, sequence, "search_hit", provider=provider_name,
                    query=query, url=hit.url, rank=rank,
                    payload={"title": hit.title, "snippet": hit.snippet},
                )
                _edge(
                    conn,
                    run_id,
                    from_kind="search_query",
                    from_value=query,
                    to_kind="page",
                    to_value=hit.url,
                    reason="followed_relevant_search_result",
                    query=query,
                    url=hit.url,
                )
                parsed = parse_person_snippet(hit, expected_company=company)
                if parsed and parsed.name.lower() not in people_by_name:
                    people_by_name[parsed.name.lower()] = parsed
                    pq = _person_personal_query(parsed.name, company)
                    if pq not in seen_queries and pq not in queue:
                        queue.insert(0, pq)
                    if _is_hr_role(parsed.title):
                        hq = _hr_social_personal_query(parsed.name, company)
                        if hq not in seen_queries and hq not in queue:
                            queue.insert(0, hq)
                if parsed and _is_hr_role(parsed.title):
                    host_h = (urlparse(hit.url).hostname or "").lower()
                    if (
                        hit.url not in seen_hr_seed_urls
                        and not _is_snippet_only_host(host_h)
                        and not any(v in host_h for v in ("youtube.com", "tiktok.com", "vimeo.com"))
                    ):
                        seen_hr_seed_urls.add(hit.url)
                        hr_walk_seeds.append((parsed, hit.url))
                # Also capture non-directory search hits whose query/title mentions a known HR name.
                elif not _is_snippet_only_host((urlparse(hit.url).hostname or "").lower()):
                    hl = f"{hit.title} {hit.snippet}".lower()
                    for cand in people_by_name.values():
                        if _is_hr_role(cand.title) and cand.name.lower() in hl:
                            if hit.url not in seen_hr_seed_urls:
                                seen_hr_seed_urls.add(hit.url)
                                hr_walk_seeds.append((cand, hit.url))
                            break
                if parsed:
                    if progress:
                        progress(
                            "person_clue",
                            {"name": parsed.name, "title": parsed.title, "url": hit.url},
                        )
                    sequence += 1
                    _event(
                        conn,
                        run_id,
                        sequence,
                        "person_clue",
                        provider=provider_name,
                        query=query,
                        url=hit.url,
                        rank=rank,
                        payload={"name": parsed.name, "title": parsed.title, "source": "snippet"},
                    )
                hit_text = f"{hit.title} {hit.snippet}"
                for email in _emails(hit_text):
                    result.emails.append(email) if email not in result.emails else None
                    if parsed and parsed.name.lower() in hit_text.lower():
                        person_emails.setdefault(parsed.name.lower(), {}).setdefault(
                            email, set()
                        ).add(hit.url)
                        _edge(
                            conn,
                            run_id,
                            from_kind="person",
                            from_value=parsed.name,
                            to_kind="email",
                            to_value=email,
                            reason="email_appeared_in_same_search_result",
                            query=query,
                            url=hit.url,
                        )
                        if progress:
                            progress(
                                "email_clue",
                                {"email": email, "person": parsed.name, "url": hit.url},
                            )
                        sequence += 1
                        _event(
                            conn,
                            run_id,
                            sequence,
                            "email_clue",
                            provider=provider_name,
                            query=query,
                            url=hit.url,
                            rank=rank,
                            payload={"email": email, "person": parsed.name, "source": "snippet"},
                        )
                if hit.url in seen_urls or result.pages_fetched >= budget.max_fetches:
                    continue
                parsed_url = urlparse(hit.url)
                if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
                    continue
                host_low = parsed_url.hostname.lower()
                # Search snippets already yielded name/title/clues; skip challenge/login walls.
                if _is_snippet_only_host(host_low):
                    continue
                if not _is_relevant_search_hit(
                    hit.url, hit.title, hit.snippet, domain, company
                ):
                    continue
                seen_urls.add(hit.url)
                conn.commit()
                try:
                    page = await fetcher.fetch(hit.url, purpose="person")
                except Exception as exc:
                    sequence += 1
                    _event(conn, run_id, sequence, "fetch_error", url=hit.url,
                           parent_url=query, payload={"error": f"{type(exc).__name__}: {exc}"})
                    conn.commit()
                    continue
                result.pages_fetched += 1
                if progress:
                    progress(
                        "fetch",
                        {
                            "url": hit.url,
                            "number": result.pages_fetched,
                            "budget": budget.max_fetches,
                        },
                    )
                html = page.html or ""
                sequence += 1
                _event(conn, run_id, sequence, "fetch", url=hit.url, parent_url=query,
                       payload={"chars": len(html)})
                _edge(
                    conn,
                    run_id,
                    from_kind="page",
                    from_value=hit.url,
                    to_kind="page",
                    to_value=getattr(page, "final_url", None) or hit.url,
                    reason="followed_redirect_or_rendered_page",
                    query=query,
                    url=hit.url,
                )
                for candidate in extract_people(html, hit.url, company):
                    if candidate.name.lower() not in people_by_name:
                        people_by_name[candidate.name.lower()] = candidate
                        pq = _person_personal_query(candidate.name, company)
                        if pq not in seen_queries and pq not in queue:
                            queue.append(pq)
                        if progress:
                            progress(
                                "person_clue",
                                {"name": candidate.name, "title": candidate.title, "url": hit.url},
                            )
                        sequence += 1
                        _event(
                            conn,
                            run_id,
                            sequence,
                            "person_clue",
                            url=hit.url,
                            parent_url=query,
                            payload={
                                "name": candidate.name,
                                "title": candidate.title,
                                "source": "page",
                            },
                        )
                page_emails = _emails(html)
                result.emails.extend(email for email in page_emails if email not in result.emails)
                for candidate in people_by_name.values():
                    if candidate.name.lower() in html.lower():
                        email_map = person_emails.setdefault(candidate.name.lower(), {})
                        for email in page_emails:
                            email_map.setdefault(email, set()).add(hit.url)
                            _edge(
                                conn,
                                run_id,
                                from_kind="person",
                                from_value=candidate.name,
                                to_kind="email",
                                to_value=email,
                                reason="email_appeared_on_page_containing_person_name",
                                query=query,
                                url=hit.url,
                            )
                        for email in page_emails:
                            if progress:
                                progress(
                                    "email_clue",
                                    {"email": email, "person": candidate.name, "url": hit.url},
                                )
                            sequence += 1
                            _event(
                                conn,
                                run_id,
                                sequence,
                                "email_clue",
                                url=hit.url,
                                parent_url=query,
                                payload={
                                    "email": email,
                                    "person": candidate.name,
                                    "source": "page",
                                },
                            )
            salary_query = (
                "salary" in query.lower()
                or "compensation" in query.lower()
                or "pay" in query.lower()
            )
            if salary_query:
                salary = extract_salary(" ".join(f"{hit.title} {hit.snippet}" for hit in hits))
                if salary:
                    target = next(
                        (
                            row
                            for row in job_rows
                            if any(
                                token.lower() in (row["title"] or "").lower()
                                for token in role.split()
                                if len(token) > 3
                            )
                        ),
                        job_rows[0] if job_rows else None,
                    )
                    if target:
                        now = clock.utcnow_iso()
                        conn.execute(
                            """UPDATE job SET salary_min=?, salary_max=?, salary_currency=?,
                               salary_period=?, salary_source=?, salary_raw=?,
                               salary_evidence_url=?, salary_retrieved_at=?,
                               salary_extraction_method=?, salary_search_status=?
                               WHERE company_id=? AND title=?""",
                            (
                                salary.min_amount,
                                salary.max_amount,
                                salary.currency,
                                salary.period,
                                "research-search",
                                salary.raw,
                                next((hit.url for hit in hits if extract_salary(
                                    f"{hit.title} {hit.snippet}"
                                )), ""),
                                now,
                                "search_snippet",
                                "searched_salary_query",
                                company_id,
                                target["title"],
                            ),
                        )
                    sequence += 1
                    _event(
                        conn,
                        run_id,
                        sequence,
                        "salary_clue",
                        query=query,
                        payload={
                            "raw": salary.raw,
                            "min": salary.min_amount,
                            "max": salary.max_amount,
                            "currency": salary.currency,
                            "period": salary.period,
                        },
                    )
                    if progress:
                        progress(
                            "salary_clue",
                            {
                                "raw": salary.raw,
                                "currency": salary.currency,
                                "period": salary.period,
                            },
                        )
            if people_by_name:
                conn.commit()
                context = "\n".join(
                    f"{h.title} | {h.snippet}" for h in hits[:10]
                )
                queue.extend(await llm_queries(
                    f"COMPANY: {company}\nROLE: {role}\nCURRENT EVIDENCE:\n{context}"
                ))
            has_personal = any(
                is_personal_email(em) for ems in person_emails.values() for em in ems
            )
            has_hr_personal = any(
                _is_hr_role(people_by_name[pname].title)
                and any(is_personal_email(em) for em in ems)
                for pname, ems in person_emails.items()
                if pname in people_by_name
            )
            stop_personal = has_hr_personal if hr_focus else has_personal
            if stop_personal or (
                budget.max_queries <= 2 and people_by_name and any(person_emails.values())
            ):
                result.stop_reason = "person_and_email_found"
                break
        if not result.stop_reason:
            if people_by_name and any(person_emails.values()):
                result.stop_reason = "person_and_email_found"
            else:
                result.stop_reason = (
                    "query_budget"
                    if result.queries_used >= budget.max_queries
                    else "no_more_queries"
                )
        # Wide-web agentic crawl (including third-party hints) + GitHub personal commit emails
        conn.commit()
        if not dry_run and (
            not people_by_name
            or not any(
                is_personal_email(em) for ems in person_emails.values() for em in ems
            )
        ):
            from konnekt.site_ledger import lookup_site_intel
            from konnekt.sources.people_agent import find_people_agentic

            known = lookup_site_intel(settings.db_path, domain)
            ordered_paths: list[str] = []
            for p in [*(known.people_paths if known else []), "/about", "/team", "/careers"]:
                if p and p not in ordered_paths:
                    ordered_paths.append(p)

            agentic_found = 0
            if not skip_inner_walk:
                for path_suffix in ordered_paths[: (4 if deep_walk else 4)]:
                    if not deep_walk and any(
                        is_personal_email(em) for ems in person_emails.values() for em in ems
                    ):
                        break
                    try:
                        conn.commit()
                        agentic_result = await find_people_agentic(
                            company=company,
                            start_url=f"https://{domain}{path_suffix}",
                            goal=(
                                "find founders, HR, talent acquisition, or engineering leads "
                                "and their personal or work emails, including third-party hints"
                            ),
                            llm_client=llm_client,
                            fetcher=fetcher,
                            max_pages=8 if deep_walk else 5,
                            max_tokens=24_000 if deep_walk else 18_000,
                            db_path=settings.db_path,
                            allow_third_party=True,
                            deep_walk=deep_walk,
                        )
                        for person in agentic_result.people:
                            if person.name.lower() not in people_by_name:
                                people_by_name[person.name.lower()] = person
                                agentic_found += 1
                        for pname, emails_found in agentic_result.emails_by_person.items():
                            email_map = person_emails.setdefault(pname, {})
                            for em in emails_found:
                                email_map.setdefault(em, set()).add(
                                    f"https://{domain}{path_suffix}"
                                )
                                if em not in result.emails:
                                    result.emails.append(em)
                        for pname, note_text, src_url in agentic_result.evidence_notes:
                            pid = _upsert_person(
                                conn,
                                company_id,
                                people_by_name.get(pname.lower())
                                or PersonCandidate(
                                    name=pname, title="Team Member", company=company
                                ),
                                profile_id,
                            )
                            if pid:
                                conn.execute(
                                    """INSERT INTO evidence(person_id, company_id, kind, value,
                                       professional, created_at) VALUES (?, ?, 'professional_intel',
                                       ?, 1, ?)""",
                                    (
                                        pid,
                                        company_id,
                                        f"{note_text} ({src_url})",
                                        clock.utcnow_iso(),
                                    ),
                                )
                    except Exception as exc:
                        result.stop_reason += f"; agentic_error={type(exc).__name__}"
                    conn.commit()
            if agentic_found:
                result.stop_reason += f"; agentic_found={agentic_found}"

            # Targeted personal-email deep walk by name for discovered HR / TA people
            hr_emails_found = 0
            for hr_cand, seed_u in hr_walk_seeds[:3]:
                if any(
                    is_personal_email(em)
                    for em in person_emails.get(hr_cand.name.lower(), {})
                ):
                    continue
                try:
                    conn.commit()
                    hr_res = await find_people_agentic(
                        company=company,
                        start_url=seed_u,
                        goal=(
                            f"find personal email (@gmail.com, @proton.me, @outlook.com) or "
                            f"direct work contact for HR/recruiter {hr_cand.name} at {company}"
                        ),
                        llm_client=llm_client,
                        fetcher=fetcher,
                        max_pages=3,
                        max_tokens=10_000,
                        db_path=settings.db_path,
                        allow_third_party=True,
                        deep_walk=False,
                    )
                    for pname, emails_found in hr_res.emails_by_person.items():
                        target_k = (
                            hr_cand.name.lower()
                            if hr_cand.name.lower() == pname
                            or any(
                                t in pname
                                for t in hr_cand.name.lower().split()
                                if len(t) >= 3
                            )
                            else pname
                        )
                        emap = person_emails.setdefault(target_k, {})
                        for em in emails_found:
                            if em not in emap:
                                hr_emails_found += 1
                            emap.setdefault(em, set()).add(seed_u)
                            if em not in result.emails:
                                result.emails.append(em)
                except Exception:  # noqa: BLE001
                    continue
            if hr_emails_found:
                result.stop_reason += f"; hr_walk_found={hr_emails_found}"

            # GitHub public commit/author email discovery for discovered named people
            for candidate in list(people_by_name.values())[: (5 if deep_walk else 4)]:
                if hr_focus and not _is_hr_role(candidate.title):
                    continue
                if not deep_walk and any(
                    is_personal_email(em)
                    for em in person_emails.get(candidate.name.lower(), {})
                ):
                    continue
                for gh_email, gh_url in await _github_public_emails(
                    candidate.name,
                    company,
                    fetcher,
                    domain=domain,
                    max_users=2,
                ):
                    person_emails.setdefault(candidate.name.lower(), {}).setdefault(
                        gh_email, set()
                    ).add(gh_url)
                    if gh_email not in result.emails:
                        result.emails.append(gh_email)

    finally:
        for candidate in people_by_name.values():
            result.people.append(candidate)
            if not dry_run:
                person_id = _upsert_person(conn, company_id, candidate, profile_id)
                if person_id:
                    for email, urls in sorted(
                        person_emails.get(candidate.name.lower(), {}).items()
                    ):
                        is_corp = email.endswith("@" + domain)
                        is_pers = is_personal_email(email)
                        is_github_commit = any(
                            "api.github.com" in u or u.endswith(".patch") for u in urls
                        )
                        ev_kind = "research_email" if is_corp else "professional_email"
                        tier = "B" if (is_pers and is_github_commit) else "C"
                        verdict = "send" if tier == "B" else "unknown"
                        method = "github_public_commit" if is_github_commit else "unverified"
                        conf = 0.85 if tier == "B" else (0.40 if is_pers else 0.25)
                        conn.execute(
                            """INSERT INTO evidence(person_id, company_id, kind, value,
                               professional, created_at) VALUES (?, ?, ?,
                               ?, 1, ?)""",
                            (person_id, company_id, ev_kind, email, clock.utcnow_iso()),
                        )
                        conn.execute(
                            """INSERT INTO email_candidate
                               (person_id, email, source, evidence_tier, found_on_web,
                                verification_method, verification_verdict, confidence, notes,
                                created_at)
                               VALUES (?, ?, 'research-web', ?, 1, ?,
                                       ?, ?, ?, ?) ON CONFLICT(person_id,email)
                               DO UPDATE SET found_on_web=1,
                                             confidence=MAX(
                                                 email_candidate.confidence, excluded.confidence
                                             ),
                                             notes=excluded.notes""",
                            (
                                person_id,
                                email,
                                tier,
                                method,
                                verdict,
                                conf,
                                f"run={run_id};urls={','.join(sorted(urls))}",
                                clock.utcnow_iso(),
                            ),
                        )
        sequence += 1
        _event(conn, run_id, sequence, "stop", payload={
            "reason": result.stop_reason,
            "queries": result.queries_used,
            "hits": result.hits_seen,
            "fetches": result.pages_fetched,
            "llm_tokens": result.llm_tokens,
        })
        conn.execute(
            """UPDATE research_run SET finished_at=?, stop_reason=?, queries_used=?,
               hits_seen=?, pages_fetched=?, llm_tokens=? WHERE id=?""",
            (clock.utcnow_iso(), result.stop_reason, result.queries_used, result.hits_seen,
             result.pages_fetched, result.llm_tokens, run_id),
        )
        conn.commit()
        conn.close()
        if progress:
            progress(
                "research_stop",
                {
                    "reason": result.stop_reason,
                    "queries": result.queries_used,
                    "hits": result.hits_seen,
                    "fetches": result.pages_fetched,
                    "people": len(result.people),
                    "emails": len(result.emails),
                },
            )
    return result


def _is_placeholder_company_name(name: str) -> bool:
    cleaned = (name or "").strip()
    if not cleaned or cleaned[0].isdigit():
        return True
    low = cleaned.lower()
    return any(m in low for m in ("ai or ai ml", "intern job", "jobs in "))


async def run_research(
    settings: Settings,
    *,
    profile_id: str = "ai_ml",
    max_companies: int | None = 10,
    budget: ResearchBudget | None = None,
    dry_run: bool = False,
    progress: Callable[[str, dict[str, object]], None] | None = None,
) -> list[ResearchResult]:
    """Run bounded research for companies represented by the job table."""
    conn = connect(settings.db_path)
    init_schema(conn)
    rows = conn.execute(
        """SELECT c.name, c.domain
           FROM company c
           LEFT JOIN job j ON j.company_id=c.id
           LEFT JOIN research_run rr ON rr.company_id=c.id
           WHERE (j.id IS NOT NULL AND (j.profile_id=? OR j.profile_id IS NULL))
              OR c.source='csv'
           GROUP BY c.id, c.name, c.domain
           ORDER BY
               CASE WHEN COUNT(rr.id) = 0 THEN 0 ELSE 1 END ASC,
               MAX(CASE WHEN LOWER(COALESCE(j.location, '') || ' ' || COALESCE(j.title, ''))
                   LIKE '%remote%' THEN 1 ELSE 0 END) DESC,
               COALESCE(MAX(j.match_score), 0) DESC,
               c.id DESC""",
        (profile_id,),
    ).fetchall()
    conn.close()
    filtered_rows = []
    for row in rows:
        domain = (row["domain"] or "").strip().lower()
        name = (row["name"] or "").strip()
        if not domain or is_synthetic_domain(domain) or _is_placeholder_company_name(name):
            continue
        filtered_rows.append(row)
    if max_companies is not None:
        filtered_rows = filtered_rows[:max_companies]
    results: list[ResearchResult] = []
    for row in filtered_rows:
        domain = (row["domain"] or "").strip().lower()
        results.append(
            await research_company(
                settings,
                row["name"] or domain,
                domain,
                profile_id=profile_id,
                budget=budget,
                dry_run=dry_run,
                progress=progress,
            )
        )
    return results
