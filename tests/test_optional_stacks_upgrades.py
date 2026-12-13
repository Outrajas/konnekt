from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from konnekt.cli import app
from konnekt.config import Settings
from konnekt.sources.careers import parse_careers_page
from konnekt.sources.people import walk_company_people
from konnekt.sources.search import DdgsSearchProvider, build_search_provider
from konnekt.sources.wayback import (
    build_cdx_url,
    fetch_archived_page,
    parse_cdx_snapshots,
    snapshot_url,
)
from konnekt.web import FetchResult
from konnekt.web.errors import TierUnavailable
from konnekt.web.parse_adaptive import (
    extract_career_links_adaptive,
    extract_jsonld_jobs,
    extract_people_adaptive,
)
from konnekt.web.policy import DomainRule
from konnekt.web.tiers.stealth import require_allowed


def test_wayback_cdx_parsing_newest_first() -> None:
    cdx_url = build_cdx_url("https://acme.example/team", limit=3)
    assert "web.archive.org/cdx/search/cdx" in cdx_url
    payload = json.dumps(
        [
            ["timestamp", "original", "statuscode", "mimetype"],
            ["20240101000000", "https://acme.example/team", "200", "text/html"],
            ["20250615120000", "https://acme.example/team", "200", "text/html"],
        ]
    )
    snaps = parse_cdx_snapshots(payload)
    assert snaps[0] == ("20250615120000", "https://acme.example/team")
    assert snapshot_url(*snaps[0]) == "https://web.archive.org/web/20250615120000id_/https://acme.example/team"


def test_wayback_blocks_denylist_targets_before_fetching() -> None:
    calls: list[str] = []

    class _MockRouter:
        denylist = {"dehashed.com", "facebook.com"}
        policy = SimpleNamespace(resolve=lambda h: DomainRule(enabled=True))

        async def fetch(self, url: str, **kwargs):
            calls.append(url)
            raise AssertionError("denylisted host must not trigger Wayback requests")

    res = asyncio.run(fetch_archived_page(_MockRouter(), "https://dehashed.com/user"))
    assert res is None
    assert calls == []


def test_wayback_fetches_latest_snapshot() -> None:
    cdx_body = json.dumps(
        [
            ["timestamp", "original", "statuscode", "mimetype"],
            ["20250201010101", "https://acme.example/team", "200", "text/html"],
        ]
    )
    html_body = (
        "<html><body><h1>Team</h1><p>Jane Smith - Head of AI</p>"
        + ("x" * 120)
        + "</body></html>"
    )

    class _MockRouter:
        denylist: set[str] = set()
        policy = SimpleNamespace(resolve=lambda h: DomainRule(enabled=True))

        async def fetch(self, url: str, **kwargs):
            if "cdx/search/cdx" in url:
                return FetchResult(url, url, 200, cdx_body, "", 1, False, False, "")
            return FetchResult(url, url, 200, html_body, "", 1, False, False, "")

    res = asyncio.run(fetch_archived_page(_MockRouter(), "https://acme.example/team"))
    assert res is not None
    assert "Jane Smith" in res.html


def test_walk_company_people_falls_back_to_wayback() -> None:
    cdx_body = json.dumps(
        [
            ["timestamp", "original", "statuscode", "mimetype"],
            ["20250201010101", "https://acme.ai/team", "200", "text/html"],
        ]
    )
    html_body = (
        "<html><body><h2>Jane Doe</h2><p>Head of Talent</p>" + ("x" * 120) + "</body></html>"
    )

    class _RealLikeRouter:
        denylist: set[str] = set()
        policy = SimpleNamespace(resolve=lambda h: DomainRule(enabled=True))
        budget = object()

        async def fetch(self, url: str, **kwargs):
            if "cdx/search/cdx" in url:
                return FetchResult(url, url, 200, cdx_body, "", 1, False, False, "")
            if "web.archive.org/web/" in url:
                return FetchResult(url, url, 200, html_body, "", 1, False, False, "")
            from konnekt.web.errors import FetchFailed

            raise FetchFailed("live blocked")

    people = asyncio.run(
        walk_company_people("Acme", "acme.ai", fetcher=_RealLikeRouter(), max_pages=1)
    )
    assert any(p.name == "Jane Doe" for p in people)


def test_adaptive_jsonld_and_careers_fallback(tmp_path) -> None:
    jsonld_html = """
    <html><head><script type="application/ld+json">
    {"@context":"https://schema.org","@type":"JobPosting","title":"ML Intern",
     "url":"/jobs/ml-intern",
     "hiringOrganization":{"@type":"Organization","name":"Acme AI"},
     "jobLocation":{"@type":"Place","address":{"addressLocality":"Bengaluru","addressCountry":"IN"}}}
    </script></head><body></body></html>
    """
    jobs = extract_jsonld_jobs(jsonld_html, "Acme", "acme.ai", "https://acme.ai/careers")
    assert len(jobs) == 1
    assert jobs[0].title == "ML Intern"
    assert jobs[0].location == "Bengaluru, IN"
    parsed_jsonld = parse_careers_page(jsonld_html, "Acme", "acme.ai", "https://acme.ai/careers")
    assert parsed_jsonld[0].title == "ML Intern"

    card_html = """
    <html><body>
      <nav><a href="/about">About Us</a><a href="/jobs">Jobs</a></nav>
      <div class="job-card"><a href="/jobs/ai-engineer">AI Engineer (Bengaluru)</a></div>
      <div class="job-card"><a href="/jobs/ml-intern">Machine Learning Intern</a></div>
    </body></html>
    """
    db_file = tmp_path / "selectors.db"
    card_jobs = extract_career_links_adaptive(
        card_html, "Acme", "acme.ai", "https://acme.ai/careers", storage_path=db_file
    )
    titles = {j.title for j in card_jobs}
    assert titles == {"AI Engineer (Bengaluru)", "Machine Learning Intern"}
    # parse_careers_page uses adaptive fallback when no h1/h2/h3 headings exist
    parsed = parse_careers_page(card_html, "Acme", "acme.ai", "https://acme.ai/careers")
    assert {j.title for j in parsed} >= {"AI Engineer (Bengaluru)", "Machine Learning Intern"}


def test_adaptive_people_extraction(tmp_path) -> None:
    html = """
    <html><body>
      <div class="team-card">Jane Doe
Head of Talent</div>
      <div class="team-card">Arjun Rao
VP Engineering</div>
    </body></html>
    """
    people = extract_people_adaptive(
        html, "https://acme.ai/team", "Acme", storage_path=tmp_path / "people.db"
    )
    assert {(p.name, p.title) for p in people} == {
        ("Jane Doe", "Head of Talent"),
        ("Arjun Rao", "VP Engineering"),
    }


def test_ddgs_search_provider_normalizes_and_is_in_waterfall(monkeypatch) -> None:
    class _FakeDDGS:
        def text(self, query: str, max_results: int = 10):
            return [
                {"title": "Acme Careers", "href": "https://acme.ai/careers", "body": "Hiring ML"},
                {"title": "Bad", "href": "javascript:void(0)", "body": "ignore"},
                {"title": "Duplicate", "href": "https://acme.ai/careers", "body": "dup"},
            ]

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=_FakeDDGS))
    provider = DdgsSearchProvider(max_results=5)
    hits = asyncio.run(provider.search("acme ai careers"))
    assert len(hits) == 1
    assert hits[0].url == "https://acme.ai/careers"

    kind, wf = build_search_provider(Settings())
    assert kind == "waterfall"
    assert any(name == "ddgs" for name, _ in wf.providers)


def test_stealth_require_allowed_matches_browser_policy() -> None:
    require_allowed(DomainRule(enabled=True, max_tier=3, allow_browser=True), browser_enabled=True)
    with pytest.raises(TierUnavailable):
        require_allowed(
            DomainRule(enabled=True, max_tier=2, allow_browser=True), browser_enabled=True
        )
    with pytest.raises(TierUnavailable):
        require_allowed(
            DomainRule(enabled=True, max_tier=3, allow_browser=True), browser_enabled=False
        )


def test_doctor_reports_upgraded_stacks(monkeypatch) -> None:
    runner = CliRunner()
    res = runner.invoke(app, ["doctor"])
    assert res.exit_code == 0
    assert "ddgs search client:" in res.output
    assert "Markdown pipeline:" in res.output
    assert "Wayback fallback:" in res.output
    assert "SearXNG:" in res.output
    assert "Local Ollama:" in res.output
