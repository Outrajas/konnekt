from pathlib import Path

from konnekt.sources.foundit import parse_foundit

FIXTURE = Path(__file__).parent / "fixtures" / "boards" / "foundit" / "response.html"


def test_foundit_replay_extracts_jobs() -> None:
    jobs = list(parse_foundit(FIXTURE.read_text(encoding="utf-8")))
    assert len(jobs) >= 1
    assert all(j.url.startswith("http") for j in jobs)
    assert all(j.title for j in jobs)
    assert all(j.company for j in jobs)
