from __future__ import annotations

import asyncio

from konnekt.db import connect, init_schema
from konnekt.models import SearchHit
from konnekt.stages.research import ResearchBudget, research_company


class FakeSearch:
    async def search(self, query: str):
        return [
            SearchHit(
                title="Jane Smith - Head of Talent at Acme",
                url="https://acme.test/team",
                snippet="Jane Smith - Head of Talent at Acme jane.smith@acme.test",
            )
        ]


class FakeFetcher:
    async def fetch(self, url: str, **kwargs):
        class Response:
            html = """
            <section class="team-member">
              <h3>Jane Smith</h3>
              <p class="title">Head of Talent</p>
              <a href="mailto:jane.smith@acme.test">email</a>
            </section>
            """

        return Response()


def test_research_persists_trajectory_and_email(tmp_path, monkeypatch):
    db = tmp_path / "cache" / "konnekt.db"
    settings = type("Settings", (), {"db_path": db, "searxng_base_url": None})()
    conn = connect(db)
    init_schema(conn)
    conn.close()

    import konnekt.stages.research as research

    monkeypatch.setattr(research, "_provider", lambda settings, fetcher: ("fake", FakeSearch()))
    result = asyncio.run(
        research_company(
            settings,
            "Acme",
            "acme.test",
            role="Head of Talent",
            fetcher=FakeFetcher(),
            llm_client=False,
            budget=ResearchBudget(max_queries=2, max_hits=5, max_fetches=2),
        )
    )

    assert result.stop_reason == "person_and_email_found"
    assert result.people[0].name == "Jane Smith"
    assert "jane.smith@acme.test" in result.emails
    conn = connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM research_run").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM research_event").fetchone()[0] >= 3
        assert conn.execute("SELECT COUNT(*) FROM research_edge").fetchone()[0] >= 2
        assert conn.execute("SELECT COUNT(*) FROM person").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM email_candidate").fetchone()[0] == 1
        candidate = conn.execute(
            "SELECT evidence_tier, verification_method, verification_verdict "
            "FROM email_candidate"
        ).fetchone()
        assert tuple(candidate) == ("C", "unverified", "unknown")
    finally:
        conn.close()


def test_research_progress_reports_live_trajectory(tmp_path, monkeypatch):
    db = tmp_path / "cache" / "konnekt.db"
    settings = type("Settings", (), {"db_path": db, "searxng_base_url": None})()
    conn = connect(db)
    init_schema(conn)
    conn.close()

    import konnekt.stages.research as research

    monkeypatch.setattr(research, "_provider", lambda settings, fetcher: ("fake", FakeSearch()))
    events: list[str] = []
    asyncio.run(
        research_company(
            settings,
            "Acme",
            "acme.test",
            fetcher=FakeFetcher(),
            llm_client=False,
            progress=lambda kind, payload: events.append(kind),
            budget=ResearchBudget(max_queries=1, max_hits=1, max_fetches=1),
        )
    )

    assert events[:2] == ["research_start", "query"]
    assert "search_hit" in events
    assert "fetch" in events
    assert "person_clue" in events
    assert "email_clue" in events
    assert events[-1] == "research_stop"


def test_research_dry_run_does_not_network_or_write(tmp_path):
    db = tmp_path / "cache" / "konnekt.db"
    settings = type("Settings", (), {"db_path": db, "searxng_base_url": None})()

    class NoNetworkFetcher:
        async def fetch(self, *args, **kwargs):
            raise AssertionError("dry-run must not fetch")

    result = asyncio.run(
        research_company(
            settings,
            "Acme",
            "acme.example",
            fetcher=NoNetworkFetcher(),
            dry_run=True,
        )
    )

    assert result.stop_reason == "dry_run"
    assert not db.exists()


def test_research_aborts_on_search_exhausted(tmp_path, monkeypatch):
    import konnekt.stages.research as research
    from konnekt.sources.search import SearchExhausted

    db = tmp_path / "cache" / "konnekt.db"
    settings = type("Settings", (), {"db_path": db, "searxng_base_url": None})()
    conn = connect(db)
    init_schema(conn)
    conn.close()

    class BrokenSearch:
        async def search(self, query: str):
            raise SearchExhausted("search aborted after 3 consecutive failures")

    monkeypatch.setattr(research, "_provider", lambda settings, fetcher: ("wf", BrokenSearch()))
    result = asyncio.run(
        research_company(
            settings,
            "Acme",
            "acme.test",
            fetcher=FakeFetcher(),
            llm_client=False,
            budget=ResearchBudget(max_queries=5, max_hits=5, max_fetches=1),
        )
    )
    assert result.stop_reason.startswith("search_unreachable")
    assert result.queries_used == 1


def test_emails_filters_support_and_role_inboxes() -> None:
    from konnekt.stages.research import _emails

    found = _emails(
        "Email support@uniphore.com, qforsalessupport@uniphore.com, "
        "noreply@uniphore.com, flags@2x.webp, globe@3x.svg, icon@2x.avif, "
        "first.last@uniphore.com, jdoe@uniphore.com "
        "or umesh.sachdev@uniphore.com"
    )
    assert found == ["umesh.sachdev@uniphore.com"]


def test_placeholder_company_names_are_skipped() -> None:
    from konnekt.stages.research import _is_placeholder_company_name

    assert _is_placeholder_company_name("66369 Ai Or Ai Ml Intern Job")
    assert _is_placeholder_company_name("AI / ML Intern Job")
    assert not _is_placeholder_company_name("Uniphore")


def test_queries_and_relevance_guard_clean_slash_aliases() -> None:
    from konnekt.stages.research import _clean_company_for_search, _is_relevant_search_hit, _queries

    assert _clean_company_for_search("Kiprosh / Super Scale Labs / LawLytics") == "Kiprosh"
    qs = _queries("Kiprosh / Super Scale Labs / LawLytics", "AI Engineer", "kiprosh.com")
    assert all("Super Scale Labs" not in q for q in qs)
    assert not _is_relevant_search_hit(
        "https://xerotica.com/random",
        "Unrelated Page",
        "no match here",
        "kiprosh.com",
        "Kiprosh / Super Scale Labs",
    )
    assert _is_relevant_search_hit(
        "https://blog.thirdparty.example/post",
        "Engineering at Kiprosh",
        "Building AI teams",
        "kiprosh.com",
        "Kiprosh / Super Scale Labs",
    )


def test_research_keeps_searching_for_personal_email_beyond_corporate_hit(tmp_path, monkeypatch):
    from konnekt.stages import research

    db = tmp_path / "cache" / "konnekt.db"
    settings = type("Settings", (), {"db_path": db, "searxng_base_url": None})()
    conn = connect(db)
    init_schema(conn)
    conn.close()

    queries_seen: list[str] = []

    class SequencedSearch:
        async def search(self, query: str):
            queries_seen.append(query)
            if "@gmail.com" in query:
                return [
                    SearchHit(
                        title="Jane Smith - CTO at Acme",
                        url="https://acme.test/founders",
                        snippet="Jane Smith - CTO at Acme janesmith.cto@gmail.com",
                    )
                ]
            return [
                SearchHit(
                    title="Jane Smith - CTO at Acme",
                    url="https://acme.test/team",
                    snippet="Jane Smith - CTO at Acme jane@acme.test",
                )
            ]

    class SimpleFetcher:
        async def fetch(self, url: str, **kwargs):
            class Resp:
                html = "<p>Jane Smith - CTO at Acme</p>"
            return Resp()

    monkeypatch.setattr(
        research, "_provider", lambda settings, fetcher: ("fake", SequencedSearch())
    )
    result = asyncio.run(
        research_company(
            settings,
            "Acme",
            "acme.test",
            fetcher=SimpleFetcher(),
            llm_client=False,
            budget=ResearchBudget(max_queries=5, max_hits=10, max_fetches=2),
        )
    )
    assert any("@gmail.com" in q for q in queries_seen)
    assert "janesmith.cto@gmail.com" in result.emails
    assert research.is_personal_email("janesmith.cto@gmail.com") is True
    assert research.is_personal_email("jane@acme.test") is False


def test_snippet_only_directory_hosts_extract_without_fetching(tmp_path, monkeypatch) -> None:
    from konnekt.config import Settings
    from konnekt.stages import research

    settings = Settings(_env_file=None, db_path=tmp_path / "dir_snippet.db")
    fetched_urls: list[str] = []

    class DirSearch:
        async def search(self, query: str, limit: int = 10):
            return [
                SearchHit(
                    title="Jane Doe - VP Engineering at Acme | RocketReach",
                    url="https://rocketreach.co/jane-doe-email_12345",
                    snippet="Jane Doe works as VP Engineering at Acme. Email: jane.doe@acme.test",
                )
            ]

    class GuardFetcher:
        async def fetch(self, url: str, **kwargs):
            fetched_urls.append(url)
            if "rocketreach.co" in url:
                raise AssertionError(f"Should not HTTP fetch preview-only directory URL: {url}")

            class Resp:
                html = "<html></html>"

            return Resp()

    monkeypatch.setattr(
        research, "_provider", lambda settings, fetcher: ("fake", DirSearch())
    )
    qs = research._queries("Acme", "AI Intern", "acme.test")
    assert any("site:rocketreach.co" in q and "site:theorg.com" in q for q in qs)
    assert research._is_snippet_only_host("rocketreach.co") is True
    assert research._is_snippet_only_host("www.crunchbase.com") is True

    result = asyncio.run(
        research_company(
            settings,
            "Acme",
            "acme.test",
            fetcher=GuardFetcher(),
            llm_client=False,
            budget=ResearchBudget(max_queries=1, max_hits=5, max_fetches=3),
        )
    )
    assert not any("rocketreach.co" in u for u in fetched_urls)
    assert "jane.doe@acme.test" in result.emails


def test_github_org_contributor_emails_extracts_patch_author(tmp_path) -> None:
    from konnekt.stages import research

    class OrgFetcher:
        policy = object()

        async def fetch(self, url: str, **kwargs):
            class Resp:
                html = ""

            resp = Resp()
            if "api.github.com/users/acme/repos" in url:
                resp.html = '[{"full_name": "acme/core"}]'
            elif url.endswith("/acme/core/commit/HEAD.patch"):
                resp.html = (
                    "From: Alice Dev <alice.dev@gmail.com>\n"
                    "Subject: [PATCH] fix bug\n"
                )
            return resp

    res = asyncio.run(
        research._github_org_contributor_emails("Acme", "acme.ai", OrgFetcher())
    )
    assert res == [
        ("Alice Dev", "alice.dev@gmail.com", "https://github.com/acme/core/commit/HEAD.patch")
    ]

    settings = research.Settings(_env_file=None, db_path=tmp_path / "gh_org.db")
    r_out = asyncio.run(
        research_company(
            settings,
            "Acme",
            "acme.ai",
            fetcher=OrgFetcher(),
            llm_client=False,
            budget=ResearchBudget(max_queries=0, max_hits=0, max_fetches=1),
        )
    )
    assert any(p.name == "Alice Dev" for p in r_out.people)
    assert "alice.dev@gmail.com" in r_out.emails


def test_hr_personal_email_deep_walk_by_name(tmp_path, monkeypatch) -> None:
    from konnekt.stages import research

    settings = research.Settings(_env_file=None, db_path=tmp_path / "hr_walk.db")

    class HrSearch:
        async def search(self, query: str, limit: int = 10):
            if "linkedin.com/in" in query:
                return [
                    SearchHit(
                        title="Priya Nair - Talent Acquisition Lead at Nimbus AI | LinkedIn",
                        url="https://www.linkedin.com/in/priya-nair-hr",
                        snippet="Talent Acquisition Lead at Nimbus AI",
                    )
                ]
            if "Priya Nair" in query:
                return [
                    SearchHit(
                        title="Priya Nair (@priyahiring) — Nimbus AI hiring notes",
                        url="https://priyanair.substack.com/p/hiring-nimbus",
                        snippet="Priya Nair recruiting AI interns at Nimbus AI",
                    )
                ]
            return []

    class HrFetcher:
        async def fetch(self, url: str, **kwargs):
            class Resp:
                status_code = 200
                tier = 1
                final_url = url
                html = ""

            resp = Resp()
            if url == "https://priyanair.substack.com/p/hiring-nimbus":
                resp.html = (
                    "<html><body><h2>Priya Nair</h2><p>Talent Acquisition Lead at Nimbus AI</p>"
                    '<a href="/about">Contact</a></body></html>'
                )
            elif url == "https://priyanair.substack.com/about":
                resp.html = (
                    "<html><body><h2>Priya Nair</h2><p>Nimbus AI Hiring</p>"
                    "<p>Ping priya.nair.hr@gmail.com</p></body></html>"
                )
            return resp

    monkeypatch.setattr(research, "_provider", lambda settings, fetcher: ("fake", HrSearch()))
    result = asyncio.run(
        research_company(
            settings,
            "Nimbus AI",
            "nimbusai.in",
            fetcher=HrFetcher(),
            llm_client=False,
            skip_inner_walk=True,
            budget=ResearchBudget(max_queries=3, max_hits=10, max_fetches=1),
        )
    )
    assert "priya.nair.hr@gmail.com" in result.emails
    assert "hr_walk_found=" in result.stop_reason


def test_hr_walk_targets_only_companies_missing_hr_mail(tmp_path, monkeypatch) -> None:
    from konnekt.db import connect, init_schema
    from konnekt.stages import perpetual, research

    db_path = tmp_path / "hr_targets.db"
    conn = connect(db_path)
    init_schema(conn)
    conn.execute(
        "INSERT INTO company(id, name, domain, source, created_at) "
        "VALUES (1, 'HasHR AI', 'hashr.ai', 'csv', '2026-12-23T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO person(id, company_id, first_name, last_name, title, created_at, updated_at) "
        "VALUES (10, 1, 'Ria', 'Sen', 'Talent Acquisition Lead', "
        "'2026-12-23T00:00:00Z', '2026-12-23T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO email_candidate(person_id, email, source, evidence_tier, found_on_web, "
        "verification_verdict, created_at) VALUES (10, 'ria@hashr.ai', 'research-web', 'A', "
        "1, 'send', '2026-12-23T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO company(id, name, domain, source, created_at) "
        "VALUES (2, 'NeedHR AI', 'needhr.ai', 'csv', '2026-12-23T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO person(id, company_id, first_name, last_name, title, created_at, updated_at) "
        "VALUES (20, 2, 'Asha', 'Rao', 'HR Manager', "
        "'2026-12-23T00:00:00Z', '2026-12-23T00:00:00Z')"
    )
    conn.commit()
    conn.close()

    settings = research.Settings(
        _env_file=None,
        db_path=db_path,
        output_dir=tmp_path / "out",
        data_dir=tmp_path,
    )
    picked = perpetual._pick_companies_missing_hr_mail(settings)
    assert [row[2] for row in picked] == ["needhr.ai"]

    seen_domains: list[str] = []

    class FakeHrSearch:
        async def search(self, query: str, limit: int = 10):
            if "Asha Rao" in query:
                return [
                    SearchHit(
                        title="Asha Rao (@asha_hr) — NeedHR AI",
                        url="https://asharao.medium.com/hiring",
                        snippet="Reach asha.rao.hr@gmail.com for NeedHR AI roles",
                    )
                ]
            return []

    class FakeHrFetcher:
        pool = None

        async def fetch(self, url: str, **kwargs):
            class Resp:
                status_code = 200
                tier = 1
                final_url = url
                html = (
                    "<html><body><p>Asha Rao HR Manager at NeedHR AI: "
                    "asha.rao.hr@gmail.com</p></body></html>"
                )

            return Resp()

    orig_research = perpetual.research_company

    async def spy_research(s, comp, dom, **kwargs):
        seen_domains.append(dom)
        return await orig_research(s, comp, dom, **kwargs)

    monkeypatch.setattr(perpetual, "research_company", spy_research)
    stats = asyncio.run(
        perpetual.run_hr_walk_all(
            settings,
            use_llm=False,
            refresh_proxies=False,
            item_pause_s=0.0,
            fetcher=FakeHrFetcher(),
            search_provider=FakeHrSearch(),
        )
    )
    assert seen_domains == ["needhr.ai"]
    assert stats.companies_enriched == 1
    assert stats.emails_verified >= 1


def test_student_academic_and_github_fork_filters(tmp_path) -> None:
    from konnekt.models import SearchHit
    from konnekt.sources.people import is_academic_email, is_student_or_intern_profile
    from konnekt.sources.search import parse_person_snippet
    from konnekt.stages import research

    assert is_academic_email("student@e.ntu.edu.sg") is True
    assert is_academic_email("alum@bu.edu") is True
    assert is_academic_email("hiring@acme.ai") is False

    assert is_student_or_intern_profile("Former AI Intern", "PSG College B.Tech") is True
    assert is_student_or_intern_profile("AI Intern", "Seeking summer 2027") is True
    assert is_student_or_intern_profile("University Recruiter", "Hiring grads") is False
    # Regression checks for false positives fixed after student guard audit
    assert (
        is_student_or_intern_profile("to be announced", "ZS role for BE/BTech graduates")
        is False
    )
    assert (
        is_student_or_intern_profile(
            "Talent Acquisition Specialist",
            "A former intern publicly described converting into a Junior Data Analyst.",
        )
        is False
    )
    assert (
        is_student_or_intern_profile(
            "The current employer posting says the six-month onsite Data Engineering Intern "
            "will work directly with the founders.",
            "",
        )
        is False
    )
    assert (
        is_student_or_intern_profile(
            "Delivery Lead",
            "Experience: Askable · Education: University of Queensland",
        )
        is False
    )

    assert (
        parse_person_snippet(
            SearchHit(
                title="Rohan Patel - B.Tech Student / Former AI Intern at Acme | LinkedIn",
                url="https://www.linkedin.com/in/rohan-patel",
                snippet="Education: Drexel University",
            ),
            expected_company="Acme",
        )
        is None
    )

    class ForkOnlyFetcher:
        policy = object()

        async def fetch(self, url: str, **kwargs):
            class Resp:
                html = ""

            resp = Resp()
            if "api.github.com/users/anthropic/repos" in url:
                resp.html = '[{"full_name": "Anthropic/react", "fork": true}]'
            elif url.endswith("/Anthropic/react/commit/HEAD.patch"):
                resp.html = "From: Student Dev <student.dev@mit.edu>\n"
            return resp

    res = asyncio.run(
        research._github_org_contributor_emails("Anthropic", "anthropic.com", ForkOnlyFetcher())
    )
    assert res == []
