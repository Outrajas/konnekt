"""Hermetic tests for spanning-set upgrades, Bangalore/Jan filtering, and NeoPAT ingestion."""

from __future__ import annotations

from pathlib import Path

import pytest
import respx
from httpx import ConnectError, Response
from pydantic import BaseModel, SecretStr
from typer.testing import CliRunner

from konnekt import cli, telemetry
from konnekt.config import Settings
from konnekt.llm.client import LLMClient
from konnekt.models import Job, OperatorProfile, SearchHit
from konnekt.sources.consolidated import (
    filter_bangalore_january,
    is_bangalore_location,
    load_neopat_jobs,
    load_research_roles,
)
from konnekt.sources.crawl4ai_adapter import html_to_markdown
from konnekt.sources.cutshort import parse_cutshort
from konnekt.sources.foundit import parse_foundit
from konnekt.sources.hirist import parse_hirist
from konnekt.sources.linkedin import search_urls as linkedin_urls
from konnekt.sources.naukri import parse_naukri
from konnekt.sources.search import CompositeSearchProvider, MojeekProvider
from konnekt.sources.startup_jobs import parse_startup_jobs
from konnekt.web.tiers import browser as browser_tier


class _Ping(BaseModel):
    ok: bool


def test_bangalore_and_january_filters() -> None:
    assert is_bangalore_location("Bengaluru, Karnataka")
    assert is_bangalore_location("Bangalore (+1)")
    assert not is_bangalore_location("Gurgaon, Haryana")

    jobs = [
        Job(
            company="A",
            domain="a.in",
            title="ML Intern (Jan-Jun 2027)",
            url="https://a.in/1",
            location="Bengaluru",
            seniority="intern",
            source="test",
        ),
        Job(
            company="B",
            domain="b.in",
            title="AI Engineer Intern",
            url="https://b.in/2",
            location="Gurgaon",
            seniority="intern",
            source="test",
        ),
        Job(
            company="C",
            domain="c.in",
            title="Senior ML Engineer",
            url="https://c.in/3",
            location="Bangalore",
            seniority="senior",
            source="test",
        ),
        Job(
            company="D",
            domain="d.in",
            title="Summer 2027 Intern",
            url="https://d.in/4",
            location="Bangalore",
            seniority="intern",
            source="test",
        ),
    ]
    kept = filter_bangalore_january(jobs, bangalore_only=True, entry_only=True)
    assert [j.company for j in kept] == ["A"]


def test_neopat_and_research_roles_load_bangalore(tmp_path: Path) -> None:
    neopat_csv = tmp_path / "neopat.csv"
    neopat_csv.write_text(
        '"Scope","Company","Drive","Status","Type","Profiles",'
        '"Location","Offer","Stipend","ApplyBefore","Description"\n'
        '"Ongoing","Saviynt","Saviynt_2027","Opted-In","Internship",'
        '"Associate Engineer","Bangalore","₹21L","₹50K","","6-month Jan-Jun 2027"\n'
        '"Ongoing","Other","Other_2027","Opted-In","Internship",'
        '"SDE Intern","Gurgaon","₹18L","₹35K","",""\n'
        '"Not Eligible","IneligibleCo","In_2027","Not Eligible","Internship",'
        '"Analyst","Bangalore","₹13L","₹15K","",""\n',
        encoding="utf-8",
    )
    profile = OperatorProfile(skills=["python", "sql"], target_titles=["associate engineer"])
    loaded = load_neopat_jobs(neopat_csv, bangalore_only=True, profile=profile)
    assert len(loaded) == 1
    assert loaded[0].company == "Saviynt"

    roles_csv = tmp_path / "roles.csv"
    roles_csv.write_text(
        "record_id,date_checked,role,company,role_type,location,work_mode,domain,"
        "job_status,posted_or_deadline,pay_amount,pay_period_or_type,pay_source_type,"
        "pay_source_url,ft_pay_evidence,eligibility_evidence,fit_notes,"
        "company_and_cold_outreach_notes,job_url,qualification_status,"
        "why_not_confirmed,source_urls\n"
        "R-1,2026-11-10,AI Intern,Sarvam AI,Internship,Bengaluru,Onsite,AI,Open,,"
        "₹50K PM,,,,15 LPA,,Python ML,notes,https://sarvam.ai/jobs/1,Confirmed,,\n"
        "R-2,2026-11-10,AI Intern,DelhiCo,Internship,Delhi,Onsite,AI,Open,,"
        "₹50K PM,,,,15 LPA,,Python ML,notes,https://delhico.in/1,Confirmed,,\n",
        encoding="utf-8",
    )
    roles = load_research_roles(roles_csv, bangalore_only=True, profile=profile)
    assert len(roles) == 1
    assert roles[0].domain == "sarvam.ai"


def test_html_fallbacks_and_bangalore_search_urls() -> None:
    jsonld_html = """
    <script type="application/ld+json">
    {"@type":"JobPosting","title":"AI Intern","hiringOrganization":{"name":"Acme"},
     "url":"https://example.in/job/123","jobLocation":{"address":{"addressLocality":"Bengaluru"}}}
    </script>
    """
    assert parse_cutshort(jsonld_html)[0].source == "cutshort"
    assert parse_foundit(jsonld_html)[0].source == "foundit"
    assert parse_hirist(jsonld_html)[0].source == "hirist"
    assert parse_naukri(jsonld_html)[0].source == "naukri"
    assert parse_startup_jobs(jsonld_html)[0].source == "startup.jobs"

    profile = OperatorProfile(
        target_titles=["ai intern"],
        location_preferences=["Bangalore"],
    )
    urls = linkedin_urls(profile)
    assert "Bengaluru" in urls[0]


@pytest.mark.asyncio
async def test_composite_search_waterfall_falls_back_on_error() -> None:
    class FailingProvider:
        async def search(self, query: str) -> list[SearchHit]:
            raise RuntimeError("ddg blocked")

    class FakeFetcher:
        async def fetch(self, url: str, **kwargs):
            class Resp:
                html = (
                    '<ul class="results-standard"><li>'
                    '<a class="title" href="https://acme.in/team">'
                    'Jane Doe - Talent Lead at Acme</a>'
                    '<p class="s">Based in Bengaluru</p></li></ul>'
                )

            return Resp()

    waterfall = CompositeSearchProvider(
        [("ddg", FailingProvider()), ("mojeek", MojeekProvider(fetcher=FakeFetcher()))]
    )
    hits = await waterfall.search("Acme recruiter")
    assert len(hits) == 1
    assert "Jane Doe" in hits[0].title


@pytest.mark.asyncio
async def test_tiered_local_llm_falls_back_to_cloud_on_connect_error(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        db_path=tmp_path / "llm.db",
        llm_local_base_url="http://127.0.0.1:11434/v1",
        llm_fast_model="qwen3.5:2b",
        llm_reasoning_model="qwen3.5:4b",
        llm_base_url="https://cloud.example/v1",
        llm_api_key=SecretStr("cloud-key"),
        llm_model="openai/gpt-oss-20b",
        llm_remote_enabled=True,
        llm_requests_per_minute=100,
    )
    client = LLMClient(settings)
    with respx.mock(assert_all_called=True) as mock:
        cloud = mock.post("https://cloud.example/v1/chat/completions").mock(
            side_effect=ConnectError("refused")
        )
        local = mock.post("http://127.0.0.1:11434/api/chat").mock(
            return_value=Response(200, json={"message": {"content": '{"ok": true}'}})
        )
        res = await client.chat_json("sys", "usr", _Ping, role="fast")
    assert res.ok is True
    assert cloud.called
    assert local.call_count == 1


def test_compact_headed_browser_and_camoufox_order() -> None:
    assert browser_tier._engine_order("camoufox")[0] == "camoufox"
    args = browser_tier.stealth_args(compact=True, width=960, height=720)
    assert "--window-size=960,720" in args
    assert "--window-position=30,30" in args


def test_telemetry_live_mode_and_markdown_conversion() -> None:
    captured: list[tuple[str, str]] = []

    def listener(tag: str, msg: str, _fields: dict) -> None:
        captured.append((tag, msg))

    telemetry.register_listener(listener)
    try:
        with telemetry.live_mode(True):
            telemetry.emit("FETCH", "ok 200")
    finally:
        telemetry.unregister_listener(listener)
    assert captured == [("FETCH", "ok 200")]

    md = html_to_markdown(
        "<html><body><h1>Team</h1><p>Jane Doe, Engineering Manager</p></body></html>"
    )
    assert "Jane Doe" in md


def test_cli_import_consolidated_and_bangalore_dry_run(tmp_path: Path, monkeypatch) -> None:
    import sqlite3

    from konnekt.profiles import Profile, ensure_schema, upsert_profile

    monkeypatch.setattr(cli.settings, "data_dir", tmp_path)
    db = tmp_path / "cache" / "konnekt.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cli.settings, "db_path", db)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    upsert_profile(
        conn,
        Profile(
            profile_id="ai_ml",
            track="ai_ml",
            skills=["python"],
            target_titles=["associate engineer"],
            localities=["Bangalore"],
        ),
    )
    conn.close()

    neopat = tmp_path / "neopat.csv"
    neopat.write_text(
        '"Scope","Company","Drive","Status","Type","Profiles",'
        '"Location","Offer","Stipend","ApplyBefore","Description"\n'
        '"Ongoing","Saviynt","Saviynt_2027","Opted-In","Internship",'
        '"Associate Engineer","Bangalore","₹21L","₹50K","","6-month Jan-Jun 2027"\n',
        encoding="utf-8",
    )
    res = CliRunner().invoke(
        cli.app,
        [
            "import-consolidated",
            "--profile",
            "ai_ml",
            "--neopat",
            str(neopat),
            "--neopat-only",
            "--bangalore",
            "--dry-run",
        ],
    )
    assert res.exit_code == 0, res.output
    assert "Saviynt" in res.output


def test_local_llm_3model_rotation_and_synthetic_domains(tmp_path: Path) -> None:
    from konnekt.sources.domains import is_synthetic_domain

    assert is_synthetic_domain("saviynt.neopat")
    assert is_synthetic_domain("zepto.consolidated")
    assert is_synthetic_domain("hex.linkedin")
    assert is_synthetic_domain("acme.startupjobs")
    assert not is_synthetic_domain("sarvam.ai")

    settings = Settings(
        _env_file=None,
        db_path=tmp_path / "rot.db",
        llm_local_base_url="http://127.0.0.1:11434/v1",
        llm_fast_model="qwen3.5:2b",
        llm_reasoning_model="qwen3.5:4b",
        llm_draft_model="qwythos-9b",
        llm_rotate=True,
    )
    client = LLMClient(settings)
    seq1 = client._local_model_sequence("fast")
    seq2 = client._local_model_sequence("fast")
    assert seq1[0] != seq2[0]
    assert set(seq1) == {"qwen3.5:2b", "qwen3.5:4b", "qwythos-9b"}
    assert client._local_model_sequence("drafting")[0] in {"qwythos-9b", "qwen3.5:4b"}


@pytest.mark.asyncio
async def test_enrich_job_from_web_and_draft_evidence(tmp_path: Path) -> None:
    from konnekt.db import connect, init_schema
    from konnekt.job_enrich import enrich_job_from_web
    from konnekt.stages.draft_e2e import _build_evidence_facts

    db = tmp_path / "enrich.db"
    conn = connect(db)
    init_schema(conn)
    now = "2026-12-05T00:00:00Z"
    conn.execute(
        "INSERT INTO company(name, domain, source, created_at) VALUES (?, ?, ?, ?)",
        ("ChiefPulse", "chiefpulse.ai", "wellfound", now),
    )
    cid = conn.execute("SELECT MAX(id) FROM company").fetchone()[0]
    conn.execute(
        "INSERT INTO job(company_id, title, url, description, source, first_seen, last_seen) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (cid, "Founding AI Intern", "https://chiefpulse.ai/jobs/1", "Short", "wellfound", now, now),
    )
    jid = conn.execute("SELECT MAX(id) FROM job").fetchone()[0]
    conn.commit()
    conn.close()

    class FakeFetcher:
        settings = Settings(_env_file=None, db_path=db)

        async def fetch(self, url: str, **kwargs):
            class Resp:
                html = (
                    "<html><body><h1>Founding AI Intern</h1>"
                    "<p>Bengaluru onsite 6-month internship starting January 2027. "
                    "Stipend ₹50,000/month with PPO conversion. You will build multi-agent "
                    "RAG workflows and evaluate LLM pipelines using Python, PyTorch, "
                    "FastAPI, Docker, and PostgreSQL.</p></body></html>"
                )

            return Resp()

    settings = Settings(_env_file=None, db_path=db)
    res = await enrich_job_from_web(jid, settings, fetcher=FakeFetcher())
    assert res is not None
    assert "python" in [t.lower() for t in res.tech_stack]

    facts = _build_evidence_facts(
        {"title": "Engineering Manager", "evidence_items": ["professional_intel: Spoke on RAG"]},
        {
            "title": "Founding AI Intern",
            "location": "Bengaluru",
            "description": "Build multi-agent RAG workflows using Python and FastAPI in Bengaluru.",
        },
        {},
    )
    assert any(f.startswith("role_summary:") for f in facts)
    assert any(f.startswith("person_intel_1:") for f in facts)


def test_prepare_existing_cli_dry_run(tmp_path: Path, monkeypatch) -> None:
    from konnekt.db import connect, init_schema

    db = tmp_path / "cache" / "konnekt.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db)
    init_schema(conn)
    conn.close()
    monkeypatch.setattr(cli.settings, "data_dir", tmp_path)
    monkeypatch.setattr(cli.settings, "db_path", db)
    res = CliRunner().invoke(
        cli.app, ["prepare-existing", "--profile", "ai_ml", "--dry-run", "--quiet"]
    )
    assert res.exit_code == 0, res.output
    assert "prepare-existing" in res.output


@pytest.mark.asyncio
async def test_manual_send_requires_explicit_toggle_and_records_outreach(tmp_path: Path) -> None:
    from konnekt.db import connect, init_schema
    from konnekt.stages.draft_e2e import _ensure_draft_table
    from konnekt.stages.send_manual import ManualSendRefused, send_manual_draft

    db = tmp_path / "send.db"
    conn = connect(db)
    init_schema(conn)
    _ensure_draft_table(conn)
    now = "2026-12-05T00:00:00Z"
    conn.execute(
        "INSERT INTO company(name, domain, source, created_at) VALUES (?, ?, ?, ?)",
        ("Acme", "acme.ai", "test", now),
    )
    cid = conn.execute("SELECT MAX(id) FROM company").fetchone()[0]
    conn.execute(
        "INSERT INTO person(company_id, first_name, last_name, title, role_class, "
        "status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (cid, "Jane", "Doe", "Engineering Manager", "other", "new", now, now),
    )
    pid = conn.execute("SELECT MAX(id) FROM person").fetchone()[0]
    conn.execute(
        "INSERT INTO draft(person_id, subject, body, created_at) VALUES (?, ?, ?, ?)",
        (pid, "AI Intern inquiry", "Hello Jane, reaching out about the AI Intern role.", now),
    )
    conn.commit()
    conn.close()

    base_settings = Settings(
        _env_file=None,
        db_path=db,
        operator_name="Operator",
        operator_email="operator@example.invalid",
        smtp_send_user="operator@example.invalid",
        smtp_send_password=SecretStr("app-pass-16-chars"),
        smtp_send_enabled=False,
    )
    with pytest.raises(ManualSendRefused, match="Manual send toggle is off"):
        await send_manual_draft(
            base_settings, person_id=pid, to_email="jane@acme.ai", confirm_send=False
        )
    with pytest.raises(ManualSendRefused, match="disabled by default"):
        await send_manual_draft(
            base_settings, person_id=pid, to_email="jane@acme.ai", confirm_send=True
        )

    sent_msgs: list = []

    async def fake_transport(msg, _cfg) -> None:
        sent_msgs.append(msg)

    enabled_settings = base_settings.model_copy(update={"smtp_send_enabled": True})
    pdf_file = tmp_path / "operator_resume.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n%test\n")
    res = await send_manual_draft(
        enabled_settings,
        person_id=pid,
        to_email="jane@acme.ai",
        confirm_send=True,
        enforce_daily_cap=False,
        attachment_path=pdf_file,
        transport_fn=fake_transport,
    )
    assert res.sent is True
    assert len(sent_msgs) == 1
    assert "operator@example.invalid" in sent_msgs[0]["From"]
    assert sent_msgs[0]["To"] == "jane@acme.ai"
    attachments = list(sent_msgs[0].iter_attachments())
    assert len(attachments) == 1
    assert attachments[0].get_filename() == "operator_resume.pdf"

    # Second send to the same person must be blocked by outreach deduplication
    with pytest.raises(ManualSendRefused, match="already contacted"):
        await send_manual_draft(
            enabled_settings,
            person_id=pid,
            to_email="jane@acme.ai",
            confirm_send=True,
            transport_fn=fake_transport,
        )


@pytest.mark.asyncio
async def test_site_intelligence_ledger_fast_path_skips_llm(tmp_path: Path, monkeypatch) -> None:
    from konnekt.site_ledger import (
        detect_js_architecture,
        list_site_intel,
        record_site_intel,
        retrieve_rag_context,
    )
    from konnekt.sources.people_agent import find_people_agentic

    db = tmp_path / "ledger.db"
    next_html = (
        '<html><body><script id="__NEXT_DATA__">{}</script>'
        '<section class="team-member"><h3>Jane Doe</h3><p>Head of Talent</p>'
        '<a href="mailto:jane@acme.ai">jane@acme.ai</a></section></body></html>'
    )
    assert detect_js_architecture(next_html) == "nextjs-ssr"

    record_site_intel(
        db,
        domain_or_url="https://acme.ai/leadership",
        html=next_html,
        people_path="/leadership",
        tier=1,
    )
    record_site_intel(
        db,
        domain_or_url="https://similar.ai/team",
        html=next_html,
        people_path="/team",
        tier=1,
    )
    rag = retrieve_rag_context(db, "acme.ai")
    assert "nextjs-ssr" in rag
    assert "/leadership" in rag
    assert "similar.ai" in rag

    class FakeFetcher:
        settings = Settings(_env_file=None, db_path=db)

        async def fetch(self, url: str, **kwargs):
            class Resp:
                html = next_html
                tier = 1

            return Resp()

    class ExplodingLLM:
        async def chat_json(self, *args, **kwargs):
            raise AssertionError("Fast-path must skip LLM call when ledger path succeeds")

    res = await find_people_agentic(
        company="Acme",
        start_url="https://acme.ai/about",
        fetcher=FakeFetcher(),
        llm_client=ExplodingLLM(),
        db_path=db,
    )
    assert res.stop_reason == "site_ledger_fast_path"
    assert res.people[0].name == "Jane Doe"
    assert "jane@acme.ai" in res.emails_by_person.get("jane doe", [])

    rows = list_site_intel(db, domain_filter="acme.ai")
    assert rows[0].fast_path_hits == 1
    assert rows[0].tokens_saved == 1500

    monkeypatch.setattr(cli.settings, "db_path", db)
    cli_res = CliRunner().invoke(cli.app, ["site-intel", "--domain", "acme.ai"])
    assert cli_res.exit_code == 0, cli_res.output
    assert "nextjs-ssr" in cli_res.output


@pytest.mark.asyncio
async def test_qwen_think_stripping_and_contingent_escalation() -> None:
    from konnekt.llm.client import _strip_fence
    from konnekt.sources.platforms import discover_platform_contingent

    raw = '<think>\nLet me reason carefully.\n</think>\n```json\n{"ok": true}\n```'
    assert _strip_fence(raw) == '{"ok": true}'

    class NoBrowserFetcher:
        settings = Settings(_env_file=None, browser_enabled=True)

        async def fetch(self, *args, **kwargs):
            raise AssertionError("Rung 2/3 must NOT be called when Rung 1 guest succeeds")

    async def fake_guest(term, location, router):
        return [
            Job(
                company="Sarvam AI",
                domain="sarvam.ai",
                title="AI Intern",
                url="https://in.linkedin.com/jobs/view/1",
                location=location,
                source="linkedin-guest",
            )
        ]

    jobs = await discover_platform_contingent(
        NoBrowserFetcher(),
        board_name="linkedin",
        urls=["https://www.linkedin.com/jobs/search?keywords=ai"],
        parse_fn=lambda html, **kw: [],
        query_terms=["ai intern"],
        location="Bengaluru",
        guest_fn=fake_guest,
    )
    assert len(jobs) == 1
    assert jobs[0].company == "Sarvam AI"


def test_filter_high_value_leads_and_concise_dash_free_drafts() -> None:
    from konnekt.sources.consolidated import is_excluded_low_value_company
    from konnekt.stages.draft_e2e import _SYSTEM_PROMPT, DraftResponse, _with_signature

    assert is_excluded_low_value_company("Accenture Strategy and Consulting", "₹15L")[0] is True
    assert is_excluded_low_value_company("Birlasoft", "₹12-18 LPA")[0] is True
    assert is_excluded_low_value_company(
        "Impact Analytics", "₹13L CTC; internship ₹15K/month"
    )[0] is True
    assert is_excluded_low_value_company(
        "Impact Analytics", "internship ₹25,000/month"
    )[0] is True
    assert is_excluded_low_value_company("Anaxee", "")[0] is True
    assert is_excluded_low_value_company("DP World", "₹12-18 LPA")[0] is False
    assert is_excluded_low_value_company("Primenumbers Technologies", "₹50,000/month")[0] is False

    assert "75-120 words" in _SYSTEM_PROMPT
    assert "NEVER use em dashes or en dashes" in _SYSTEM_PROMPT
    assert "Never claim the candidate already applied through a company portal" in _SYSTEM_PROMPT

    out = _with_signature(
        DraftResponse(
            subject="ML Role — Direct Fit – Jan 2027",
            body="Hi Ayushi — I built hm_ex – available anytime.",
            evidence_used=["open_role"],
        )
    )
    assert "\u2014" not in out.subject and "\u2013" not in out.subject
    assert "\u2014" not in out.body and "\u2013" not in out.body


@pytest.mark.asyncio
async def test_single_check_stepwise_pipeline_with_fakes(tmp_path: Path) -> None:
    from konnekt.site_ledger import lookup_site_intel
    from konnekt.stages.single_check import run_single_check
    from konnekt.tools.smtp_verify import Probe
    from konnekt.web import FetchResult

    db = tmp_path / "single_check.db"
    policy = tmp_path / "domain_policy.toml"
    policy.write_text(
        '["default"]\nenabled = true\nmin_delay_s = 0\nmax_delay_s = 0\n'
        "daily_cap = 30\nmax_tier = 3\nallow_browser = true\n",
        encoding="utf-8",
    )
    settings = Settings(
        _env_file=None,
        db_path=db,
        domain_policy_path=policy,
        browser_enabled=True,
        browser_headed=True,
        request_delay_seconds=0.0,
    )

    class FakeSearch:
        async def search(self, query: str):
            from konnekt.models import SearchHit
            if "github.com" in query:
                return [
                    SearchHit(
                        title="SarvamAI GitHub",
                        url="https://github.com/sarvamai",
                        snippet="Open source models",
                        rank=1,
                        query=query,
                    )
                ]
            return [
                SearchHit(
                    title="About Sarvam AI",
                    url="https://sarvam.ai/about",
                    snippet="Pratyush Kumar, Co-Founder",
                    rank=1,
                    query=query,
                )
            ]

    class FakeBudget:
        async def is_paused(self, _key: str) -> bool:
            return False

    class FakeFetcher:
        budget = FakeBudget()

        async def fetch(self, url: str, **_kwargs):
            if "/about" in url:
                html = (
                    '<html><body><script id="__NEXT_DATA__">{}</script>'
                    '<section class="team-member"><h3>Vivek Raghavan</h3>'
                    "<p>Co-Founder</p>"
                    '<a href="mailto:vivek@sarvam.ai">vivek@sarvam.ai</a>'
                    "</section></body></html>"
                )
            else:
                html = (
                    "<html><body><h1>ML Intern</h1>"
                    "<p>Bengaluru Python PyTorch RAG stipend INR 50000 per month</p>"
                    "</body></html>"
                )
            return FetchResult(
                url=url,
                final_url=url,
                status=200,
                html=html,
                text="",
                tier=3,
                from_cache=False,
                blocked=False,
                fetched_at="2026-12-08T10:00:00+00:00",
            )

    FakeFetcher.settings = settings

    async def fake_boards(_boards: list[str]):
        return [
            Job(
                company="Accenture",
                domain="accenture.com",
                title="Associate",
                url="https://accenture.com/jobs/1",
                location="Bengaluru",
                source="wellfound",
            ),
            Job(
                company="Sarvam AI",
                domain="sarvam.ai",
                title="ML Research Intern",
                url="https://sarvam.ai/careers/ml-intern",
                location="Bengaluru",
                employment_type="Internship",
                description="January 6-month Bengaluru PyTorch RAG intern",
                source="wellfound",
                match_score=0.95,
            ),
        ]

    async def fake_mx(_domain: str) -> list[str]:
        return ["mx.sarvam.ai"]

    async def fake_probe(hosts, address, *_args, **_kwargs):
        if address.startswith("vivek"):
            return Probe(host=hosts[0], port=25, code=250, message="2.1.5 OK")
        return Probe(host=hosts[0], port=25, code=550, message="5.1.1 No such user")

    res = await run_single_check(
        settings,
        fetcher=FakeFetcher(),
        search_provider=FakeSearch(),
        board_discover_fn=fake_boards,
        mx_resolver=fake_mx,
        probe_fn=fake_probe,
    )
    assert res.ok is True
    assert res.company == "Sarvam AI"
    assert res.domain == "sarvam.ai"
    assert len(res.steps) == 6
    assert all(st.status == "PASS" for st in res.steps), res.steps
    assert res.stealth_health.bot_flags == 0
    assert res.stealth_health.rate_limit_blocks == 0
    assert any("github.com/sarvamai" in u for u in res.known_info_urls)
    assert any(p.name == "Vivek Raghavan" for p in res.people_found)
    assert any(e.email == "vivek@sarvam.ai" and e.verdict == "send" for e in res.emails_verified)

    intel = lookup_site_intel(db, "sarvam.ai")
    assert intel is not None
    assert intel.js_architecture == "nextjs-ssr"
    assert intel.email_pattern == "first"
    assert "/about" in intel.people_paths


@pytest.mark.asyncio
async def test_budget_is_paused_and_search_provider_unpacking(tmp_path: Path) -> None:
    from konnekt.db import connect, init_schema
    from konnekt.sources.search import build_search_provider
    from konnekt.web.budget import Budget

    db = tmp_path / "budget.db"
    conn = connect(db)
    init_schema(conn)
    conn.close()

    budget = Budget(str(db))
    assert await budget.is_paused("sarvam.ai") is False
    await budget.pause("sarvam.ai", 2, "429")
    assert await budget.is_paused("sarvam.ai") is True

    settings = Settings(_env_file=None, db_path=db)
    name, provider = build_search_provider(settings)
    assert name == "waterfall"
    assert hasattr(provider, "search")

    help_res = CliRunner().invoke(cli.app, ["test-run", "--help"])
    assert help_res.exit_code == 0
    assert "no send" in help_res.output


@pytest.mark.asyncio
async def test_proxy_rotation_ddg_202_and_new_resume_highlights(
    tmp_path: Path, monkeypatch
) -> None:
    from konnekt.sources.search import CompositeSearchProvider
    from konnekt.stages.draft_e2e import _DEFAULT_RESUME_HIGHLIGHTS
    from konnekt.web.detect import classify_response
    from konnekt.web.fetcher import Fetcher
    from konnekt.web.proxy import refresh_free_proxies
    from konnekt.web.tiers.http import RawResponse

    assert "376.81 to 273.41 mm" in _DEFAULT_RESUME_HIGHLIGHTS
    assert "578 ms median" in _DEFAULT_RESUME_HIGHLIGHTS
    assert classify_response(202, {}, "<html>anomaly.js duckduckgo</html>") == "challenge"

    proxies_file = tmp_path / "proxies.txt"

    async def fake_feed():
        return ["http://1.1.1.1:8080", "http://2.2.2.2:8080"]

    async def fake_probe(url: str, *_args) -> bool:
        return "2.2.2.2" in url

    kept = await refresh_free_proxies(
        proxies_file, feed_fetcher=fake_feed, probe_fn=fake_probe
    )
    assert kept == ["http://2.2.2.2:8080"]
    assert "http://2.2.2.2:8080" in proxies_file.read_text(encoding="utf-8")

    # Verify Fetcher rotates proxy on 403 block instead of immediately pausing domain.
    proxies_file.write_text("http://bad.proxy:8080\nhttp://good.proxy:8080\n", encoding="utf-8")
    policy = tmp_path / "domain_policy.toml"
    policy.write_text(
        '["default"]\nenabled = true\nmin_delay_s = 0\nmax_delay_s = 0\n'
        "daily_cap = 30\nmax_tier = 1\nallow_browser = false\nobey_robots = false\n",
        encoding="utf-8",
    )
    from konnekt.db import connect, init_schema

    rot_db = tmp_path / "rot.db"
    conn = connect(rot_db)
    init_schema(conn)
    conn.close()
    s = Settings(
        _env_file=None,
        db_path=rot_db,
        domain_policy_path=policy,
        proxy_file=proxies_file,
    )
    fetcher = Fetcher(s)
    seen_proxies: list[str] = []

    async def fake_fetch_tier(tier, url, rule, *, force_httpx=False, proxy=None):
        seen_proxies.append(proxy.server if proxy else "direct")
        if proxy and "bad.proxy" in proxy.server:
            return RawResponse(url, 403, {}, "Access Denied", "scrapling")
        return RawResponse(url, 200, {}, "<html><body>OK</body></html>", "scrapling")

    monkeypatch.setattr(fetcher, "_fetch_tier", fake_fetch_tier)
    res = await fetcher.fetch("https://sarvam.ai/careers", use_cache=False)
    assert res.status == 200
    assert seen_proxies == ["http://bad.proxy:8080", "http://good.proxy:8080"]

    # CompositeSearchProvider disables dead searxng after first connection failure.
    calls: dict[str, int] = {"searxng": 0, "backup": 0}

    class DeadSearx:
        async def search(self, _q: str):
            calls["searxng"] += 1
            raise RuntimeError("Could not connect to server")

    class GoodBackup:
        async def search(self, _q: str):
            calls["backup"] += 1
            return []

    comp = CompositeSearchProvider([("searxng", DeadSearx()), ("backup", GoodBackup())])
    await comp.search("q1")
    await comp.search("q2")
    assert calls["searxng"] == 1
    assert calls["backup"] == 2


@pytest.mark.asyncio
async def test_rung2_does_not_lock_tier3_plus_detect_people_and_cli_pauses(
    tmp_path: Path, monkeypatch
) -> None:
    from konnekt.db import connect, init_schema
    from konnekt.sources.indeed import parse_indeed
    from konnekt.sources.people import extract_people
    from konnekt.sources.platforms import discover_platform_contingent, slugify_term
    from konnekt.web.detect import classify_response
    from konnekt.web.errors import Blocked
    from konnekt.web.fetcher import Fetcher
    from konnekt.web.tiers.http import RawResponse

    # 1. Embedded reCAPTCHA script inside a full 200-OK SSR page is NOT a challenge.
    ssr_html = (
        "<html><head><script src='https://www.google.com/recaptcha/api.js'></script></head>"
        "<body><h1>Jobs</h1>" + ("<p>Backend AI ML Intern Bengaluru</p>" * 400) + "</body></html>"
    )
    assert classify_response(200, {}, ssr_html) == "ok"
    assert classify_response(200, {}, "<html><title>Just a moment...</title></html>") == "challenge"
    assert classify_response(403, {}, "<html><body>Verify captcha</body></html>") == "challenge"

    # 2. slugify_term sanitizes slashes cleanly and parse_indeed parses RSS XML.
    assert slugify_term("ai/ml intern") == "ai-ml-intern"
    rss_xml = (
        "<?xml version='1.0' encoding='UTF-8'?><rss version='2.0'><channel>"
        "<item><title>AI Intern - Sarvam AI - Bengaluru</title>"
        "<link>https://in.indeed.com/viewjob?jk=abc12345</link>"
        "<description>Apply for Bengaluru intern</description>"
        "<source>Sarvam AI</source></item></channel></rss>"
    )
    rss_jobs = parse_indeed(rss_xml)
    assert len(rss_jobs) == 1
    assert rss_jobs[0].company == "Sarvam AI"

    # 3. Foreign-company testimonials are rejected, own-company titles kept.
    people_html = """
    <div class="team-card"><h3>Priya Rao</h3><p class="role">VP of Finance, TRX</p></div>
    <div class="team-card"><h3>Asha Nair</h3><p class="role">Head of AI, Commenda</p></div>
    <div class="team-card"><h3>Rohan Iyer</h3><p class="role">Engineering Manager</p></div>
    """
    extracted = extract_people(people_html, "https://commenda.io/about", "Commenda")
    names = [p.name for p in extracted]
    assert "Priya Rao" not in names
    assert names == ["Asha Nair", "Rohan Iyer"]

    # 4. Rung-2 Tier-1 403/challenge MUST NOT pause domain before Rung-3 Tier-3 browser runs.
    db = tmp_path / "escalate.db"
    conn = connect(db)
    init_schema(conn)
    conn.close()
    policy = tmp_path / "domain_policy.toml"
    policy.write_text(
        '["default"]\nenabled = true\nmin_delay_s = 0\nmax_delay_s = 0\n'
        "daily_cap = 30\nmax_tier = 3\nallow_browser = true\nobey_robots = false\n",
        encoding="utf-8",
    )
    settings = Settings(
        _env_file=None,
        db_path=db,
        domain_policy_path=policy,
        browser_enabled=True,
    )
    fetcher = Fetcher(settings)
    tiers_tried: list[int] = []

    async def fake_fetch_tier(tier, url, rule, *, force_httpx=False, proxy=None):
        tiers_tried.append(tier)
        if tier < 3:
            return RawResponse(url, 403, {}, "Access Denied", "scrapling")
        return RawResponse(
            url,
            200,
            {},
            "<html><body><a href='/viewjob?jk=xyz999'>ML Intern at TestCo</a></body></html>",
            "browser",
        )

    monkeypatch.setattr(fetcher, "_fetch_tier", fake_fetch_tier)
    jobs = await discover_platform_contingent(
        fetcher,
        board_name="indeed",
        urls=["https://in.indeed.com/jobs?q=ml"],
        parse_fn=parse_indeed,
        query_terms=["ml"],
        dork_domain="",
        purpose="job",
    )
    assert len(jobs) == 1
    assert 3 in tiers_tried
    assert await fetcher.budget.is_paused("in.indeed.com") is False

    # 5. pause_on_block=False raises Blocked without persisting a pause.
    with pytest.raises(Blocked):
        await fetcher.fetch("https://blocked.example.com/p", max_tier=1, pause_on_block=False)
    assert await fetcher.budget.is_paused("blocked.example.com") is False

    # 6. CLI clear-pauses wipes domain_state pauses cleanly and browser-login --help exists.
    await fetcher.budget.pause("indeed.com", 48, "challenge")
    assert await fetcher.budget.is_paused("indeed.com") is True
    monkeypatch.setattr(cli, "settings", settings)
    cp_res = CliRunner().invoke(cli.app, ["clear-pauses"])
    assert cp_res.exit_code == 0
    assert await fetcher.budget.is_paused("indeed.com") is False

    bl_res = CliRunner().invoke(cli.app, ["browser-login", "--help"])
    assert bl_res.exit_code == 0
    assert "persistent headed browser" in bl_res.output.lower()


@pytest.mark.asyncio
async def test_rolling_budget_bing_google_xhr_and_perpetual_loop(tmp_path: Path) -> None:
    import base64

    from konnekt.db import connect, init_schema
    from konnekt.models import Job, SearchHit
    from konnekt.sources.platforms import parse_platform_page
    from konnekt.sources.search import parse_bing_results, parse_google_results
    from konnekt.stages.perpetual import run_perpetual_loop
    from konnekt.web.budget import Budget
    from konnekt.web.policy import DomainRule

    # 1. Rolling budget never throws BudgetExhausted beyond daily_cap.
    db = tmp_path / "perp.db"
    conn = connect(db)
    init_schema(conn)
    conn.close()
    budget = Budget(str(db))
    rule = DomainRule(min_delay_s=0.0, max_delay_s=0.0, daily_cap=1)
    await budget.acquire("example.com", rule, rolling=True, proxy_count=3)
    await budget.acquire("example.com", rule, rolling=True, proxy_count=3)
    await budget.acquire("example.com", rule, rolling=True, proxy_count=3)

    # 2. Bing ck/a base64 URL unwrapping + Google SERP parsing.
    encoded = "a1" + base64.urlsafe_b64encode(b"https://sarvam.ai/about").decode("ascii").rstrip("=")
    bing_html = (
        f"<ul><li class='b_algo'><h2><a href='https://www.bing.com/ck/a?!&&u={encoded}'>"
        "About Sarvam AI</a></h2><div class='b_caption'><p>Bengaluru AI team</p></div></li></ul>"
    )
    b_hits = parse_bing_results(bing_html)
    assert len(b_hits) == 1
    assert b_hits[0].url == "https://sarvam.ai/about"

    g_html = "<div><a href='https://commenda.io/team'><h3>Commenda Team</h3></a></div>"
    g_hits = parse_google_results(g_html)
    assert len(g_hits) == 1
    assert g_hits[0].url == "https://commenda.io/team"

    # 3. Captured __KONNEKT_XHR__ JSON yields structured Job records automatically.
    xhr_html = (
        "<html><body><script id='__KONNEKT_XHR__' type='application/json'>"
        '[{"url":"https://www.naukri.com/jobapi/v3/search","payload":{"jobDetails":['
        '{"title":"AI ML Intern","companyName":"Sarvam AI",'
        '"jdURL":"https://www.naukri.com/job-listings-123","location":"Bengaluru"}'
        "]}}]</script></body></html>"
    )
    xhr_jobs = parse_platform_page(
        xhr_html,
        source="naukri",
        base_url="https://www.naukri.com",
        anchor_pattern=r"/job-listings-",
    )
    assert len(xhr_jobs) == 1
    assert xhr_jobs[0].company == "Sarvam AI"

    # 4. Perpetual loop discovers qualified jobs & enriches companies in rolling mode.
    class FakeSearch:
        async def search(self, query: str):
            return [SearchHit(title="Sarvam AI Team", url="https://sarvam.ai/about", snippet=query)]

    class FakeResp:
        def __init__(self, url: str, html: str) -> None:
            self.final_url = url
            self.html = html
            self.status = 200
            self.tier = 1
            self.from_cache = False

    class FakeFetcher:
        pool = None

        async def fetch(self, url: str, **_kw):
            return FakeResp(
                url,
                "<html><body><div class='team-card'><h3>Vivek Raghavan</h3>"
                "<p class='role'>Co-founder, Sarvam AI</p></div>"
                "<p>reach vivek@sarvam.ai</p></body></html>",
            )

    async def fake_discover(_boards):
        return [
            Job(
                company="Sarvam AI",
                domain="sarvam.ai",
                title="AI Research Intern",
                url="https://sarvam.ai/jobs/intern",
                location="Bengaluru",
                description="AI ML Intern in Bengaluru",
                source="wellfound",
                seniority="intern",
            )
        ]

    s = Settings(_env_file=None, db_path=db, smtp_send_enabled=False, rolling_budget=True)
    FakeFetcher.settings = s
    stats = await run_perpetual_loop(
        s,
        max_cycles=1,
        item_pause_s=0.0,
        smtp_verify=False,
        refresh_proxies=False,
        fetcher=FakeFetcher(),
        search_provider=FakeSearch(),
        board_discover_fn=fake_discover,
    )
    assert stats.cycles == 1
    assert stats.jobs_discovered == 1
    assert stats.companies_enriched == 1
    assert stats.people_found >= 1
    assert stats.errors == 0

    w_res = CliRunner().invoke(cli.app, ["watch", "--help"])
    assert w_res.exit_code == 0
    assert "perpetuity" in w_res.output.lower()


@pytest.mark.asyncio
async def test_remote_jobs_kept_and_local_llm_uncapped_cached_single_model(tmp_path: Path) -> None:
    import httpx
    import respx
    from pydantic import BaseModel

    from konnekt.db import connect, init_schema
    from konnekt.llm.client import LLMClient
    from konnekt.models import Job

    class Ping(BaseModel):
        ok: bool

    # 1. Remote role without Bengaluru is kept when allow_remote=True.
    remote_job = Job(
        company="RemoteAI",
        domain="remoteai.dev",
        title="AI Engineer Intern",
        url="https://remoteai.dev/jobs/1",
        location="Remote",
        remote=True,
        seniority="intern",
        source="remoteok",
    )
    assert [j.company for j in filter_bangalore_january([remote_job])] == ["RemoteAI"]
    assert filter_bangalore_january([remote_job], allow_remote=False) == []

    # 2. Local LLM bypasses daily_cap, pins to 1 model when llm_rotate=False, and caches replies.
    db = tmp_path / "llm.db"
    conn = connect(db)
    init_schema(conn)
    conn.close()
    s = Settings(
        _env_file=None,
        db_path=db,
        llm_base_url="http://127.0.0.1:11434/v1",
        llm_model="qwen2.5:7b",
        llm_fast_model="llama3.2:3b",
        llm_daily_cap=1,
        llm_rotate=False,
    )
    client = LLMClient(s)
    assert client._local_model_sequence("reasoning") == ["qwen2.5:7b"]
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("http://127.0.0.1:11434/v1/chat/completions").mock(
            return_value=httpx.Response(
                200, json={"choices": [{"message": {"content": '{"ok": true}'}}]}
            )
        )
        r1 = await client.chat_json("sys", "same-prompt", Ping)
        r2 = await client.chat_json("sys", "same-prompt", Ping)
        r3 = await client.chat_json("sys", "second-prompt", Ping)
        assert r1.ok and r2.ok and r3.ok
        assert route.call_count == 2  # r2 served from cache; r3 allowed past daily_cap=1!
