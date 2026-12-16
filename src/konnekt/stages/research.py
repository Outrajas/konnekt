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
from konnekt.sources.people import _is_probable_name, extract_people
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
    ".woff", ".woff2", ".ttf", ".css", ".js",
)
_PLACEHOLDER_EMAIL_LOCALS = frozenset({
    "first.last", "firstlast", "flast", "first", "lastf",
    "jdoe", "doej", "john", "jane", "user", "name", "example", "test", "yourname",
})


def _emails(text: str) -> list[str]:
    out: set[str] = set()
    for value in re.findall(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", text, re.I):
        low = value.lower()
        local = low.split("@", 1)[0]
        if low.endswith(_ASSET_EMAIL_SUFFIXES) or "@2x." in low or "@3x." in low:
            continue
        if local in _PLACEHOLDER_EMAIL_LOCALS:
            continue
        if local in _ROLE_INBOX_LOCAL_PARTS or local.endswith(("support", "noreply", "no-reply")):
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


def _queries(company: str, role: str, domain: str, *, bangalore: bool = False) -> list[str]:
    clean_company = _clean_company_for_search(company)
    role_part = role or "hiring manager recruiter talent acquisition"
    loc = ' ("Bangalore" OR "Bengaluru")' if bangalore else ""
    return [
        f'site:linkedin.com/in "{clean_company}"{loc} '
        '(recruiter OR "talent acquisition" OR "engineering manager")',
        f'site:github.com "{clean_company}"{loc}',
        f'site:{domain} (team OR people OR leadership OR about OR engineering OR blog OR press)',
        f'"{domain}" "@{domain}" (email OR contact OR engineering OR team OR recruiter)',
        (
            f'"{clean_company}" '
            '("@gmail.com" OR "@proton.me" OR "@pm.me" OR "@outlook.com" OR "@yahoo.com")'
        ),
        f'"{clean_company}" '
        "(site:medium.com OR site:substack.com OR site:dev.to OR site:huggingface.co)",
        (
            f'"{clean_company}" '
            "(site:wellfound.com/company OR site:crunchbase.com OR site:news.ycombinator.com)"
        ),
        (
            f'"{clean_company}"{loc} "{role_part}" '
            '(recruiter OR "talent acquisition" OR founder OR CTO)'
        ),
        f'"{clean_company}"{loc} "{role_part}" email',
        f'"{clean_company}" "{role_part}" (salary OR compensation OR pay)',
        f'site:glassdoor.com "{clean_company}" "{role_part}"',
    ]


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
    llm_client=None,
    dry_run: bool = False,
    progress: Callable[[str, dict[str, object]], None] | None = None,
) -> ResearchResult:
    """Research one company until a supported person/email is found or budget ends."""

    from konnekt.web.fetcher import Fetcher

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
    queue = _queries(
        company,
        role,
        domain,
        bangalore=bool(getattr(settings, "bangalore_only", False)),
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

    try:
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
                    for l_url in ledger_urls[:3]:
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
                # Search snippets already yielded name/title/slug; skip HTTP 999 walls.
                if host_low == "linkedin.com" or host_low.endswith(".linkedin.com"):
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
            if people_by_name and any(person_emails.values()):
                result.stop_reason = "person_and_email_found"
                break
        if not result.stop_reason:
            result.stop_reason = (
                "query_budget"
                if result.queries_used >= budget.max_queries
                else "no_more_queries"
            )
        # Wide-web agentic crawl: run when no people found OR no email clues found yet
        conn.commit()
        if (not people_by_name or not any(person_emails.values())) and not dry_run:
            from konnekt.site_ledger import lookup_site_intel
            from konnekt.sources.people_agent import find_people_agentic

            known = lookup_site_intel(settings.db_path, domain)
            ordered_paths: list[str] = []
            for p in [*(known.people_paths if known else []), "/about", "/team", "/careers"]:
                if p and p not in ordered_paths:
                    ordered_paths.append(p)

            agentic_found = 0
            for path_suffix in ordered_paths[:4]:
                if people_by_name and any(person_emails.values()):
                    break
                try:
                    agentic_result = await find_people_agentic(
                        company=company,
                        start_url=f"https://{domain}{path_suffix}",
                        goal=(
                            "find HR, talent acquisition, or engineering managers "
                            "and public emails"
                        ),
                        llm_client=llm_client,
                        fetcher=fetcher,
                        max_pages=4,
                        max_tokens=15_000,
                        db_path=settings.db_path,
                    )
                    for person in agentic_result.people:
                        if person.name.lower() not in people_by_name:
                            people_by_name[person.name.lower()] = person
                            agentic_found += 1
                    for pname, emails_found in agentic_result.emails_by_person.items():
                        email_map = person_emails.setdefault(pname, {})
                        for em in emails_found:
                            email_map.setdefault(em, set()).add(f"https://{domain}{path_suffix}")
                            if em not in result.emails:
                                result.emails.append(em)
                    for pname, note_text, src_url in agentic_result.evidence_notes:
                        pid = _upsert_person(
                            conn,
                            company_id,
                            people_by_name.get(pname.lower())
                            or PersonCandidate(name=pname, title="Team Member", company=company),
                            profile_id,
                        )
                        if pid:
                            conn.execute(
                                """INSERT INTO evidence(person_id, company_id, kind, value,
                                   professional, created_at) VALUES (?, ?, 'professional_intel',
                                   ?, 1, ?)""",
                                (pid, company_id, f"{note_text} ({src_url})", clock.utcnow_iso()),
                            )
                except Exception as exc:
                    result.stop_reason += f"; agentic_error={type(exc).__name__}"
                conn.commit()
            if agentic_found:
                result.stop_reason += f"; agentic_found={agentic_found}"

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
                        ev_kind = "research_email" if is_corp else "professional_email"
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
                               VALUES (?, ?, 'research-web', 'C', 1, 'unverified',
                                       'unknown', 0.25, ?, ?) ON CONFLICT(person_id,email)
                               DO UPDATE SET found_on_web=1, notes=excluded.notes""",
                            (
                                person_id,
                                email,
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
