import re
from pathlib import Path

from konnekt.models import Job, OperatorProfile
from konnekt.sources.ats import (
    detect_ats_link,
    parse_ashby,
    parse_greenhouse,
    parse_lever,
)
from konnekt.sources.careers import is_js_shell, parse_careers_page
from konnekt.sources.hn import hiring_comments, parse_hiring_comment
from konnekt.sources.search import (
    ReplaySearchProvider,
    SearxngProvider,
    dedupe_people,
    parse_person_snippet,
)
from konnekt.stages.discovery import CompanyInput, discover_company_jobs
from konnekt.stages.matching import match_job
from konnekt.stages.profile import extract_profile
from konnekt.web.errors import Blocked

FIXTURES = Path(__file__).parent / "fixtures" / "sources" / "phase13"


def test_ats_parsers_match_live_response_fixtures() -> None:
    greenhouse = parse_greenhouse(
        (FIXTURES / "greenhouse.json").read_text(encoding="utf-8"), "Stripe", "stripe.com"
    )
    lever = parse_lever(
        (FIXTURES / "lever.json").read_text(encoding="utf-8"), "Example", "example.org"
    )
    ashby = parse_ashby(
        (FIXTURES / "ashby.json").read_text(encoding="utf-8"), "Linear", "linear.app"
    )

    assert greenhouse and all(job.source == "greenhouse" for job in greenhouse)
    assert lever and all(job.source == "lever" for job in lever)
    assert ashby and all(job.source == "ashby" for job in ashby)
    assert all(job.url.startswith("https://") for job in greenhouse + lever + ashby)
    fixture_text = " ".join(path.read_text(encoding="utf-8") for path in FIXTURES.glob("*.json"))
    assert not re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", fixture_text)


def test_ats_link_detection_only_accepts_known_hosts() -> None:
    assert detect_ats_link(["https://jobs.lever.co/example/123"]) == ("lever", "example")
    assert detect_ats_link(["https://jobs.ashbyhq.com/example"]) == ("ashby", "example")
    assert detect_ats_link(["https://malicious.test/greenhouse/example"]) is None


def test_profile_and_job_matching_are_deterministic() -> None:
    profile = extract_profile("Python SQL software engineer AWS")
    job = Job(
        company="Acme",
        domain="acme.example",
        title="Junior Python Engineer",
        url="https://jobs.example.org/1",
        description="Build APIs using Python and SQL",
        source="fixture",
    )
    matched = match_job(job, profile)
    assert "skill:python" in matched.match_reasons
    assert matched.match_score > 0
    assert profile.skills == ["aws", "python", "sql"]


def test_hn_who_is_hiring_comment_extracts_professional_email_signal() -> None:
    job = parse_hiring_comment(
        {
            "id": 123,
            "text": (
                "Acme | Junior Data Engineer | Remote. Please email "
                "jobs@example.org with your resume."
            ),
        }
    )
    assert job is not None
    assert job.company == "Acme"
    assert job.title == "Junior Data Engineer"
    assert job.invites_email
    assert "jobs@example.org" in job.description


async def test_hn_comment_fetch_uses_only_top_level_story_kids() -> None:
    requested = []

    async def fetch_json(url: str):
        requested.append(url)
        return {"id": 12, "text": "Acme | Engineer | email jobs@example.org with resume"}

    items = await hiring_comments(fetch_json, {"kids": [12, 13]}, max_comments=1)

    assert len(items) == 1
    assert requested == ["https://hacker-news.firebaseio.com/v0/item/12.json"]


def test_careers_heading_extraction_and_js_shell_signal() -> None:
    page = '<h2><a href="/jobs/1">Software Engineer</a></h2>'
    jobs = parse_careers_page(page, "Acme", "acme.test", "https://acme.test/careers")
    assert jobs[0].title == "Software Engineer"
    assert jobs[0].url == "https://acme.test/jobs/1"
    assert is_js_shell("<div id='root'></div><script></script>")
    assert (
        parse_careers_page(
            "<div id='root'></div><script></script>", "A", "a.test", "https://a.test"
        )
        == []
    )


async def test_replay_people_search_parses_and_deduplicates_snippets() -> None:
    provider = ReplaySearchProvider(Path("data/fixtures/people/sample"))
    hits = await provider.search('site:linkedin.com/in "Acme"')
    candidates = [item for hit in hits if (item := parse_person_snippet(hit, "Acme"))]
    candidates = dedupe_people(candidates)

    assert [(item.name, item.title) for item in candidates] == [
        ("Jane Doe", "Engineering Manager"),
        ("Riley Chen", "Talent Acquisition"),
    ]
    assert all("example.org" in item.url for item in candidates)


async def test_searxng_provider_routes_json_fetch_through_injected_router() -> None:
    class Response:
        html = (
            '{"results":[{"title":"Jane Doe - Engineering Manager at Acme",'
            '"url":"https://example.org/jane","content":"Works at Acme"}]}'
        )

    class Router:
        calls = []

        async def fetch(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return Response()

    router = Router()
    hits = await SearxngProvider("http://searxng.local/", fetcher=router).search("Acme roles")

    assert len(hits) == 1
    assert hits[0].title.startswith("Jane Doe")
    assert router.calls[0][1] == {"min_tier": 1, "max_tier": 1, "purpose": "search"}


async def test_company_discovery_propagates_blocks_instead_of_trying_more_paths() -> None:
    class BlockedRouter:
        calls = []

        async def fetch(self, url, **kwargs):
            self.calls.append(url)
            raise Blocked("fictional blocked response")

    router = BlockedRouter()
    try:
        await discover_company_jobs(
            CompanyInput("Acme", "acme.invalid"), OperatorProfile(), fetcher=router
        )
    except Blocked:
        pass
    else:
        raise AssertionError("block should stop discovery")
    assert len(router.calls) == 1


def test_remote_boost_and_20k_pay_floor() -> None:
    from konnekt.job_intel import SalaryInfo, passes_pay_floor
    from konnekt.sources.consolidated import is_excluded_low_value_company
    from konnekt.sources.wellfound import filter_jobs_for_operator

    profile = OperatorProfile(
        skills=["python"],
        target_titles=["ai engineer"],
        location_preferences=["remote", "India"],
    )
    remote_job = Job(
        company="RemoteCo",
        domain="remoteco.ai",
        title="AI Engineer",
        url="https://remoteco.ai/jobs/1",
        location="Remote - Worldwide",
        description="Python LLM role",
        source="remotive",
    )
    onsite_job = Job(
        company="OnsiteCo",
        domain="onsiteco.ai",
        title="AI Engineer",
        url="https://onsiteco.ai/jobs/1",
        location="Mumbai",
        description="Python LLM role",
        source="instahyre",
    )
    m_rem = match_job(remote_job, profile)
    m_on = match_job(onsite_job, profile)
    assert m_rem.remote is True
    assert "remote match" in m_rem.match_reasons
    assert m_rem.match_score > m_on.match_score
    assert len(filter_jobs_for_operator([remote_job])) == 1

    assert passes_pay_floor(None, min_monthly_inr=30_000) is True
    assert passes_pay_floor(
        SalaryInfo(30_000, 35_000, "INR", "month", "30k"), min_monthly_inr=30_000
    )
    assert not passes_pay_floor(
        SalaryInfo(25_000, 28_000, "INR", "month", "25k"), min_monthly_inr=30_000
    )
    assert not is_excluded_low_value_company("GoodCo", "Intern stipend Rs 35,000/month")[0]
    assert is_excluded_low_value_company("GoodCo", "Intern stipend Rs 25,000/month")[0]
    assert is_excluded_low_value_company("GoodCo", "AI Intern (Ahmedabad, Rs 20k/mo)")[0]
    assert is_excluded_low_value_company("Anaxee", "Agentic AI Engineer Intern")[0]
    assert not is_excluded_low_value_company(
        "hussh", "Pay: ₹40,000/month fixed + up to ₹10,000/month variable"
    )[0]
