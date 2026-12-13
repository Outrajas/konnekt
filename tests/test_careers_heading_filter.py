from konnekt.sources.careers import _is_job_heading, parse_careers_page


def test_marketing_headings_rejected() -> None:
    for heading in [
        "Benefits",
        "Our Culture",
        "Have a specific HR question?",
        "Equal Opportunity Employer",
    ]:
        assert not _is_job_heading(heading, None, "uniphore.com")


def test_off_domain_link_rejected() -> None:
    assert not _is_job_heading("Benefits", "https://cigna.com/foo", "uniphore.com")
    assert not _is_job_heading("AI Engineer", "https://cigna.com/jobs/1", "uniphore.com")


def test_real_heading_accepted() -> None:
    assert _is_job_heading("Senior ML Engineer", "https://uniphore.com/jobs/123", "uniphore.com")


def test_workday_careers_page_skips_cleanly_without_false_jobs() -> None:
    html = """
    <html><body>
      <h2>Careers</h2>
      <a href="https://uniphore.wd503.myworkdayjobs.com/Uniphore">Open Roles</a>
      <h3>Benefits</h3>
      <a href="https://www.cigna.com/legal/compliance/machine-readable-files">Benefits</a>
      <h3>Our Culture</h3>
    </body></html>
    """
    jobs = parse_careers_page(
        html, "uniphore", "uniphore.com", "https://uniphore.com/careers"
    )
    assert jobs == []


def test_404_and_page_not_found_skipped() -> None:
    import asyncio
    from types import SimpleNamespace

    from konnekt.models import OperatorProfile
    from konnekt.stages.discovery import CompanyInput, discover_company_jobs

    html = (
        "<html><head><title>Page not found - Uniphore</title></head>"
        "<body><h1>Page not found</h1></body></html>"
    )
    assert parse_careers_page(html, "uniphore", "uniphore.com", "https://uniphore.com/jobs") == []
    assert not _is_job_heading("Page not found", "https://uniphore.com/", "uniphore.com")

    class FakeFetcher:
        async def fetch(self, url: str):
            return SimpleNamespace(
                url=url,
                final_url=url,
                status=404,
                html="<html><body><h1>Senior ML Engineer</h1></body></html>",
                tier=1,
            )

    jobs = asyncio.run(
        discover_company_jobs(
            CompanyInput("uniphore", "uniphore.com"),
            OperatorProfile(skills=["python"], target_titles=["ml engineer"]),
            fetcher=FakeFetcher(),
        )
    )
    assert jobs == []


def test_discovery_stops_on_workday_and_skips_homepage_headings() -> None:
    import asyncio
    from types import SimpleNamespace

    from konnekt.models import OperatorProfile
    from konnekt.stages.discovery import CompanyInput, discover_company_jobs

    seen_urls: list[str] = []

    class FakeFetcher:
        async def fetch(self, url: str):
            seen_urls.append(url)
            if url.endswith("/careers"):
                return SimpleNamespace(
                    url=url,
                    final_url=url,
                    status=200,
                    html='<html><body><a href="https://acme.wd5.myworkdayjobs.com/ext">Open</a></body></html>',
                    tier=1,
                )
            return SimpleNamespace(
                url=url,
                final_url=url,
                status=200,
                html="<html><body><h2>Sovereign AI Platform</h2></body></html>",
                tier=1,
            )

    jobs = asyncio.run(
        discover_company_jobs(
            CompanyInput("Acme", "acme.com"),
            OperatorProfile(skills=["python"], target_titles=["ml engineer"]),
            fetcher=FakeFetcher(),
        )
    )
    assert jobs == []
    assert seen_urls == ["https://acme.com/careers"]
