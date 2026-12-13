from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from konnekt import cli
from konnekt.config import Settings
from konnekt.sources.consolidated import (
    ConsolidatedArchiveMissing,
    load_neopat_jobs,
    load_outreach_ready_leads,
    load_research_roles,
)
from scripts import benchmark_tiers


def test_consolidated_missing_archive_raises_actionable_error(tmp_path) -> None:
    missing_dir = tmp_path / "absent_archive"
    cfg = Settings(_env_file=None, consolidated_archive_dir=missing_dir)

    with pytest.raises(ConsolidatedArchiveMissing, match="KONNEKT_CONSOLIDATED_ARCHIVE_DIR"):
        load_neopat_jobs(settings=cfg)

    with pytest.raises(ConsolidatedArchiveMissing, match="KONNEKT_CONSOLIDATED_ARCHIVE_DIR"):
        load_research_roles(settings=cfg)

    with pytest.raises(ConsolidatedArchiveMissing, match="KONNEKT_CONSOLIDATED_ARCHIVE_DIR"):
        load_outreach_ready_leads(settings=cfg)


def test_consolidated_archive_dir_override_loads_files(tmp_path) -> None:
    archive = tmp_path / "archive"
    neopat = archive / "02_neopat_exports" / "neopat_internships_offer_11lpa.csv"
    roles = archive / "01_job_search_research" / "roles.csv"
    pitch = archive / "03_generated_outputs" / "outreach-pitches-2026-11-20" / "pitch_inputs.json"
    neopat.parent.mkdir(parents=True)
    roles.parent.mkdir(parents=True)
    pitch.parent.mkdir(parents=True)

    neopat.write_text(
        "Company,Profiles,Location,Status,Offer,Stipend,Drive,Type,Description\n"
        "Acme AI,ML Intern,Bengaluru,Eligible,6 LPA,40000,Drive1,Internship,ML work\n",
        encoding="utf-8",
    )
    roles.write_text(
        "company,role,location,job_url,pay_amount,fit_notes,"
        "company_and_cold_outreach_notes,role_type,work_mode\n"
        "Acme AI,AI Intern,Bengaluru,https://acme.ai/jobs/1,"
        "40000,good fit,notes,Internship,Onsite\n",
        encoding="utf-8",
    )
    pitch.write_text(json.dumps([]), encoding="utf-8")

    cfg = Settings(_env_file=None, consolidated_archive_dir=archive)
    assert len(load_neopat_jobs(settings=cfg)) == 1
    assert len(load_research_roles(settings=cfg)) == 1
    assert load_outreach_ready_leads(settings=cfg) == []


def test_import_consolidated_missing_archive_exits_cleanly(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        cli.settings, "consolidated_archive_dir", tmp_path / "missing_archive", raising=False
    )
    result = CliRunner().invoke(cli.app, ["import-consolidated"])
    assert result.exit_code == 2
    assert "KONNEKT_CONSOLIDATED_ARCHIVE_DIR" in result.output


def test_boards_doc_lists_every_dispatched_slug() -> None:
    dispatch_keys = set(cli._board_dispatch().keys())
    boards_text = Path("data/boards.md").read_text(encoding="utf-8")
    for slug in dispatch_keys:
        assert f"`{slug}`" in boards_text


def test_domain_policy_header_uses_konnekt_prefix() -> None:
    header = Path("data/domain_policy.toml").read_text(encoding="utf-8").splitlines()[:5]
    joined = "\n".join(header)
    assert "KONNEKT_BROWSER_ENABLED" in joined
    assert "LEADFORGE_BROWSER_ENABLED" not in joined


def test_benchmark_tiers_falls_back_to_template(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data" / "input").mkdir(parents=True)
    (tmp_path / "data" / "domain_policy.toml").write_text(
        '["default"]\nenabled = true\n', encoding="utf-8"
    )
    (tmp_path / "data" / "input" / "benchmark_domains.template.txt").write_text(
        "stripe.com\nlinear.app\n", encoding="utf-8"
    )
    monkeypatch.setattr(sys, "argv", ["benchmark_tiers.py", "--dry-run"])
    benchmark_tiers.main()
    out = capsys.readouterr().out
    assert "Using template domains file" in out
    assert "stripe.com" in out


def test_doctor_preflight_checks_and_strict_mode(monkeypatch, tmp_path) -> None:
    async def reachable_port25(**_kwargs):
        return cli.Port25Status.REACHABLE

    empty_input = tmp_path / "input"
    empty_input.mkdir()
    monkeypatch.setattr(cli, "check_port25_status", reachable_port25)
    monkeypatch.setattr(cli.settings, "input_dir", empty_input)
    monkeypatch.setattr(cli.settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(cli.settings, "proxy_file", tmp_path / "missing_proxies.txt")

    res = CliRunner().invoke(cli.app, ["doctor"])
    assert res.exit_code == 0
    assert "Pre-flight Checks" in res.output
    assert "proxies.txt empty; Tier 1/2 will run direct" in res.output

    strict_res = CliRunner().invoke(cli.app, ["doctor", "--strict"])
    assert strict_res.exit_code == 2
