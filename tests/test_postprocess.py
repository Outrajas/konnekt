from __future__ import annotations

from pathlib import Path

import pytest

from konnekt import clock
from konnekt.config import Settings
from konnekt.db import connect, init_schema
from konnekt.site_ledger import (
    ensure_schema as ensure_site_intel_schema,
)
from konnekt.site_ledger import (
    lookup_site_intel,
    record_site_intel,
)
from konnekt.stages.postprocess import (
    backfill_domain_patterns,
    clean_site_intelligence_ledger,
    run_postprocess,
)


def _make_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "postprocess.db"
    conn = connect(db_path)
    init_schema(conn)
    ensure_site_intel_schema(conn)
    conn.close()
    return db_path


def test_site_ledger_ignores_non_company_and_search_noise(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    assert (
        record_site_intel(db_path, domain_or_url="en.wikipedia.org", people_path="/about") is None
    )
    assert record_site_intel(db_path, domain_or_url="wellfound.com", job_path="/jobs/1") is None

    res = record_site_intel(
        db_path,
        domain_or_url="https://acme.ai",
        people_path="/team",
        link_hints=[
            "https://www.bing.com/ck/a?u=foo",
            "https://acme.ai/leadership",
            "https://x.com/acme",
        ],
    )
    assert res is not None
    assert res.link_hints == ["https://acme.ai/leadership"]


def test_clean_ledger_and_backfill_domain_patterns(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    conn = connect(db_path)
    now = clock.utcnow_iso()

    # Seed polluted site_intelligence rows directly
    conn.execute(
        """
        INSERT INTO site_intelligence(
            domain, js_architecture, preferred_tier, people_paths_json, job_paths_json,
            hint_selectors_json, link_hints_json, email_pattern, notes, visits,
            fast_path_hits, tokens_saved, updated_at
        ) VALUES
        ('en.wikipedia.org', 'static-ssr', 1, '["/about"]', '[]', '[]', '[]', '', '',
         10, 0, 0, ?),
        ('emptyco.ai', 'static-ssr', 1, '["/about"]', '[]', '[]',
         '["https://www.bing.com/ck/a?x=1", "https://emptyco.ai/team"]', '', '', 3, 0, 0, ?),
        ('goodco.in', 'nextjs-ssr', 1, '["/team"]', '[]', '[]', '[]', '', '', 4, 0, 0, ?)
        """,
        (now, now, now),
    )

    conn.execute(
        "INSERT INTO company(id, name, domain, source, created_at) "
        "VALUES (1, 'GoodCo', 'goodco.in', 'test', ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO company(id, name, domain, source, created_at) "
        "VALUES (2, 'EmptyCo', 'emptyco.ai', 'test', ?)",
        (now,),
    )
    conn.execute(
        """
        INSERT INTO person(
            id, company_id, first_name, last_name, title, status, created_at, updated_at
        )
        VALUES
        (1, 1, 'Asha', 'Rao', 'CTO', 'new', ?, ?),
        (2, 1, 'Careers', 'Team', 'Team', 'new', ?, ?)
        """,
        (now, now, now, now),
    )
    conn.execute(
        """
        INSERT INTO email_candidate(
            person_id, email, source, evidence_tier, found_on_web, confidence, created_at
        ) VALUES
        (1, 'asha.rao@goodco.in', 'web', 'A', 1, 0.9, ?),
        (2, 'careers@goodco.in', 'web', 'A', 1, 0.9, ?)
        """,
        (now, now),
    )
    conn.commit()
    conn.close()

    hygiene = clean_site_intelligence_ledger(db_path, prune_non_company=True)
    assert hygiene["removed_domains"] == 1
    assert hygiene["cleaned_hints_rows"] == 1
    assert hygiene["cleared_empty_people_paths"] == 1

    assert lookup_site_intel(db_path, "en.wikipedia.org") is None
    empty_intel = lookup_site_intel(db_path, "emptyco.ai")
    assert empty_intel is not None
    assert empty_intel.people_paths == []
    assert empty_intel.link_hints == ["https://emptyco.ai/team"]

    pat_stats = backfill_domain_patterns(db_path)
    assert pat_stats["samples_recorded"] == 1
    assert pat_stats["ledger_synced"] == 1
    assert pat_stats["total_domain_patterns"] == 1

    good_intel = lookup_site_intel(db_path, "goodco.in")
    assert good_intel is not None
    assert good_intel.email_pattern == "first.last"


@pytest.mark.asyncio
async def test_run_postprocess_writes_report_without_llm(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    out_dir = tmp_path / "output"
    s = Settings(_env_file=None, db_path=db_path, output_dir=out_dir)
    res = await run_postprocess(s, use_llm=False, since_day="2026-12-16")
    assert res.llm_used is False
    assert res.report_path.exists()
    content = res.report_path.read_text(encoding="utf-8")
    assert "Konnekt Post-Processing & Ledger Analysis" in content
    assert "Ledger Hygiene & Pattern Backfill" in content


def test_spanning_source_ledger_and_research_dork_wiring(tmp_path: Path) -> None:
    from konnekt.site_ledger import get_spanning_dork_hosts
    from konnekt.stages.postprocess import build_spanning_source_ledger
    from konnekt.stages.research import _queries

    db_path = _make_db(tmp_path)
    conn = connect(db_path)
    now = clock.utcnow_iso()
    conn.execute(
        """
        INSERT INTO page(
            id, url, url_hash, host, tier, status_code, blocked, fetched_at, expires_at
        )
        VALUES
        (1, 'https://rocketreach.co/acme', 'h1', 'rocketreach.co', 1, 200, 0, ?, ?),
        (2, 'https://www.bing.com/search?q=x', 'h2', 'www.bing.com', 1, 200, 0, ?, ?)
        """,
        (now, now, now, now),
    )
    conn.execute(
        """
        INSERT INTO evidence(page_id, kind, value, professional, created_at)
        VALUES (1, 'email', 'alice@acme.com', 1, ?)
        """,
        (now,),
    )
    conn.commit()
    conn.close()

    stats = build_spanning_source_ledger(db_path)
    assert stats["sources_recorded"] == 2
    hosts = get_spanning_dork_hosts(db_path, limit=5)
    assert "rocketreach.co" in hosts
    assert "bing.com" not in hosts

    qs = _queries("Acme", "AI Intern", "acme.com", spanning_hosts=hosts)
    assert any("site:rocketreach.co" in q for q in qs)


def test_deep_url_checkpoint_and_company_filters(tmp_path: Path) -> None:
    from konnekt.stages.domains_resolve import slug_candidates
    from konnekt.stages.perpetual import _is_garbage_company_name
    from konnekt.stages.postprocess import (
        _load_deep_pages,
        _load_deep_seen_urls,
        _record_deep_seen_url,
    )

    assert _is_garbage_company_name("Work from home") is True
    assert _is_garbage_company_name("Hyderabad,Bengaluru") is True
    assert _is_garbage_company_name("LLM & GenAI") is True
    assert _is_garbage_company_name("Think41") is False

    cands = slug_candidates("Fireworks AI")
    assert cands.index("fireworks.ai") < cands.index("fireworks.com")

    db_path = _make_db(tmp_path)
    out_dir = tmp_path / "out"
    html_a = tmp_path / "a.html"
    html_b = tmp_path / "b.html"
    html_a.write_text("<html><body><p>" + "alpha " * 30 + "</p></body></html>", encoding="utf-8")
    html_b.write_text("<html><body><p>" + "beta " * 30 + "</p></body></html>", encoding="utf-8")

    conn = connect(db_path)
    now = clock.utcnow_iso()
    conn.execute(
        """
        INSERT INTO page(
            id, url, url_hash, host, tier, status_code, blocked, fetched_at, expires_at, body_path
        ) VALUES
        (1, 'https://alpha.ai/team', 'ha', 'alpha.ai', 1, 200, 0, ?, ?, ?),
        (2, 'https://beta.ai/team', 'hb', 'beta.ai', 1, 200, 0, ?, ?, ?),
        (3, 'https://beta.ai/robots.txt', 'hr', 'beta.ai', 1, 200, 0, ?, ?, ?)
        """,
        (now, now, str(html_a), now, now, str(html_b), now, now, str(html_b)),
    )
    conn.commit()
    conn.close()

    _record_deep_seen_url(out_dir, "https://alpha.ai/team")
    seen = _load_deep_seen_urls(out_dir)
    assert "https://alpha.ai/team" in seen
    pages = _load_deep_pages(db_path, limit=0, seen_urls=seen)
    assert [u for _, u, _ in pages] == ["https://beta.ai/team"]
    assert _is_garbage_company_name("hussh (HushOne, Inc.)") is False
    assert _is_garbage_company_name("Chariot (Chariot AI Lab, chariot.in)") is False


@pytest.mark.asyncio
async def test_run_deep_page_pass_chunked_batch(tmp_path: Path, monkeypatch) -> None:
    from konnekt.stages.postprocess import (
        DeepChunkFindings,
        DeepChunkItem,
        _load_deep_seen_urls,
        run_deep_page_pass,
    )

    db_path = _make_db(tmp_path)
    out_dir = tmp_path / "out"
    html_a = tmp_path / "c1.html"
    html_b = tmp_path / "c2.html"
    html_a.write_text(
        "<html><body><p>Asha Rao is CTO at Alpha AI and can be reached at "
        + "asha@gmail.com " * 15
        + "</p></body></html>",
        encoding="utf-8",
    )
    html_b.write_text(
        "<html><body><p>Bob Singh is Founder at Beta AI "
        + "engineering " * 20
        + "</p></body></html>",
        encoding="utf-8",
    )
    conn = connect(db_path)
    now = clock.utcnow_iso()
    conn.execute(
        """
        INSERT INTO page(
            id, url, url_hash, host, tier, status_code, blocked, fetched_at, expires_at, body_path
        ) VALUES
        (1, 'https://alpha.ai/team', 'hc1', 'alpha.ai', 1, 200, 0, ?, ?, ?),
        (2, 'https://beta.ai/team', 'hc2', 'beta.ai', 1, 200, 0, ?, ?, ?)
        """,
        (now, now, str(html_a), now, now, str(html_b)),
    )
    conn.commit()
    conn.close()

    calls: list[str] = []

    async def fake_chat_json(self, system, user, schema, **kwargs):
        calls.append(schema.__name__)
        return DeepChunkFindings(
            items=[
                DeepChunkItem(idx=1, people=["Bob Singh - Founder"], emails=[], notes="Hiring AI"),
                DeepChunkItem(
                    idx=2, people=["Asha Rao - CTO"], emails=["asha@gmail.com"], notes="Active"
                ),
            ]
        )

    from konnekt.llm.client import LLMClient

    monkeypatch.setattr(LLMClient, "chat_json", fake_chat_json)
    s = Settings(_env_file=None, db_path=db_path, output_dir=out_dir)
    res = await run_deep_page_pass(s, chunk_size=4)
    assert calls == ["DeepChunkFindings"]
    assert res["processed"] == 2
    assert res["with_findings"] == 2
    seen = _load_deep_seen_urls(out_dir)
    assert "https://alpha.ai/team" in seen and "https://beta.ai/team" in seen


def test_deep_walk_skips_companies_with_gt2_verified_personal_emails(tmp_path: Path) -> None:
    from konnekt.stages.perpetual import _pick_all_companies_for_deep_walk

    db_path = _make_db(tmp_path)
    conn = connect(db_path)
    now = clock.utcnow_iso()
    conn.execute(
        "INSERT INTO company(id, name, domain, source, created_at) VALUES "
        "(1, 'AlreadyRich', 'rich.ai', 'test', ?), "
        "(2, 'NeedsMore', 'needs.ai', 'test', ?)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO person(id, company_id, first_name, last_name, title, status, "
        "created_at, updated_at) VALUES "
        "(1, 1, 'A', 'One', 'CTO', 'new', ?, ?), "
        "(2, 2, 'B', 'Two', 'CTO', 'new', ?, ?)",
        (now, now, now, now),
    )
    conn.execute(
        "INSERT INTO email_candidate(person_id, email, source, evidence_tier, found_on_web, "
        "verification_verdict, confidence, created_at) VALUES "
        "(1, 'a1@gmail.com', 'web', 'B', 1, 'send', 0.9, ?), "
        "(1, 'a2@gmail.com', 'web', 'B', 1, 'send', 0.9, ?), "
        "(1, 'a3@proton.me', 'web', 'B', 1, 'send', 0.9, ?), "
        "(2, 'b1@gmail.com', 'web', 'B', 1, 'send', 0.9, ?)",
        (now, now, now, now),
    )
    conn.commit()
    conn.close()

    s = Settings(_env_file=None, db_path=db_path, output_dir=tmp_path / "out")
    picked = _pick_all_companies_for_deep_walk(s)
    assert [dom for _, _, dom, _ in picked] == ["needs.ai"]


@pytest.mark.asyncio
async def test_passive_verify_and_deep_promotion_and_zero_yield_skip(tmp_path: Path) -> None:
    import json

    import httpx

    from konnekt.stages.postprocess import _load_deep_candidates, promote_deep_findings_to_db
    from konnekt.tools.passive_verify import passive_verify_email

    # 1. Passive verifier: MX + Gravatar hit, and no_mx path
    async def mock_mx_ok(_d: str) -> list[str]:
        return ["aspmx.l.google.com"]

    async def mock_mx_empty(_d: str) -> list[str]:
        return []

    def handler(req: httpx.Request) -> httpx.Response:
        if "gravatar.com" in str(req.url):
            return httpx.Response(200)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        ok = await passive_verify_email("asha@acme.ai", mx_resolver=mock_mx_ok, http_client=hc)
        assert ok.verdict == "verified_passive" and ok.gravatar_hit is True
        no_mx = await passive_verify_email(
            "asha@dead.invalid", mx_resolver=mock_mx_empty, http_client=hc
        )
        assert no_mx.verdict == "no_mx"

    # 2. Promote clean deep JSONL leads into SQLite, ignore noreply/placeholders
    db_path = _make_db(tmp_path)
    conn = connect(db_path)
    now = clock.utcnow_iso()
    conn.execute(
        "INSERT INTO company(id, name, domain, source, created_at) "
        "VALUES (1, 'Snapmint', 'snapmint.com', 'test', ?)",
        (now,),
    )
    html_ok = tmp_path / "s.html"
    html_ok.write_text("<html><body><p>ok</p></body></html>", encoding="utf-8")
    conn.execute(
        "INSERT INTO page(id,url,url_hash,host,tier,status_code,blocked,"
        "fetched_at,expires_at,body_path) VALUES "
        "(1,'http://127.0.0.1:8888/search?q=x','hs1','127.0.0.1',1,200,0,?,?,?), "
        "(2,'https://www.instahyre.com/jobs','hs2','www.instahyre.com',1,200,0,?,?,?)",
        (now, now, str(html_ok), now, now, str(html_ok)),
    )
    conn.commit()
    conn.close()

    jsonl = tmp_path / "findings.jsonl"
    jsonl.write_text(
        json.dumps(
            {
                "host": "127.0.0.1",
                "url": "http://127.0.0.1:8888/search?q=snapmint",
                "people": ["Ajit Kumar - Co-Founder"],
                "emails": ["ajit@snapmint.com", "123@users.noreply.github.com", "you@example.com"],
                "notes": "Snapmint leadership",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    stats = promote_deep_findings_to_db(db_path, jsonl)
    assert stats == {"people_added": 1, "emails_added": 1}

    # 3. Zero-yield shell instahyre.com skipped, while 127.0.0.1 SearXNG and job boards kept
    conn = connect(db_path)
    conn.execute(
        "INSERT INTO page(id,url,url_hash,host,tier,status_code,blocked,"
        "fetched_at,expires_at,body_path) VALUES "
        "(3,'https://www.glassdoor.co.in/Job/ai','hg','www.glassdoor.co.in',1,200,0,?,?,?), "
        "(4,'https://www.naukri.com/ai-jobs','hn','www.naukri.com',1,200,0,?,?,?), "
        "(5,'https://in.indeed.com/jobs?q=ai','hi','in.indeed.com',1,200,0,?,?,?)",
        (now, now, str(html_ok), now, now, str(html_ok), now, now, str(html_ok)),
    )
    conn.commit()
    conn.close()
    cands = _load_deep_candidates(db_path, limit=0)
    urls = [u for _, u, _ in cands]
    assert "http://127.0.0.1:8888/search?q=x" in urls
    assert "https://www.glassdoor.co.in/Job/ai" in urls
    assert "https://www.naukri.com/ai-jobs" in urls
    assert "https://in.indeed.com/jobs?q=ai" in urls
    assert "https://www.instahyre.com/jobs" not in urls

    from konnekt.stages.postprocess import write_knowledge_base_report

    kb_out = tmp_path / "kb.md"
    assert write_knowledge_base_report(jsonl, kb_out) == 1
    assert "Snapmint leadership" in kb_out.read_text(encoding="utf-8")


def test_kaggle_export_and_import_roundtrip(tmp_path: Path) -> None:
    from konnekt.stages.postprocess import export_kaggle_corpus, import_kaggle_findings

    db_path = _make_db(tmp_path)
    out_dir = tmp_path / "out"
    html_file = tmp_path / "nimbus.html"
    html_file.write_text(
        "<html><body><p>Priya Nair is Talent Lead at Nimbus AI. "
        + "recruiting " * 20
        + "</p></body></html>",
        encoding="utf-8",
    )
    conn = connect(db_path)
    now = clock.utcnow_iso()
    conn.execute(
        "INSERT INTO company(id, name, domain, source, created_at) "
        "VALUES (1, 'Nimbus AI', 'nimbusai.in', 'csv', ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO page(id, url, url_hash, host, tier, status_code, blocked, "
        "fetched_at, expires_at, body_path) VALUES "
        "(1, 'https://nimbusai.in/team', 'h1', 'nimbusai.in', 1, 200, 0, ?, ?, ?)",
        (now, now, str(html_file)),
    )
    conn.commit()
    conn.close()

    s = Settings(_env_file=None, db_path=db_path, output_dir=out_dir, input_dir=tmp_path / "in")
    exp = export_kaggle_corpus(s, bundle_dir=tmp_path / "bundle")
    assert exp["pages"] == 1
    assert Path(exp["zip_path"]).exists()

    import json
    import zipfile

    kaggle_zip = tmp_path / "qwythos_intel_output.zip"
    with zipfile.ZipFile(kaggle_zip, "w") as zf:
        zf.writestr(
            "postprocess_deep_findings.jsonl",
            json.dumps(
                {
                    "host": "nimbusai.in",
                    "url": "https://nimbusai.in/team",
                    "people": ["Priya Nair - Talent Lead"],
                    "emails": ["priya.nair@nimbusai.in"],
                    "processed_summary": "Nimbus AI builds enterprise agents.",
                    "notes": "Hiring AI interns",
                }
            )
            + "\n",
        )
        zf.writestr("postprocess_deep_seen.txt", "https://nimbusai.in/team\n")

    imp = import_kaggle_findings(s, input_path=kaggle_zip)
    assert imp["records_imported"] == 1
    assert imp["people_promoted"] == 1
    assert imp["emails_promoted"] == 1
    assert (out_dir / "postprocess_knowledge_base.md").exists()
