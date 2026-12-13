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
