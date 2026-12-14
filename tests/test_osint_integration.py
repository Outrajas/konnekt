"""Integration tests for the OSINT additions.

Verifies that:
1. OSINT is disabled by default (existing pipeline unaffected).
2. All OSINT modules import cleanly.
3. Missing binaries are handled gracefully.
4. Professional-only filtering works (no personal social).
5. CLI verbs are registered.
6. Mocked subprocess paths exercise real code.
7. Tandem operation: enabled OSINT works end-to-end with mocked binaries.
"""

from __future__ import annotations

import importlib
import json
import subprocess

# ---------------------------------------------------------------------------
# 1. Feature flag default
# ---------------------------------------------------------------------------

def test_osint_disabled_by_default(monkeypatch):
    monkeypatch.delenv("KONNEKT_OSINT_ENABLED", raising=False)
    from konnekt.osint._settings import OSINTSettings
    assert OSINTSettings.from_env().enabled is False


def test_osint_enabled_via_env(monkeypatch):
    monkeypatch.setenv("KONNEKT_OSINT_ENABLED", "true")
    from konnekt.osint._settings import OSINTSettings
    assert OSINTSettings.from_env().enabled is True


# ---------------------------------------------------------------------------
# 2. Modules importable (no external deps required at import time)
# ---------------------------------------------------------------------------

def test_osint_modules_importable():
    mod = importlib.import_module("konnekt.osint")
    for attr in ("MaigretClient", "HoleheClient", "HarvesterClient", "OSINTSettings"):
        assert hasattr(mod, attr), f"missing {attr}"


def test_stage_module_importable():
    importlib.import_module("konnekt.stages.osint_enrich")


def test_cli_module_importable():
    importlib.import_module("konnekt.cli_osint")


# ---------------------------------------------------------------------------
# 3. Missing binary graceful handling
# ---------------------------------------------------------------------------

def test_maigret_missing_binary(monkeypatch):
    from konnekt.osint import maigret as _m
    monkeypatch.setattr(_m, "resolve_binary", lambda name: None)
    client = _m.MaigretClient()
    assert client.find_professional_profiles(["testuser"]) == []


def test_holehe_missing_binary(monkeypatch):
    from konnekt.osint import holehe as _h
    monkeypatch.setattr(_h, "resolve_binary", lambda name: None)
    client = _h.HoleheClient()
    assert client.professional_registrations("x@example.com") == {}


def test_harvester_missing_binary(monkeypatch):
    from konnekt.osint import harvester as _hv
    monkeypatch.setattr(_hv, "resolve_binary", lambda name: None)
    client = _hv.HarvesterClient()
    assert client.passive_emails("example.com") == []
    assert client.email_patterns("example.com") == {}


# ---------------------------------------------------------------------------
# 4. Professional-only filtering
# ---------------------------------------------------------------------------

def test_maigret_professional_filter():
    from konnekt.osint.maigret import _is_professional
    assert _is_professional("https://github.com/umeshsachdev")
    assert _is_professional("https://kaggle.com/umesh")
    assert _is_professional("https://stackoverflow.com/users/123")
    assert not _is_professional("https://facebook.com/umesh")
    assert not _is_professional("https://instagram.com/umesh")
    assert not _is_professional("https://tiktok.com/@umesh")
    assert not _is_professional("https://randomblog.example.com/foo")
    assert not _is_professional("")


def test_holehe_professional_filter(monkeypatch):
    from konnekt.osint.holehe import HoleheClient
    client = HoleheClient()
    monkeypatch.setattr(client, "_run", lambda email: [
        "github", "kaggle", "facebook", "spotify", "instagram",
    ])
    regs = client.professional_registrations("x@uniphore.com")
    assert "github" in regs
    assert "kaggle" in regs
    assert "facebook" not in regs
    assert "spotify" not in regs
    assert "instagram" not in regs


# ---------------------------------------------------------------------------
# 5. Mocked subprocess path exercises real code
# ---------------------------------------------------------------------------

def test_maigret_mocked_subprocess(monkeypatch, tmp_path):
    from konnekt.osint import maigret as _m

    monkeypatch.setattr(_m, "resolve_binary", lambda name: "maigret")
    captured = {}

    def fake_run(cmd, **kwargs):
        # Find --folderoutput
        folder = None
        for i, arg in enumerate(cmd):
            if arg == "--folderoutput" and i + 1 < len(cmd):
                folder = cmd[i + 1]
                break
        username = cmd[1]
        captured["username"] = username
        captured["folder"] = folder
        report = {
            "GitHub": {
                "url_user": f"https://github.com/{username}",
                "fullname": "Test User",
                "bio": "Engineer",
            },
            "Facebook": {
                "url_user": f"https://facebook.com/{username}",
                "fullname": "Test User",
                "bio": None,
            },
        }
        from pathlib import Path
        dest = Path(folder) / f"report_{username}_simple.json"
        dest.write_text(json.dumps(report), encoding="utf-8")

        class P:
            returncode = 0
            stdout = ""
            stderr = ""

        return P()

    monkeypatch.setattr(subprocess, "run", fake_run)

    client = _m.MaigretClient()
    results = client.find_professional_profiles(["testuser"])
    platforms = [p.platform for p in results]
    assert "GitHub" in platforms
    assert "Facebook" not in platforms


def test_harvester_patterns(monkeypatch):
    from konnekt.osint.harvester import HarvesterClient
    client = HarvesterClient()
    monkeypatch.setattr(client, "_run", lambda domain: {
        "emails": [
            "john.doe@example.com",
            "jane.smith@example.com",
            "admin@example.com",
        ],
        "hosts": ["api.example.com"],
    })
    patterns = client.email_patterns("example.com")
    assert patterns.get("first.last", 0) > 0


# ---------------------------------------------------------------------------
# 6. CLI verbs registered
# ---------------------------------------------------------------------------

def test_osint_cli_verbs_registered():
    from typer.testing import CliRunner

    from konnekt.cli import app
    runner = CliRunner()
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0, f"CLI help failed: {result.output[:200]}"
    assert "osint" in result.output
    assert "osint-enrich" in result.output


# ---------------------------------------------------------------------------
# 7. Tandem operation
# ---------------------------------------------------------------------------

def test_tandem_osint_off_returns_empty(monkeypatch):
    """With OSINT off, stage functions return empty - no external calls."""
    monkeypatch.delenv("KONNEKT_OSINT_ENABLED", raising=False)
    from konnekt.stages.osint_enrich import (
        enrich_domain_osint,
        enrich_email_osint,
        enrich_people_osint,
    )
    assert enrich_domain_osint("example.com") == {}
    assert enrich_people_osint([], "example.com") == {}
    assert enrich_email_osint([], "example.com") == {}


def test_tandem_osint_enabled_with_missing_binaries(monkeypatch, tmp_path):
    """With OSINT on but no binaries, graceful empty results + cache dirs written."""
    monkeypatch.setenv("KONNEKT_OSINT_ENABLED", "true")
    for mod_path in (
        "konnekt.osint._binary.resolve_binary",
        "konnekt.osint.harvester.resolve_binary",
        "konnekt.osint.maigret.resolve_binary",
        "konnekt.osint.holehe.resolve_binary",
    ):
        monkeypatch.setattr(mod_path, lambda n: None)

    from konnekt.stages import osint_enrich as _oe
    monkeypatch.setattr(_oe, "_OSINT_CACHE_ROOT", tmp_path)

    from konnekt.osint._settings import OSINTSettings
    s = OSINTSettings.from_env()
    assert s.enabled is True

    domain_data = _oe.enrich_domain_osint("test.com", settings=s)
    assert domain_data["domain"] == "test.com"
    assert (tmp_path / "test.com").exists()
    assert _oe.load_cached_profiles("test.com") == {}


def test_osint_holehe_disabled_by_default(monkeypatch):
    monkeypatch.delenv("KONNEKT_OSINT_HOLEHE_ENABLED", raising=False)
    from konnekt.osint._settings import OSINTSettings
    s = OSINTSettings.from_env()
    assert s.holehe_enabled is False
    assert s.timeout_s == 30


def test_maigret_host_match_does_not_false_reject_phoenix():
    from konnekt.osint.maigret import _is_professional
    # GitHub URL on a handle or domain shouldn't be rejected by substring "x.com" in "phoenix.com"
    assert _is_professional("https://github.com/phoenix")
    assert not _is_professional("https://phoenix.com/a")
    assert not _is_professional("https://x.com/someone")
    assert not _is_professional("https://stackoverflow.com/users/filter?search=frankp")


def test_corroborates_person():
    from konnekt.osint import ProfessionalProfile, corroborates_person
    match_name = ProfessionalProfile(
        platform="GitHub",
        url="https://github.com/umeshsachdev",
        display_name="Umesh Sachdev",
        bio="Building enterprise AI",
    )
    match_company = ProfessionalProfile(
        platform="GitHub",
        url="https://github.com/u_dev",
        display_name="u_dev",
        bio="Engineer at Uniphore",
    )
    unrelated = ProfessionalProfile(
        platform="GitHub",
        url="https://github.com/random",
        display_name="Random User",
        bio="Loves cooking",
    )
    assert corroborates_person(
        match_name, "Umesh Sachdev", company_name="Uniphore", domain="uniphore.com"
    )
    assert corroborates_person(
        match_company, "Umesh Sachdev", company_name="Uniphore", domain="uniphore.com"
    )
    assert not corroborates_person(
        unrelated, "Umesh Sachdev", company_name="Uniphore", domain="uniphore.com"
    )


def test_harvester_inspect_domain_cwd_and_role_filter(monkeypatch, tmp_path):
    import json

    from konnekt.osint.harvester import HarvesterClient

    monkeypatch.setattr("konnekt.osint.harvester.resolve_binary", lambda n: "/fake/theHarvester")
    calls = []

    def fake_run(cmd, *, capture_output, text, timeout, cwd):
        calls.append((cmd, cwd))
        out = {
            "emails": [
                "support@acme.com",
                "qforsalessupport@acme.com",
                "jane.doe@acme.com",
                "john.smith@acme.com",
                "bob.jones@other.com",
            ],
            "hosts": ["careers.acme.com"],
        }
        (tmp_path / "harvester_marker").write_text("ok", encoding="utf-8")
        from pathlib import Path as _P
        (_P(cwd) / "harvester.json").write_text(json.dumps(out), encoding="utf-8")
        class _Proc:
            returncode = 0
            stderr = ""
        return _Proc()

    monkeypatch.setattr("konnekt.osint.harvester.subprocess.run", fake_run)
    hv = HarvesterClient(timeout_s=15)
    res = hv.inspect_domain("acme.com")
    assert len(calls) == 1
    assert calls[0][1] is not None
    assert "careers.acme.com" in res["hosts"]
    assert res["patterns"] == {"first.last": 1.0}


def test_persist_osint_to_db_and_rank_patterns(tmp_path):
    from konnekt.db import connect, init_schema
    from konnekt.stages.osint_enrich import persist_domain_patterns_to_db, persist_profiles_to_db
    from konnekt.tools.email_patterns import rank_patterns

    db_path = tmp_path / "osint.db"
    conn = connect(db_path)
    init_schema(conn)
    conn.execute(
        "INSERT INTO company(name, domain, created_at) "
        "VALUES ('Acme', 'acme.com', '2026-01-01T00:00:00Z')"
    )
    cid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO person(company_id, first_name, last_name, created_at, updated_at) "
        "VALUES (?, 'Jane', 'Doe', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
        (cid,),
    )
    pid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.commit()
    conn.close()

    learned = persist_domain_patterns_to_db(
        db_path,
        "acme.com",
        {"patterns": {"first_last": 1.0}, "emails": ["jane_doe@acme.com"]},
    )
    assert learned == "first_last"
    ranked = rank_patterns("acme.com", db=db_path)
    assert ranked[0] == "first_last"

    inserted = persist_profiles_to_db(
        db_path,
        company_id=cid,
        person_ids_by_name={"Jane Doe": pid},
        profiles_map={
            "Jane Doe": [
                {
                    "platform": "GitHub",
                    "url": "https://github.com/janedoe",
                    "bio": "Acme AI",
                    "corroborated": True,
                },
                {
                    "platform": "GitHub",
                    "url": "https://github.com/other",
                    "bio": "Unrelated",
                    "corroborated": False,
                },
            ]
        },
    )
    assert inserted == 1
    conn = connect(db_path)
    rows = conn.execute(
        "SELECT kind, value, professional FROM evidence WHERE person_id=?", (pid,)
    ).fetchall()
    conn.close()
    assert len(rows) == 1
    assert rows[0]["kind"] == "github"
    assert rows[0]["professional"] == 1
    assert "https://github.com/janedoe" in rows[0]["value"]


def test_run_all_help_shows_osint_flag():
    import re

    from typer.testing import CliRunner

    from konnekt.cli import app

    runner = CliRunner()
    res = runner.invoke(app, ["run-all", "--help"])
    assert res.exit_code == 0
    clean = re.sub(r"\x1b\[[0-9;]*m", "", res.output)
    assert "--osint" in clean


def test_run_full_e2e_dry_run_with_osint_enabled(tmp_path):
    import asyncio

    from konnekt.config import Settings
    from konnekt.stages.e2e import run_full_e2e

    db_path = tmp_path / "e2e_osint.db"
    s = Settings(db_path=db_path, _env_file=None)
    res = asyncio.run(
        run_full_e2e(
            s,
            board=None,
            max_companies=1,
            dry_run=True,
            use_search=False,
            use_research=False,
            osint_enabled=True,
        )
    )
    assert res is not None
    assert all(st.ok for st in res.stages), [(st.name, st.detail) for st in res.stages]
    stage_names = [st.name for st in res.stages]
    assert "people" in stage_names
    assert "draft" in stage_names


def test_osint_settings_reads_env_file_without_mutating_environ(monkeypatch, tmp_path):
    import os

    from konnekt.osint._settings import OSINTSettings

    monkeypatch.delenv("KONNEKT_OSINT_ENABLED", raising=False)
    env_p = tmp_path / "test.env"
    env_p.write_text("KONNEKT_OSINT_ENABLED=true\nKONNEKT_OSINT_TIMEOUT_S=45\n", encoding="utf-8")
    cfg = OSINTSettings.from_env(env_file=env_p)
    assert cfg.enabled is True
    assert cfg.timeout_s == 45
    assert "KONNEKT_OSINT_ENABLED" not in os.environ


def test_maigret_extracts_status_ids_and_review_csv_tiebreaks_by_id(monkeypatch, tmp_path):
    import csv
    import json
    from pathlib import Path
    from types import SimpleNamespace

    from konnekt.config import Settings
    from konnekt.db import connect, init_schema
    from konnekt.osint.maigret import MaigretClient
    from konnekt.stages.e2e import _make_review_csv

    monkeypatch.setattr("konnekt.osint.maigret.resolve_binary", lambda _n: "/fake/maigret")

    def fake_run(cmd, **_kwargs):
        out_dir = Path(cmd[cmd.index("--folderoutput") + 1])
        payload = {
            "GitHub": {
                "url_user": "https://github.com/umeshsachdev",
                "status": {
                    "ids": {
                        "fullname": "Umesh Sachdev",
                        "company": "Uniphore",
                    }
                },
            }
        }
        (out_dir / "report_umeshsachdev_simple.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr("konnekt.osint.maigret.subprocess.run", fake_run)
    hits = MaigretClient(timeout_s=15)._run("umeshsachdev")
    assert hits and hits[0]["fullname"] == "Umesh Sachdev"
    assert "Uniphore" in (hits[0]["bio"] or "")

    db_path = tmp_path / "rev.db"
    conn = connect(db_path)
    init_schema(conn)
    conn.execute(
        "INSERT INTO company(name, domain, created_at) "
        "VALUES ('Acme', 'acme.com', '2026-01-01T00:00:00Z')"
    )
    cid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO person(company_id, first_name, last_name, created_at, updated_at) "
        "VALUES (?, 'Umesh', 'Sachdev', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
        (cid,),
    )
    pid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    for addr in ("umesh.sachdev@acme.com", "sachdev.umesh@acme.com"):
        conn.execute(
            "INSERT INTO email_candidate(person_id, email, source, evidence_tier, confidence, "
            "verification_verdict, created_at) VALUES (?, ?, 'pattern', 'C', 0.1, 'unknown', "
            "'2026-01-01T00:00:00Z')",
            (pid, addr),
        )
    conn.execute(
        "INSERT INTO draft(person_id, profile_id, subject, body, draft_path, created_at) "
        "VALUES (?, 'ai_ml', 'Subj', 'Body', 'draft.md', '2026-01-01T00:00:00Z')",
        (pid,),
    )
    conn.commit()
    conn.close()

    csv_path, count = _make_review_csv(
        Settings(_env_file=None, db_path=db_path, output_dir=tmp_path), "ai_ml"
    )
    assert count == 1
    with Path(csv_path).open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[0]["email"] == "umesh.sachdev@acme.com"


def test_option_b_corroboration_signals(monkeypatch, tmp_path):
    from konnekt.osint import (
        OSINTSettings,
        ProfessionalProfile,
        corroborates_person,
        fetch_github_corroboration,
    )
    from konnekt.stages import osint_enrich as _oe

    # 1. LinkedIn handle match
    li_prof = ProfessionalProfile(
        platform="LinkedIn", url="https://www.linkedin.com/in/umesh-sachdev/"
    )
    assert corroborates_person(
        li_prof,
        "Umesh Sachdev",
        linkedin_url="https://linkedin.com/in/umesh-sachdev",
    )

    # 2. Email domain match in bio
    em_prof = ProfessionalProfile(
        platform="GitHub",
        url="https://github.com/u_alias",
        bio="Reach out: ceo@uniphore.com",
    )
    assert corroborates_person(em_prof, "Umesh Sachdev", domain="uniphore.com")

    # 3. Role token match in bio
    role_prof = ProfessionalProfile(
        platform="Medium",
        url="https://medium.com/@frankp",
        bio="Writing as Chief Technology Officer for enterprise voice platforms",
    )
    assert corroborates_person(
        role_prof,
        "Frank Pettersen",
        role_title="Chief Technology and Product Officer",
    )

    # 4. GitHub org membership match
    gh_prof = ProfessionalProfile(
        platform="GitHub",
        url="https://github.com/u_org_member",
    )
    assert corroborates_person(
        gh_prof,
        "Umesh Sachdev",
        company_name="Uniphore",
        domain="uniphore.com",
        github_orgs=["uniphore"],
    )

    # 5. Public GitHub API enrichment inside enrich_people_osint
    class _Resp:
        def __init__(self, status_code: int, payload=None):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    def fake_get(url: str, **_kwargs):
        if url.endswith("/users/umeshsachdev"):
            return _Resp(200, {"name": None, "company": "VoiceLab", "bio": None, "blog": ""})
        if url.endswith("/users/umeshsachdev/orgs"):
            return _Resp(200, [{"login": "uniphore"}])
        return _Resp(404, {})

    monkeypatch.setattr("konnekt.osint.maigret.httpx.get", fake_get)
    gh_info = fetch_github_corroboration(
        "https://github.com/umeshsachdev", domain="uniphore.com", company_name="Uniphore"
    )
    assert "uniphore" in (gh_info.get("github_orgs") or [])

    monkeypatch.setattr(_oe, "_OSINT_CACHE_ROOT", tmp_path)
    monkeypatch.setattr(
        "konnekt.osint.maigret.MaigretClient.find_professional_profiles",
        lambda self, handles: [
            ProfessionalProfile(platform="GitHub", url="https://github.com/umeshsachdev")
        ],
    )
    s = OSINTSettings(enabled=True, maigret_enabled=True, harvester_enabled=False)
    enriched = _oe.enrich_people_osint(
        [{"first_name": "Umesh", "last_name": "Sachdev", "title": "CEO"}],
        "uniphore.com",
        settings=s,
        company_name="Uniphore",
    )
    assert enriched["Umesh Sachdev"][0]["corroborated"] is True
    assert "VoiceLab" in (enriched["Umesh Sachdev"][0]["bio"] or "")


def test_email_e2e_skips_guessing_when_real_email_exists(tmp_path):
    import asyncio

    from konnekt.config import Settings
    from konnekt.db import connect, init_schema
    from konnekt.stages.email_e2e import run_email_e2e

    db_path = tmp_path / "real_email.db"
    conn = connect(db_path)
    init_schema(conn)
    conn.execute(
        "INSERT INTO company(name, domain, created_at) "
        "VALUES ('Acme', 'acme.com', '2026-01-01T00:00:00Z')"
    )
    cid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO person(company_id, first_name, last_name, created_at, updated_at) "
        "VALUES (?, 'Jane', 'Doe', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
        (cid,),
    )
    pid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO email_candidate(person_id, email, source, evidence_tier, found_on_web, "
        "confidence, verification_verdict, created_at) "
        "VALUES (?, 'jane.real@acme.com', 'web', 'A', 1, 0.4, 'unknown', "
        "'2026-01-01T00:00:00Z')",
        (pid,),
    )
    conn.commit()
    conn.close()

    res = asyncio.run(
        run_email_e2e(
            Settings(_env_file=None, db_path=db_path),
            max_companies=1,
            smtp_enabled=False,
        )
    )
    assert res.total_candidates == 1
    assert res.people[0].best_email == "jane.real@acme.com"
    conn = connect(db_path)
    rows = conn.execute(
        "SELECT email FROM email_candidate WHERE person_id=?", (pid,)
    ).fetchall()
    conn.close()
    assert [r["email"] for r in rows] == ["jane.real@acme.com"]