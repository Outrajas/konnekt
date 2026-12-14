"""Individual source-by-source & previously-unreachable contract tests."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from typer.testing import CliRunner

import konnekt.cli as cli
from konnekt.config import Settings
from konnekt.models import OperatorProfile
from konnekt.web.tiers.http import RawResponse


def _profile() -> OperatorProfile:
    return OperatorProfile(
        target_titles=["ai/ml intern", "machine learning intern"],
        location_preferences=["Bengaluru"],
    )


@pytest.mark.asyncio
async def test_previously_unreachable_sources_individually(tmp_path: Path, monkeypatch) -> None:
    """Verify every previously blocked/failing source routes, escalates, and parses cleanly."""
    from konnekt.db import connect, init_schema
    from konnekt.sources.cutshort import fetch_cutshort_jobs
    from konnekt.sources.foundit import fetch_foundit_jobs
    from konnekt.sources.glassdoor import fetch_glassdoor_jobs
    from konnekt.sources.hirist import fetch_hirist_jobs
    from konnekt.sources.indeed import fetch_indeed_jobs
    from konnekt.sources.linkedin import fetch_linkedin_jobs
    from konnekt.sources.naukri import fetch_naukri_jobs
    from konnekt.sources.platforms import slugify_term
    from konnekt.sources.startup_jobs import fetch_startup_jobs
    from konnekt.sources.wtj import fetch_wtj_jobs
    from konnekt.web.fetcher import Fetcher

    assert slugify_term("ai/ml intern") == "ai-ml-intern"

    db = tmp_path / "unreachable.db"
    conn = connect(db)
    init_schema(conn)
    conn.close()

    policy = tmp_path / "policy.toml"
    policy.write_text(
        '["default"]\nenabled = true\nmin_delay_s = 0\nmax_delay_s = 0\n'
        "daily_cap = 100\nmax_tier = 3\nallow_browser = true\nobey_robots = false\n",
        encoding="utf-8",
    )
    settings = Settings(
        _env_file=None,
        db_path=db,
        cache_dir=tmp_path / "cache",
        domain_policy_path=policy,
        denylist_hosts_path=tmp_path / "deny.txt",
        proxy_file=None,
        browser_enabled=True,
        rolling_budget=True,
    )
    prof = _profile()

    seen_urls: list[str] = []

    async def fake_fetch_tier(tier, url, _rule, *, force_httpx=False, proxy=None):
        seen_urls.append(f"T{tier}:{url}")
        if "indeed.com/rss" in url:
            if tier < 2:
                return RawResponse(url, 403, {}, "Just a moment...", "scrapling")
            return RawResponse(
                url,
                200,
                {},
                "<rss><channel><item><title>AI Intern - TestCo - Bengaluru</title>"
                "<link>https://in.indeed.com/viewjob?jk=jk111</link>"
                "<source>TestCo</source></item></channel></rss>",
                "scrapling",
            )
        if "indeed.com/jobs" in url:
            if tier < 3:
                return RawResponse(url, 403, {}, "Just a moment...", "scrapling")
            return RawResponse(
                url,
                200,
                {},
                "<a href='/viewjob?jk=jk222'>ML Intern</a>",
                "browser",
            )
        if "glassdoor.co.in" in url:
            if tier < 2:
                return RawResponse(url, 403, {}, "Access Denied", "scrapling")
            return RawResponse(
                url,
                200,
                {},
                "<a href='/Job/index.htm'>Jobs</a>"
                "<a href='/job-listing/ai-intern-sarvam-jl_123.htm'>AI Intern</a>",
                "browser",
            )
        if "linkedin.com/jobs-guest" in url:
            return RawResponse(
                url,
                200,
                {},
                "<ul><li><h3 class='base-search-card__title'>ML Intern</h3>"
                "<h4 class='base-search-card__subtitle'>Krutrim</h4>"
                "<span class='job-search-card__location'>Bengaluru</span>"
                "<a class='base-card__full-link' "
                "href='https://in.linkedin.com/jobs/view/999?trk=x'>view</a></li></ul>",
                "curl_cffi",
            )
        if "naukri.com" in url:
            assert "/ai/ml-" not in url
            return RawResponse(
                url,
                200,
                {},
                "<script id='__KONNEKT_XHR__' type='application/json'>"
                '[{"url":"/jobapi","payload":{"jobDetails":[{"title":"ML Intern",'
                '"companyName":"NaukriCo","jdURL":"/job-listings-11"}]}}]</script>',
                "browser",
            )
        if "hirist" in url:
            assert "/ai/ml-" not in url
            return RawResponse(
                url,
                200,
                {},
                "<script id='__KONNEKT_XHR__' type='application/json'>"
                '[{"url":"/feed","payload":{"jobs":[{"title":"AI Intern",'
                '"company":"HiristCo","url":"https://www.hirist.tech/j/123"}]}}]</script>',
                "browser",
            )
        if "foundit.in" in url:
            return RawResponse(
                url,
                200,
                {},
                "<a href='/job/ai-intern-bengaluru-1234'>AI Intern at FounditCo</a>",
                "browser",
            )
        if "cutshort.io" in url:
            assert "/jobs/ai/ml-" not in url
            return RawResponse(
                url,
                200,
                {},
                "<a href='https://cutshort.io/job/ml-intern-bengaluru-1'>ML Intern</a>",
                "browser",
            )
        if "welcometothejungle.com" in url:
            return RawResponse(
                url,
                200,
                {},
                "<a href='/en/companies/wttj/jobs/ml-intern'>ML Intern</a>",
                "browser",
            )
        if "startup.jobs" in url:
            return RawResponse(
                url,
                200,
                {},
                "<a href='https://startup.jobs/ai-intern-9999'>AI Intern</a>",
                "browser",
            )
        return RawResponse(url, 404, {}, "", "scrapling")

    fetcher = Fetcher(settings)
    monkeypatch.setattr(fetcher, "_fetch_tier", fake_fetch_tier)

    async def fake_dorks(*args, **kwargs):
        return []

    monkeypatch.setattr("konnekt.sources.search_jobs._fetch_search_board_dorks", fake_dorks)

    assert len(await fetch_indeed_jobs(prof, fetcher=fetcher)) >= 1
    gd_jobs = await fetch_glassdoor_jobs(prof, fetcher=fetcher)
    assert len(gd_jobs) == 1 and "/job-listing/" in gd_jobs[0].url
    assert len(await fetch_linkedin_jobs(prof, fetcher=fetcher)) >= 1
    assert len(await fetch_naukri_jobs(prof, fetcher=fetcher)) >= 1
    assert len(await fetch_hirist_jobs(prof, fetcher=fetcher)) >= 1
    assert len(await fetch_foundit_jobs(prof, fetcher=fetcher)) >= 1
    assert len(await fetch_cutshort_jobs(prof, fetcher=fetcher)) >= 1
    assert len(await fetch_wtj_jobs(prof, fetcher=fetcher)) >= 1
    assert len(await fetch_startup_jobs(prof, fetcher=fetcher)) >= 1
    assert any("welcometothejungle.com" in u for u in seen_urls)


@pytest.mark.asyncio
async def test_all_search_engines_ats_and_probe_sources_cli(tmp_path: Path, monkeypatch) -> None:
    """Verify every board adapter in _board_dispatch, all open-web search providers, and CLI."""
    from konnekt.db import connect, init_schema
    from konnekt.sources.ats import fetch_jobs as fetch_ats_jobs
    from konnekt.sources.search import (
        BingSearchProvider,
        DuckDuckGoProvider,
        GoogleBrowserSearchProvider,
        build_search_provider,
    )
    from konnekt.web.fetcher import Fetcher

    dispatch = cli._board_dispatch()
    expected_boards = {
        "wellfound", "instahyre", "remotive", "remoteok", "himalayas",
        "unstop", "weworkremotely", "hirist", "cutshort", "foundit",
        "hn", "yc", "wtj", "naukri", "startup.jobs", "serp-jobs",
        "linkedin", "indeed", "glassdoor",
    }
    assert expected_boards.issubset(set(dispatch.keys()))

    db = tmp_path / "all_sources.db"
    conn = connect(db)
    init_schema(conn)
    conn.close()
    policy = tmp_path / "policy.toml"
    policy.write_text(
        '["default"]\nenabled = true\nmin_delay_s = 0\nmax_delay_s = 0\n'
        "daily_cap = 100\nmax_tier = 3\nallow_browser = true\nobey_robots = false\n",
        encoding="utf-8",
    )
    settings = Settings(
        _env_file=None,
        db_path=db,
        cache_dir=tmp_path / "cache",
        domain_policy_path=policy,
        denylist_hosts_path=tmp_path / "deny.txt",
        proxy_file=None,
        browser_enabled=True,
        rolling_budget=True,
    )
    fetcher = Fetcher(settings)

    async def fake_search_tier(tier, url, _rule, *, force_httpx=False, proxy=None):
        if "duckduckgo.com" in url:
            return RawResponse(
                url,
                200,
                {},
                "<table><tr><td><a class='result-link' href='https://sarvam.ai/team'>"
                "Sarvam Team</a></td></tr><tr><td class='result-snippet'>"
                "AI Bengaluru</td></tr></table>",
                "curl_cffi",
            )
        if "bing.com" in url:
            u = "a1" + base64.urlsafe_b64encode(b"https://commenda.io/about").decode().rstrip("=")
            return RawResponse(
                url,
                200,
                {},
                f"<li class='b_algo'><h2><a href='https://www.bing.com/ck/a?!&&u={u}'>"
                "Commenda About</a></h2><div class='b_caption'><p>Bengaluru</p></div></li>",
                "curl_cffi",
            )
        if "google.com" in url and tier == 3:
            return RawResponse(
                url,
                200,
                {},
                "<div><a href='https://krutrim.com/careers'><h3>Krutrim Careers</h3></a></div>",
                "browser",
            )
        if "boards-api.greenhouse.io" in url:
            return RawResponse(
                url,
                200,
                {},
                '{"jobs":[{"title":"ML Intern","absolute_url":"https://gh.io/1","location":{"name":"Bengaluru"}}]}',
                "curl_cffi",
            )
        return RawResponse(url, 404, {}, "", "curl_cffi")

    monkeypatch.setattr(fetcher, "_fetch_tier", fake_search_tier)

    ddg_hits = await DuckDuckGoProvider(fetcher=fetcher).search("sarvam team")
    bing_hits = await BingSearchProvider(fetcher=fetcher).search("commenda about")
    google_hits = await GoogleBrowserSearchProvider(fetcher=fetcher).search("krutrim careers")
    gh_jobs = await fetch_ats_jobs(
        "greenhouse", "sarvam", "Sarvam AI", "sarvam.ai", fetcher=fetcher
    )
    assert ddg_hits[0].url == "https://sarvam.ai/team"
    assert bing_hits[0].url == "https://commenda.io/about"
    assert google_hits[0].url == "https://krutrim.com/careers"
    assert len(gh_jobs) == 1 and gh_jobs[0].source == "greenhouse"

    _, comp = build_search_provider(settings, fetcher=fetcher)
    names = [n for n, _ in comp.providers]
    assert {"ddg", "bing", "ddg-browser", "google-browser"}.issubset(set(names))


def test_probe_sources_cli_dry_run() -> None:
    res = CliRunner().invoke(cli.app, ["probe-sources", "--only", "all", "--dry-run", "--quiet"])
    assert res.exit_code == 0
    assert "wellfound" in res.output
    assert "glassdoor" in res.output
    assert "search:bing" in res.output


@pytest.mark.asyncio
async def test_chrome_profile_clone_switch_and_cli_flags(tmp_path: Path) -> None:
    from konnekt.web.tiers import browser as browser_mod

    src = tmp_path / "ChromeUserData"
    prof = src / "Profile 1"
    (prof / "Cache").mkdir(parents=True)
    (prof / "Cache" / "blob.bin").write_bytes(b"123")
    (prof / "Preferences").write_text('{"profile":"alt"}', encoding="utf-8")
    (src / "Local State").write_text('{"os_crypt":{}}', encoding="utf-8")

    # Lock file prevents importing while Chrome is running.
    lock = src / "SingletonLock"
    lock.write_text("", encoding="utf-8")
    dest = tmp_path / "dest_profile"
    with pytest.raises(ValueError, match="Close Chrome first"):
        browser_mod.clone_chrome_profile(dest, source_user_data_dir=src, profile_name="Profile 1")
    lock.unlink()

    out = browser_mod.clone_chrome_profile(
        dest, source_user_data_dir=src, profile_name="Profile 1"
    )
    assert (out / "Local State").is_file()
    assert (out / "Default" / "Preferences").is_file()
    assert not (out / "Default" / "Cache").exists()

    # Switching browser_profile_dir swaps the active BrowserSession cleanly.
    s1 = Settings(_env_file=None, browser_profile_dir=tmp_path / "p1")
    s2 = Settings(_env_file=None, browser_profile_dir=tmp_path / "p2")
    sess1 = await browser_mod.get_session(s1)
    sess2 = await browser_mod.get_session(s2)
    assert sess1 is not sess2
    await browser_mod.close_session()

    for cmd in ("browser-import-profile", "browser-login", "watch", "test-run", "probe-sources"):
        help_res = CliRunner().invoke(cli.app, [cmd, "--help"])
        assert help_res.exit_code == 0
        if cmd != "browser-import-profile":
            assert "--browser-profile" in help_res.output


@pytest.mark.asyncio
async def test_browser_profile_90pct_logged_out_switch_and_auto_logout(
    tmp_path: Path, monkeypatch
) -> None:
    from konnekt import clock
    from konnekt.db import connect, init_schema
    from konnekt.web.fetcher import Fetcher
    from konnekt.web.policy import DomainRule
    from konnekt.web.tiers import browser as browser_mod

    db = tmp_path / "switch.db"
    conn = connect(db)
    init_schema(conn)
    conn.close()
    policy = tmp_path / "policy.toml"
    policy.write_text(
        '["default"]\nenabled = true\nmin_delay_s = 0\nmax_delay_s = 0\n'
        "daily_cap = 10\nmax_tier = 3\nallow_browser = true\nobey_robots = false\n",
        encoding="utf-8",
    )
    settings = Settings(
        _env_file=None,
        db_path=db,
        cache_dir=tmp_path / "cache",
        domain_policy_path=policy,
        denylist_hosts_path=tmp_path / "deny.txt",
        proxy_file=None,
        browser_enabled=True,
        browser_profile_dir=tmp_path / "signed_in_prof",
        auto_browser_profile_switch=True,
        browser_logged_out_threshold_pct=0.90,
    )
    fetcher = Fetcher(settings)
    rule = DomainRule(daily_cap=10, max_tier=3, allow_browser=True)
    seen_modes: list[str] = []

    async def fake_browser_fetch(url, *, settings, rule, profile_mode="signed_in"):
        seen_modes.append(profile_mode)
        return RawResponse(url, 200, {}, "<html><body>ok</body></html>", "browser")

    monkeypatch.setattr(browser_mod, "fetch", fake_browser_fetch)

    # 1. Under 90% (count=0..8) uses logged_out profile.
    await fetcher._fetch_tier(3, "https://example.test/1", rule)
    assert seen_modes[-1] == "logged_out"

    # 2. At 90% (count=9 of 10) switches IN to signed_in Chrome profile.
    conn = connect(db)
    conn.execute(
        "INSERT INTO domain_state(host, day, count_today, last_request_at) VALUES (?, ?, ?, ?)",
        ("example.test", clock.utcnow_iso()[:10], 9, clock.utcnow_iso()),
    )
    conn.commit()
    conn.close()
    await fetcher._fetch_tier(3, "https://example.test/2", rule)
    assert seen_modes[-1] == "signed_in"

    # 3. At/above limit (count=10 of 10) auto-switches OUT back to logged_out.
    conn = connect(db)
    conn.execute("UPDATE domain_state SET count_today=10 WHERE host='example.test'")
    conn.commit()
    conn.close()
    await fetcher._fetch_tier(3, "https://example.test/3", rule)
    assert seen_modes[-1] == "logged_out"

    # 4. get_session resolves separate dirs for logged_out vs signed_in.
    lo_sess = await browser_mod.get_session(settings, profile_mode="logged_out")
    assert lo_sess._profile_dir() == tmp_path / "cache" / "browser-logged-out"
    si_sess = await browser_mod.get_session(settings, profile_mode="signed_in")
    assert si_sess._profile_dir() == tmp_path / "signed_in_prof"
    await browser_mod.close_session()
